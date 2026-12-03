# -*- coding: utf-8 -*-
"""通用认知编排层（MemoryOrchestrator）：从宿主解耦的对话记忆编排。

涵盖：
1. KV-Cache 友好消息拼装（恒定 system 前缀 + append-only 历史 + 尾置动态记忆卡 + 用户提问）
2. 活人感记忆卡构建（语境卡 + 当日去重的强情绪/到期复习素材）
3. <mem>...</mem> 顺手抽取块安全剥离与流式预览防泄漏
4. D 轴细节完整度三档自然话术渲染
5. 实时影子触发器（RealtimeShadowTrigger）、批量影子抽取、历史欠账补跑与夜班调度
"""

import re
import threading
import time

from .core import CARD_BUDGET, parse_candidates


SHADOW_PROMPT = (
    "你是记忆抽取器。下面是主人与助手今天的对话。只提取关于主人的长期事实"
    "（称呼、生日、喜好、讨厌、在学、养宠、住处、职业、过敏、重要约定），寒暄、"
    "一次性话题、问句、关于记忆系统本身的讨论都不要。输出 JSON 数组，每项 "
    '{"text":"一句话事实","kind":"hard|general|temp"}，没有就输出 []。'
    '例：「我对芒果过敏」→[{"text":"对芒果过敏","kind":"hard"}]；'
    '「猫叫年糕」→[{"text":"养了猫，叫年糕","kind":"general"}]；'
    "「今晚吃什么」→[]。宁多勿漏——拿不准就抽出来，门禁会拦错的。"
    "只输出 JSON，不要解释。\n\n对话：\n"
)

INLINE_MEMORY_INSTRUCTION = (
    "\n若本轮对话里出现值得长期记住的用户事实（称呼/生日/喜好/过敏/"
    "约定等），在回复最后另起一行输出：<mem>[{\"text\":\"一句话\","
    "\"kind\":\"hard|general|temp\"}]</mem>。没有就不要输出这个标记，"
    "正文里绝不要提到它。"
)

_MEM_BLOCK_RE = re.compile(r"<mem>.*?</mem>", re.S | re.I)
_MEM_UNCLOSED_RE = re.compile(r"<mem>.*$", re.S | re.I)


def extract_inline_block(reply_text):
    """剥除回复中的 <mem>...</mem> 块（含多块与未闭合尾块）并返回 (干净文本, 候选列表)。

    无论块内是否为合法 JSON，一律彻底剥除（防泄漏无死角）。
    """
    text = reply_text or ""
    cands = []
    for m in _MEM_BLOCK_RE.finditer(text):
        seg = m.group(0)
        i, j = seg.find("["), seg.rfind("]")
        if 0 <= i < j:
            try:
                cands.extend(parse_candidates(seg[i:j + 1]))
            except Exception:
                pass
    # 剥除所有已闭合 <mem> 块及可能被截断的未闭合 <mem> 尾块
    clean = _MEM_BLOCK_RE.sub("", text)
    clean = _MEM_UNCLOSED_RE.sub("", clean).strip()
    return clean, cands


def preview_stream_text(partial_text):
    """流式输出预览清洗：隐藏已闭合或尚未闭合的 <mem> / <think> 块及半截标签。"""
    s = partial_text or ""
    if not s:
        return ""
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S | re.I)
    s = _MEM_BLOCK_RE.sub("", s)
    for open_tag in ("<think>", "<mem>"):
        m_un = re.search(re.escape(open_tag), s, flags=re.I)
        if m_un:
            s = s[:m_un.start()]
    p_lt = s.rfind("<")
    if p_lt >= 0 and len(s) - p_lt <= 8:
        tail_low = s[p_lt:].lower()
        if any(tg.startswith(tail_low)
               for tg in ("<think>", "</think>", "<mem>", "</mem>")):
            s = s[:p_lt]
    return s.strip()


def format_recall_speech(fact, day_str):
    """按细节完整度 D 分三档生成自然召回话术（原文 / 大概 / 只记得线索）。"""
    d = fact.get("dscore")
    if d is None or d >= 0.6 or fact.get("kind") == "hard":
        return "记得，你说过：%s（%s 提过）" % (fact["text"], day_str)
    if d >= 0.3:
        return "记得大概是你说过「%s」（%s 提过），细节有点糊了" % (
            fact["text"], day_str
        )
    clue = fact.get("topic") or ""
    if clue.startswith("pref:"):
        clue = "和" + clue[5:] + "有关"
    elif clue == "person":
        clue = "是你的名字"
    elif not clue:
        frag = (fact.get("text") or "")[:8]
        clue = "和「%s…」有关" % frag if frag else ""
    return "这个记不太清了，就记得 %s%s——再说一次我重新记" % (
        day_str, ("，" + clue) if clue else ""
    )


class RealtimeShadowTrigger:
    """轻量实时影子触发器：攒够 min_turns 条新对话且距上次 ≥ min_interval_sec。"""

    def __init__(self, min_turns=4, min_interval_sec=1800):
        self.min_turns = max(1, int(min_turns))
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.last_at = 0.0
        self.seen = 0
        self.done = 0
        self._lock = threading.Lock()

    def record_turn(self):
        with self._lock:
            self.seen += 1
            return self.seen

    def is_due(self, now=None):
        now = now if now is not None else time.time()
        with self._lock:
            return (
                self.seen - self.done >= self.min_turns
                and now - self.last_at >= self.min_interval_sec
            )

    def mark_triggered(self, now=None):
        now = now if now is not None else time.time()
        with self._lock:
            self.last_at = now
            self.done = self.seen


class NightShiftScheduler:
    """安静时段夜班定时调度器（每日指定时间自动触发 memory.night_shift）。"""

    def __init__(self, orchestrator, quiet_start="23:00"):
        self.orchestrator = orchestrator
        self.quiet_start = quiet_start or "23:00"
        self._timer = None
        self._stopped = False
        self._lock = threading.Lock()

    def secs_until_quiet_start(self, now=None):
        now = now if now is not None else time.time()
        try:
            h, m = map(int, str(self.quiet_start).split(":"))
        except Exception:
            h, m = 23, 0
        lt = time.localtime(now)
        target = time.mktime(
            (lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1)
        )
        if target <= now:
            target += 86400
        return max(60.0, target - now)

    def _schedule_locked(self):
        delay = self.secs_until_quiet_start()
        t = threading.Timer(delay, self._run_once)
        t.daemon = True
        t.start()
        self._timer = t
        return delay

    def _run_once(self):
        with self._lock:
            if self._stopped:
                return
        try:
            self.orchestrator.memory.night_shift(
                shadow_fn=self.orchestrator.run_shadow_extraction
            )
        except Exception:
            pass
        with self._lock:
            if not self._stopped:
                self._schedule_locked()

    def start(self):
        with self._lock:
            self._stopped = False
            if self._timer is not None:
                self._timer.cancel()
            return self._schedule_locked()

    def stop(self):
        with self._lock:
            self._stopped = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


class MemoryOrchestrator:
    """通用认知编排器：把 ShihaiMemory 接入任意对话/Agent 引擎。"""

    def __init__(self, memory, llm_fn=None, logger=None,
                 min_shadow_turns=4, min_shadow_interval=1800):
        self.memory = memory
        self.llm_fn = llm_fn
        self._log = logger if callable(logger) else (lambda *a: None)
        self._live_shown = {"day": "", "fids": set()}
        self._live_lock = threading.Lock()
        self.shadow_trigger = RealtimeShadowTrigger(
            min_turns=min_shadow_turns,
            min_interval_sec=min_shadow_interval,
        )

    def _call_llm(self, prompt, json_mode=True):
        if not callable(self.llm_fn):
            return ""
        try:
            return self.llm_fn(prompt, json_mode=json_mode)
        except TypeError:
            return self.llm_fn(prompt)

    def build_memory_note(self, cue="", budget=CARD_BUDGET,
                          include_live_note=True, now=None):
        """组装动态记忆卡（含当日去重的活人感素材）。"""
        now = now if now is not None else time.time()
        facts = self.memory.card(budget=budget, now=now, cue=cue)
        if not facts:
            return ""
        tail = "关于用户的长期记忆（自然使用，别刻意罗列）：" + facts
        if include_live_note:
            try:
                today = time.strftime("%Y%m%d", time.localtime(now))
                with self._live_lock:
                    if self._live_shown["day"] != today:
                        self._live_shown["day"] = today
                        self._live_shown["fids"] = set()
                    shown = set(self._live_shown["fids"])
                items = [
                    o for o in self.memory.live_note(now=now)
                    if o["fid"] not in shown
                ]
                if items:
                    parts = []
                    picked = items[:2]
                    for o in picked:
                        if o["kind"] == "mood":
                            tone = "不太开心" if (o["emotion"] or 0) < 0 else "挺开心"
                            parts.append(
                                "%s（%d 天前，那天对方%s）"
                                % (o["text"], o["days"], tone)
                            )
                        else:
                            parts.append(o["text"])
                    tail += (
                        "\n这些旧事可以在话题合适时自然带回一句（关心但不刻意，"
                        "一次最多一件，本轮没机会就别提）：" + "；".join(parts)
                    )
                    with self._live_lock:
                        self._live_shown["fids"].update(
                            o["fid"] for o in picked
                        )
            except Exception:
                pass
        return tail

    def assemble_messages(self, system_prompt, history, user_query, cue=None,
                          budget=CARD_BUDGET, include_live_note=True,
                          include_inline_instruction=False, now=None):
        """KV-Cache 友好消息拼装：

        [恒定 system] + [append-only 历史] + [易变记忆卡(末尾)] + [本轮提问]
        """
        sys_text = system_prompt or ""
        if include_inline_instruction:
            sys_text = sys_text + INLINE_MEMORY_INSTRUCTION
        msgs = [{"role": "system", "content": sys_text}]
        for item in (history or []):
            if isinstance(item, dict):
                msgs.append({
                    "role": item.get("role", "user"),
                    "content": str(item.get("content") or ""),
                })
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                msgs.append({"role": str(item[0]), "content": str(item[1])})
        effective_cue = user_query if cue is None else cue
        mem_note = self.build_memory_note(
            cue=effective_cue,
            budget=budget,
            include_live_note=include_live_note,
            now=now,
        )
        if mem_note:
            msgs.append({"role": "system", "content": mem_note})
        msgs.append({"role": "user", "content": user_query or ""})
        return msgs

    def process_inline_candidates(self, cands, now=None, async_run=False):
        """将顺手抽取候选送入 裁决 → 影子日志（永不直接进库）。"""
        if not cands:
            return 0, 0

        def _job():
            try:
                llm = (lambda s: self._call_llm(s, json_mode=True)) \
                    if callable(self.llm_fn) else None
                self.memory.adjudicate(cands, llm_fn=llm, now=now)
                acc, rej = self.memory.shadow_write(cands, now=now)
                self._log("顺手记忆抽取：候选%d，影子通过%d，拦下%d"
                          % (len(cands), acc, rej))
                return acc, rej
            except Exception as e:
                self._log("顺手记忆抽取失败(%s)" % e.__class__.__name__)
                return 0, 0

        if async_run:
            threading.Thread(target=_job, daemon=True).start()
            return 0, 0
        return _job()

    def observe_and_maybe_shadow(self, user_query, reply_text, source="voice",
                                 mood=None, now=None, strip_inline=True,
                                 async_shadow=True):
        """回合后处理：剥离 <mem>、记录 L0+规则抽取、投递顺手候选、按需触发实时影子。

        返回 (clean_reply, inline_cands)。
        """
        cands = []
        clean_reply = reply_text or ""
        if strip_inline:
            clean_reply, cands = extract_inline_block(clean_reply)
        self.memory.observe_turn(
            user_query, clean_reply, now=now, source=source, mood=mood
        )
        if cands:
            self.process_inline_candidates(cands, now=now, async_run=async_shadow)
        self.shadow_trigger.record_turn()
        if callable(self.llm_fn) and self.shadow_trigger.is_due(now=now):
            self.shadow_trigger.mark_triggered(now=now)
            if async_shadow:
                threading.Thread(
                    target=self.run_shadow_extraction, daemon=True
                ).start()
            else:
                self.run_shadow_extraction(now=now)
        return clean_reply, cands

    def run_shadow_extraction(self, turns=None, now=None, fallback_history=None):
        """执行一次影子抽取：返回 (接受数, 拒绝数)，未执行返回 (-1, -1)。"""
        if not callable(self.llm_fn):
            return -1, -1
        try:
            covered = None
            if turns is None:
                turns = self.memory.raw_recent(2)
                covered = self.memory.raw_dates()[-2:]
                if len(turns) < 3 and fallback_history:
                    turns = [
                        (m["content"] if isinstance(m, dict) else m[1])
                        for m in fallback_history
                        if (m.get("role") if isinstance(m, dict) else m[0]) == "user"
                        and len(str(m["content"] if isinstance(m, dict) else m[1])) >= 4
                    ]
                    covered = None
            if len(turns) < 3:
                return -1, -1
            raw = self._call_llm(
                SHADOW_PROMPT + "\n".join("- " + t for t in turns[-40:]),
                json_mode=True,
            )
            cands = parse_candidates(raw)
            if not cands:
                return -1, -1
            self.memory.adjudicate(
                cands,
                llm_fn=lambda s: self._call_llm(s, json_mode=True),
                now=now,
            )
            acc, rej = self.memory.shadow_write(cands, now=now)
            if covered and (acc or rej):
                stamp = time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.localtime(now if now is not None else time.time()),
                )
                for d in covered:
                    self.memory.meta_set("shadow:done:" + d, stamp)
            return acc, rej
        except Exception as e:
            self._log("记忆影子抽取失败(%s)" % e.__class__.__name__)
            return -1, -1

    def run_shadow_catchup(self, now=None, max_retries=3, sleep_sec=0.0):
        """启动补跑：扫描昨天及更早未跑影子的日期，逐日补跑。返回补跑天数。"""
        if not callable(self.llm_fn):
            return 0
        now_ts = now if now is not None else time.time()
        today = time.strftime("%Y-%m-%d", time.localtime(now_ts))
        done_days = 0
        try:
            for date in self.memory.raw_dates():
                if date >= today or self.memory.meta_get("shadow:done:" + date):
                    continue
                if int(self.memory.meta_get("shadow:try:" + date) or 0) >= max_retries:
                    continue
                turns = self.memory.raw_for_date(date)
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts))
                if len(turns) < 3:
                    self.memory.meta_set("shadow:done:" + date, stamp + " (不足3轮)")
                    continue
                acc, rej = self.run_shadow_extraction(turns=turns, now=now_ts)
                if acc + rej > 0:
                    self.memory.meta_set("shadow:done:" + date, stamp)
                    done_days += 1
                else:
                    tries = int(self.memory.meta_get("shadow:try:" + date) or 0) + 1
                    self.memory.meta_set("shadow:try:" + date, str(tries))
                if sleep_sec > 0:
                    time.sleep(sleep_sec)
        except Exception as e:
            self._log("影子补跑失败(%s)" % e.__class__.__name__)
        return done_days
