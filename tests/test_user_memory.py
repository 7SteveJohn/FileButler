# -*- coding: utf-8 -*-
"""个人长期记忆（Shihai Memory 集成）与 kb_mind 内核反哺自动化测试。

覆盖：
1. 无模型纯关键词降级（FTS5 + LIKE 召回，不发网络请求）
2. 显式记住 / 手动新增 / 召回 / 原位编辑 / 钉住 / 遗忘 / 恢复 / 一键清空 / 总开关 / Api 契约
3. FileButler 5 项场景适配：自定义影子抽取、普通问答绝不误触发语音闲聊正则、
   低频工具衰减策略（hl_scale=2.0）、双语注入卡、topic 前缀筛选
4. 动态切换 Embedding 模型触发 mem.init() 清空旧 fact_vecs
5. RAG 上下文尾置注入：保持 SYSTEM_PROMPT 恒定且不干扰 [1][2] 引用编号
6. db.switch_data_dir() 完整迁移 <APP_DIR>/shihai/（在线 backup + 影子/md + 单例重建）
7. Phase 3 kb_mind.py：事件流全量重放自愈、quote 原文逐字校验、余弦相似度 + LLM 四操作裁决
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 强沙盒隔离：在导入 backend.db 之前钉死临时 APPDATA，绝不触碰真实用户库
_SANDBOX_ROOT = tempfile.mkdtemp(prefix="fb_user_mem_test_")
os.environ["APPDATA"] = _SANDBOX_ROOT
os.environ["FB_SKIP_WATCHER"] = "1"

from backend import db, llm  # noqa: E402
from backend.api import Api  # noqa: E402
from backend.knowledge import kb_mind, rag, user_memory  # noqa: E402
from backend.shihai import NGramMockEmbedder  # noqa: E402


class TestUserMemoryAndBackport(unittest.TestCase):
    def setUp(self):
        self._case_dir = tempfile.mkdtemp(prefix="fb_case_", dir=_SANDBOX_ROOT)
        db.set_data_dir(self._case_dir)
        db._apply_data_dir()
        db.close_all_conns()
        db.init_db()
        user_memory.reset_memory()
        user_memory.set_enabled(True)

    def tearDown(self):
        user_memory.reset_memory()
        db.close_all_conns()

    def test_01_zero_model_keyword_fallback(self):
        """无 Embedding 模型时平滑降级为纯 FTS5 + LIKE 关键词召回，零报错、不发网络请求。"""
        with mock.patch.object(llm, "embed_available", return_value=False):
            r = user_memory.add_fact("对比文档时优先使用 Markdown 表格", kind="hard", topic="pref:output")
            self.assertTrue(r["ok"], r)
            mem = user_memory.get_memory()
            # 确认默认 hl_scale 已针对低频桌面工具拉升至 2.0
            self.assertEqual(mem.meta_get("hl_scale"), "2.0")

            hits = mem.recall("Markdown 表格")
            self.assertTrue(any("Markdown 表格" in h["text"] for h in hits), hits)

            card = user_memory.get_card(cue="帮我对比两份合同", budget=400)
            self.assertIn("Markdown 表格", card)

    def test_02_crud_pin_forget_restore_and_api(self):
        """完整验证 add/list/edit/pin/forget/restore/forget_all/toggle 及 Api 契约。"""
        api = Api()
        with mock.patch.object(llm, "embed_available", return_value=False):
            self.assertTrue(api.mem_get_enabled()["enabled"])

            r_add = api.mem_add("发票归档按年份分目录", kind="general", topic="pref:organize", pinned=False)
            self.assertTrue(r_add["ok"], r_add)
            self.assertTrue(r_add["fid"], r_add)

            # 同分类再新增另一条不冲突记忆，不应误触发 supersede 覆盖前一条
            r_add2 = api.mem_add("文件名统一加 YYYY-MM-DD 日期前缀", kind="hard", topic="pref:organize", pinned=False)
            self.assertTrue(r_add2["ok"], r_add2)
            self.assertTrue(r_add2["fid"], r_add2)
            self.assertEqual(len(api.mem_list(state="active")["facts"]), 2)
            # 先遗忘第二条，保持后续单条 CRUD 校验清晰
            self.assertTrue(api.mem_forget(r_add2["fid"])["ok"])
            self.assertTrue(api.mem_forget_all()["ok"])
            r_add = api.mem_add("发票归档按年份分目录", kind="general", topic="pref:organize", pinned=False)
            self.assertTrue(r_add["ok"], r_add)

            lst = api.mem_list(state="active")
            self.assertEqual(len(lst["facts"]), 1)
            f = lst["facts"][0]
            # pref:* 在 general 档自动 pinned 免衰减
            self.assertTrue(f["pinned"])
            fid = f["fid"]

            r_edit = api.mem_edit(fid, "发票归档按年份和季度分目录")
            self.assertTrue(r_edit["ok"], r_edit)
            self.assertEqual(api.mem_list(state="active")["facts"][0]["text"], "发票归档按年份和季度分目录")

            r_unpin = api.mem_pin(fid, False)
            self.assertTrue(r_unpin["ok"])
            self.assertFalse(api.mem_list(state="active")["facts"][0]["pinned"])

            r_fg = api.mem_forget(fid)
            self.assertTrue(r_fg["ok"])
            self.assertEqual(len(api.mem_list(state="active")["facts"]), 0)
            self.assertEqual(len(api.mem_list(state="forgotten")["facts"]), 1)

            r_rs = api.mem_restore(fid)
            self.assertTrue(r_rs["ok"])
            self.assertEqual(len(api.mem_list(state="active")["facts"]), 1)

            # 总开关关闭后 get_card 返回空、on_qa_turn 不写入
            api.mem_set_enabled(False)
            self.assertFalse(api.mem_get_enabled()["enabled"])
            self.assertEqual(user_memory.get_card(cue="发票"), "")
            res_off = user_memory.on_qa_turn("记住：以后只用英文", "好的")
            self.assertEqual(res_off.get("skipped"), "disabled")
            api.mem_set_enabled(True)

            # doctor 返回健康（含 events 与 active 计数）
            doc = api.mem_doctor()
            self.assertTrue(doc["ok"])
            self.assertGreaterEqual(doc["doctor"]["active"], 1)
            self.assertGreaterEqual(doc["doctor"]["events"], 1)

            # 一键彻底清空
            api.mem_forget_all()
            self.assertEqual(len(api.mem_list(state="all")["facts"]), 0)

    def test_03_scenario_adaptations_and_topic_prefix(self):
        """验证 5 项场景适配：显式记住直写、普通问答不走语音正则而进影子审批、topic 前缀筛选、双语卡。"""
        with mock.patch.object(llm, "embed_available", return_value=False):
            # 1) 显式“记住：...”直写 hard，且同分类多条不互相覆盖
            res = user_memory.on_qa_turn("记住：以后对比文档都用表格", "好的")
            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "explicit")
            self.assertTrue(res["topic"].startswith("pref:output"), res)
            self.assertEqual(len(user_memory.list_facts(state="active")), 1)

            res2 = user_memory.on_qa_turn("记住：回答尽量简洁分点", "好的")
            self.assertTrue(res2["ok"])
            self.assertTrue(res2["topic"].startswith("pref:output"), res2)
            self.assertEqual(len(user_memory.list_facts(state="active")), 2)

            # 2) 普通问答默认不再静默缓冲或触发后台影子抽取，也绝不误触发语音闲聊正则直写主库
            res_norm = user_memory.on_qa_turn("合同里明天要交割的条款以及我不喜欢香菜相关描述", "条款在第三页")
            self.assertEqual(res_norm["mode"], "ignored")
            self.assertEqual(len(user_memory.list_facts(state="active")), 2)
            self.assertEqual(len(user_memory.shadow_list()), 0)

            # 连续多轮普通问答也不会静默触发后台影子抽取
            for i in range(5):
                r_loop = user_memory.on_qa_turn(f"第 {i} 轮普通查询合同条款", "合同规定如上")
                self.assertEqual(r_loop["mode"], "ignored")
            self.assertEqual(len(user_memory.shadow_list()), 0)
            self.assertEqual(len(user_memory.list_facts(state="active")), 2)

            # 3) 仅在显式传入 force_shadow=True 时按需执行定制影子抽取 → 落入影子队列 → 用户审批转正
            fake_llm = lambda prompt: json.dumps([
                {"text": "发票文件按年份归档并加日期前缀", "kind": "hard", "topic": "pref:organize"}
            ], ensure_ascii=False)
            res_sh = user_memory.on_qa_turn(
                "我整理发票习惯按年份归档加日期前缀", "明白了",
                force_shadow=True, llm_fn=fake_llm,
            )
            self.assertEqual(res_sh["mode"], "shadow")
            self.assertEqual(res_sh["accepted"], 1)
            # 仍未静默写进主库
            self.assertEqual(len(user_memory.list_facts(state="active")), 2)

            pend = user_memory.shadow_list()
            self.assertEqual(len(pend), 1)
            self.assertTrue(pend[0]["topic"].startswith("pref:organize"), pend)

            ap = user_memory.shadow_approve([0])
            self.assertEqual(ap["approved"], 1)
            self.assertEqual(len(user_memory.list_facts(state="active")), 3)

            # 4) topic 前缀筛选（为 AI 整理/重命名预留）
            org_card = user_memory.get_card(cue="发票", budget=400, topic_prefixes=("pref:organize", "rule:naming"))
            self.assertIn("发票文件按年份归档", org_card)
            self.assertNotIn("表格", org_card)

            # 5) 双语分段头
            zh_sec = user_memory.format_memory_section(org_card, is_en=False)
            en_sec = user_memory.format_memory_section(org_card, is_en=True)
            self.assertTrue(zh_sec.startswith("【用户长期记忆"))
            self.assertTrue(en_sec.startswith("[User Long-Term Memory"))

    def test_04_dynamic_embed_model_switch_clears_fact_vecs(self):
        """切换 Embedding 模型并调用 on_model_changed() 后，旧 fact_vecs 必须清空防跨空间混算。"""
        mock_emb = NGramMockEmbedder(dim=32)

        class _FakeClient:
            def embed(self, texts):
                return mock_emb(texts)

            def embed_model(self):
                return db.get_setting("api_embed_model", "")

        db.set_setting("llm_mode", "api")
        db.set_setting("embed_source", "api")
        db.set_setting("api_base", "http://127.0.0.1:1234/v1")
        db.set_setting("api_chat_model", "local-chat")
        db.set_setting("api_embed_model", "embed-model-A")
        user_memory.reset_memory()

        with mock.patch.object(llm, "embed_available", return_value=True), \
             mock.patch.object(llm, "get_embed_client", return_value=_FakeClient()):
            mem = user_memory.get_memory()
            mem.add("我负责华东区采购合同审核", kind="hard", topic="work:project", source="console")
            # 手动向 fact_vecs 写入一条模型 A 下的向量缓存
            c = sqlite3.connect(mem.db_path)
            try:
                fid = c.execute("SELECT fid FROM facts LIMIT 1").fetchone()[0]
                c.execute("INSERT OR REPLACE INTO fact_vecs(fid, dim, vec) VALUES(?, 4, ?)",
                          (fid, b"\x00" * 8))
                c.commit()
                self.assertEqual(c.execute("SELECT COUNT(*) FROM fact_vecs").fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT v FROM meta WHERE k='vec_model'").fetchone()[0],
                                 "api:http://127.0.0.1:1234/v1:embed-model-A")
            finally:
                c.close()

            # 通过 Api.save_llm_provider 切换到同维度异空间模型 B
            api = Api()
            res = api.save_llm_provider(
                mode="api",
                api_base="http://127.0.0.1:1234/v1",
                chat_model="local-chat",
                embed_source="api",
                embed_model="embed-model-B",
            )
            self.assertTrue(res["ok"], res)

            c = sqlite3.connect(mem.db_path)
            try:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM fact_vecs").fetchone()[0], 0)
                self.assertEqual(c.execute("SELECT v FROM meta WHERE k='vec_model'").fetchone()[0],
                                 "api:http://127.0.0.1:1234/v1:embed-model-B")
            finally:
                c.close()

    def test_05_rag_injection_preserves_system_prompt_and_citations(self):
        """RAG 注入个人记忆卡到 ctx_parts 尾部：SYSTEM_PROMPT 恒定且不干扰 [1][2] 引用编号。"""
        with mock.patch.object(llm, "embed_available", return_value=False):
            user_memory.add_fact("回答必须简洁分点，重点加粗", kind="hard", topic="pref:output")

        captured = {}

        class _FakeChat:
            def chat(self, messages, stream_cb=None, options=None, think=False, cancel_event=None):
                captured["messages"] = messages
                ans = "根据合同 [1] 与补充协议 [2]，交割期为 30 天。来源 [1][2]"
                if stream_cb:
                    stream_cb(ans)
                return ans

        fake_rows = {
            101: {"id": 101, "file_id": 1, "seq": 0, "file_path": "D:\\docs\\contract.pdf",
                  "text": "主合同规定交割期为 30 天。"},
            102: {"id": 102, "file_id": 2, "seq": 0, "file_path": "D:\\docs\\addendum.pdf",
                  "text": "补充协议确认交割期不变。"},
        }

        with mock.patch.object(llm, "embed_available", return_value=False), \
             mock.patch.object(llm, "chat_available", return_value=True), \
             mock.patch.object(llm, "get_chat_client", return_value=_FakeChat()), \
             mock.patch.object(rag, "_retrieve", return_value=([(101, 0.9), (102, 0.8)], "fts", None)), \
             mock.patch.object(rag, "_rows_in_order", return_value=fake_rows), \
             mock.patch.object(rag.reranker, "active", return_value=False), \
             mock.patch.object(user_memory, "on_qa_turn", return_value={"ok": True}):
            res = rag.ask("交割期是多久？")

        # SYSTEM_PROMPT 恒定不变（KV-Cache 友好）
        self.assertEqual(captured["messages"][0]["content"], rag.SYSTEM_PROMPT)
        user_msg = captured["messages"][-1]["content"]
        self.assertIn("【用户长期记忆（跨会话偏好与背景）】", user_msg)
        self.assertIn("回答必须简洁分点，重点加粗", user_msg)
        # 引用编号 [1][2] 与 sources 完全不受个人记忆卡影响
        self.assertEqual(len(res["sources"]), 2)
        self.assertEqual([s["index"] for s in res["sources"]], [1, 2])
        self.assertEqual(res["cited"], [1, 2])

        # 无文档命中时，显式“记住：...”指令仍应写入个人记忆并返回确认
        with mock.patch.object(llm, "embed_available", return_value=False), \
             mock.patch.object(llm, "chat_available", return_value=True), \
             mock.patch.object(rag, "_retrieve", return_value=([], "fts", None)), \
             mock.patch.object(rag, "_rows_in_order", return_value={}), \
             mock.patch.object(rag.reranker, "active", return_value=False):
            res_rem = rag.ask("记住：以后所有财务报告都优先列出风险点")
        self.assertIn("已记住", res_rem["answer"])
        self.assertTrue(
            any("财务报告" in f["text"] for f in user_memory.list_facts(state="active"))
        )

    def test_06_switch_data_dir_migrates_shihai_completely(self):
        """db.switch_data_dir() 完整迁移 shihai/（memory.db、影子队列、memory_md）并重建单例。"""
        with mock.patch.object(llm, "embed_available", return_value=False):
            user_memory.add_fact("我的默认审阅重点是违约责任条款", kind="hard", topic="work:focus")
            mem_old = user_memory.get_memory()
            mem_old.shadow_write([{"text": "偏好简洁表格", "kind": "hard", "topic": "pref:output"}])
            os.makedirs(mem_old.md_dir(), exist_ok=True)
            with open(os.path.join(mem_old.md_dir(), "sample.md"), "w", encoding="utf-8") as f:
                f.write("# sample\n")

            new_dir = tempfile.mkdtemp(prefix="fb_new_dir_", dir=_SANDBOX_ROOT)
            res = db.switch_data_dir(new_dir, mode="copy")
            self.assertTrue(res["ok"], res)

            # 校验目标目录结构完整
            new_shihai = os.path.join(new_dir, "shihai")
            self.assertTrue(os.path.isfile(os.path.join(new_shihai, "memory.db")))
            self.assertTrue(os.path.isfile(os.path.join(new_shihai, "memory_shadow.jsonl")))
            self.assertTrue(os.path.isfile(os.path.join(new_shihai, "memory_md", "sample.md")))

            # 单例已重建并指向新目录，所有记忆与影子候选可读
            mem_new = user_memory.get_memory()
            self.assertEqual(os.path.normcase(mem_new.data_dir), os.path.normcase(new_shihai))
            facts = user_memory.list_facts(state="active")
            self.assertTrue(any("违约责任条款" in f["text"] for f in facts), facts)
            self.assertEqual(len(user_memory.shadow_list()), 1)

    def test_07_kb_mind_replay_self_heal_quote_and_adjudicate(self):
        """Phase 3：验证 kb_mind 事件流全量重放自愈、quote 原文逐字校验、余弦+LLM 四操作裁决。"""
        with mock.patch.object(llm, "embed_available", return_value=False):
            r1 = kb_mind.add_fact("交割期限为签约后 30 个工作日", topic="合同", tier="core", pinned=True)
            r2 = kb_mind.add_fact("项目预算上限为 200 万元", topic="预算", tier="note")
            self.assertTrue(r1["ok"] and r2["ok"])
            fid1 = r1["fact"]["fid"]
            fid2 = r2["fact"]["fid"]

            kb_mind.edit_fact(fid1, "交割期限为签约后 45 个工作日")
            kb_mind.invalidate_fact(fid2)
            kb_mind.restore_fact(fid2)

            # 人为清空物化视图 kb_facts，模拟异常损坏
            conn = db.get_conn()
            try:
                conn.execute("DELETE FROM kb_facts")
                conn.commit()
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM kb_facts").fetchone()[0], 0)
            finally:
                conn.close()

            # doctor() 检测到事件流与物化视图不一致，自动全量重放自愈
            doc = kb_mind.doctor()
            self.assertTrue(doc["ok"], doc)
            self.assertTrue(doc["replayed"])
            self.assertEqual(doc["total"], 2)
            facts = {f["fid"]: f for f in kb_mind.list_facts()}
            self.assertEqual(facts[fid1]["text"], "交割期限为签约后 45 个工作日")
            self.assertTrue(facts[fid1]["pinned"])
            self.assertEqual(facts[fid2]["state"], "active")

            # 原文逐字校验
            src_text = "甲方须在签约后 45 个工作日内完成全部设备交割。"
            self.assertTrue(kb_mind.verify_quote("签约后 45 个工作日内完成", [src_text]))
            self.assertFalse(kb_mind.verify_quote("签约后 90 天内免责退款", [src_text]))

            # 余弦相似度 + LLM 四操作裁决
            existing = kb_mind.list_facts(state="active")
            # 1) 余弦 >= 0.92 → NOOP
            act, tfid, _ = kb_mind.adjudicate_candidate(
                "交割期限为 45 个工作日", "合同", existing,
                embed_fn=lambda texts: [[1.0, 0.0], [0.99, 0.05], [0.0, 1.0]],
            )
            self.assertEqual(act, "NOOP")
            self.assertEqual(tfid, existing[0]["fid"])

            # 2) 0.85 <= 余弦 < 0.92 + LLM 裁决 UPDATE
            act_u, tfid_u, _ = kb_mind.adjudicate_candidate(
                "交割期限为签约后 45 个工作日（含验收）", "合同", existing,
                embed_fn=lambda texts: [[1.0, 0.0], [0.88, 0.475], [0.0, 1.0]],
                llm_fn=lambda p: '{"op":"UPDATE"}',
            )
            self.assertEqual(act_u, "UPDATE")
            self.assertEqual(tfid_u, existing[0]["fid"])

            # 3) 0.85 <= 余弦 < 0.92 + LLM 裁决 SUPERSEDE
            act_s, tfid_s, _ = kb_mind.adjudicate_candidate(
                "交割期限变更为 60 个工作日", "合同", existing,
                embed_fn=lambda texts: [[1.0, 0.0], [0.88, 0.475], [0.0, 1.0]],
                llm_fn=lambda p: '{"op":"SUPERSEDE"}',
            )
            self.assertEqual(act_s, "SUPERSEDE")
            self.assertEqual(tfid_s, existing[0]["fid"])

            # 4) 余弦 < 0.85 → ADD
            act_a, tfid_a, _ = kb_mind.adjudicate_candidate(
                "质保期为三年", "质保", existing,
                embed_fn=lambda texts: [[0.0, 0.0, 1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
            )
            self.assertEqual(act_a, "ADD")
            self.assertEqual(tfid_a, "")

    def test_08_edge_cases_and_shadow_quote_filter(self):
        """边界输入校验 + extract_shadow_from_qa 原文逐字过滤幻觉摘录。"""
        with mock.patch.object(llm, "embed_available", return_value=False):
            self.assertFalse(user_memory.add_fact("")["ok"])
            self.assertFalse(user_memory.edit_fact("", "abc")["ok"])
            self.assertFalse(user_memory.forget_fact("nonexistent")["ok"])
            self.assertFalse(user_memory.restore_fact("nonexistent")["ok"])
            self.assertEqual(user_memory.get_card(topic_prefixes="nonexistent:"), "")

            # extract_shadow_from_qa：真实摘录保留，编造摘录被清空
            fake_payload = json.dumps([
                {
                    "topic": "质保",
                    "tier": "core",
                    "text": "设备质保期为 36 个月",
                    "quote": "设备质保期为 36 个月，自验收合格之日起算",
                    "source_index": 1,
                },
                {
                    "topic": "付款",
                    "tier": "note",
                    "text": "尾款需在 7 日内结清",
                    "quote": "这是一句文档里完全不存在的幻觉摘录",
                    "source_index": 1,
                },
            ], ensure_ascii=False)

            class _FakeExtractChat:
                def chat(self, *a, **kw):
                    return fake_payload

            with mock.patch.object(llm, "chat_available", return_value=True), \
                 mock.patch.object(llm, "get_chat_client", return_value=_FakeExtractChat()):
                res = kb_mind.extract_shadow_from_qa(
                    "质保和付款怎么规定？",
                    "设备质保期为 36 个月，自验收合格之日起算。这是一句文档里完全不存在的幻觉摘录。",
                    sources=[{
                        "index": 1,
                        "file": "D:\\docs\\warranty.pdf",
                        "locator": "第2页",
                        "snippet": "设备质保期为 36 个月，自验收合格之日起算。",
                    }],
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["added"], 2)
            by_topic = {it["topic"]: it for it in res["items"]}
            self.assertIn("36 个月", by_topic["质保"]["quote"])
            self.assertEqual(by_topic["付款"]["quote"], "")
            self.assertIn("逐字校验", by_topic["付款"]["reason"])

    def test_09_mem_graph_clustering_and_edges(self):
        """验证 mem_graph() 分类枢纽聚类、节点元数据保留、关联边保留及状态过滤。"""
        api = Api()
        with mock.patch.object(llm, "embed_available", return_value=False):
            # 空库应返回合法空图
            empty_g = api.mem_graph(state="active")
            self.assertTrue(empty_g["ok"])
            self.assertEqual(empty_g["nodes"], [])
            self.assertEqual(empty_g["edges"], [])

            # 同分类添加多条记忆（各自带不同 hash 槽位）
            r1 = api.mem_add("对比文档优先用 Markdown 表格", kind="hard", topic="pref:output", pinned=True)
            r2 = api.mem_add("回答尽量分点并加粗重点", kind="general", topic="pref:output", pinned=False)
            r3 = api.mem_add("发票归档按年份分目录", kind="hard", topic="pref:organize", pinned=False)
            r4 = api.mem_add("负责华东区采购合规项目", kind="temp", topic="work:project", pinned=False)
            self.assertTrue(all(r["ok"] for r in (r1, r2, r3, r4)))

            # 手动向 edges 表写入 semantic / coattr 边，验证透传保留
            mem = user_memory.get_memory()
            c = sqlite3.connect(mem.db_path)
            try:
                c.execute(
                    "INSERT OR REPLACE INTO edges(a_fid, b_fid, strength, ts, rel) "
                    "VALUES(?, ?, ?, ?, ?)",
                    (r1["fid"], r3["fid"], 0.78, 1700000000.0, "semantic"),
                )
                c.execute(
                    "INSERT OR REPLACE INTO edges(a_fid, b_fid, strength, ts, rel) "
                    "VALUES(?, ?, ?, ?, ?)",
                    (r2["fid"], r4["fid"], 0.62, 1700000000.0, "coattr"),
                )
                c.commit()
            finally:
                c.close()

            g = api.mem_graph(state="active")
            self.assertTrue(g["ok"])
            hubs = [n for n in g["nodes"] if n["type"] == "hub"]
            facts = [n for n in g["nodes"] if n["type"] == "fact"]
            hub_ids = {h["id"] for h in hubs}
            self.assertEqual(
                hub_ids,
                {"hub:cat:pref:output", "hub:cat:pref:organize", "hub:cat:work:project"},
            )
            self.assertEqual(len(facts), 4)

            # 两条 pref:output 记忆都应挂在同一个 hub:cat:pref:output 下
            contains_edges = [e for e in g["edges"] if e["kind"] == "contains"]
            output_children = {
                e["target"] for e in contains_edges if e["source"] == "hub:cat:pref:output"
            }
            self.assertEqual(output_children, {r1["fid"], r2["fid"]})

            # 节点元数据完整保留
            f1 = next(n for n in facts if n["fid"] == r1["fid"])
            self.assertEqual(f1["text"], "对比文档优先用 Markdown 表格")
            self.assertEqual(f1["kind"], "hard")
            self.assertEqual(f1["state"], "active")
            self.assertTrue(f1["pinned"])
            self.assertEqual(f1["category"], "pref:output")
            self.assertIn("score", f1)
            self.assertIn("mentions", f1)
            self.assertIn("last_ts", f1)

            # 跨记忆边（cooccur / semantic / coattr）完整保留
            edge_kinds = {e["kind"] for e in g["edges"]}
            self.assertIn("semantic", edge_kinds)
            self.assertIn("coattr", edge_kinds)
            self.assertIn("cooccur", edge_kinds)

            # 软遗忘一条后验证 state 过滤（active / forgotten / all）
            api.mem_forget(r4["fid"])
            g_act = api.mem_graph(state="active")
            self.assertEqual(len([n for n in g_act["nodes"] if n["type"] == "fact"]), 3)
            self.assertNotIn("hub:cat:work:project", {n["id"] for n in g_act["nodes"]})

            g_fg = api.mem_graph(state="forgotten")
            fg_facts = [n for n in g_fg["nodes"] if n["type"] == "fact"]
            self.assertEqual(len(fg_facts), 1)
            self.assertEqual(fg_facts[0]["fid"], r4["fid"])

            g_all = api.mem_graph(state="all")
            self.assertEqual(len([n for n in g_all["nodes"] if n["type"] == "fact"]), 4)

    def test_10_kb_fact_permanent_delete_and_purge_archived(self):
        """验证单条彻底删除与一键清空已归档（kb_mind + Api）：FTS 同步、清悬空引用、不碰原文件、doctor() 不复活。"""
        api = Api()
        with mock.patch.object(llm, "embed_available", return_value=False):
            # 1) 边界：空 fid、非字符串 fid 或不存在的 fid
            self.assertFalse(kb_mind.delete_fact_permanently("")["ok"])
            self.assertFalse(kb_mind.delete_fact_permanently(None)["ok"])
            self.assertFalse(kb_mind.delete_fact_permanently(123)["ok"])
            self.assertFalse(api.kb_fact_delete("kb-nonexistent-999")["ok"])
            self.assertEqual(api.kb_facts_purge_archived(), {"ok": True, "deleted": 0})

            # 准备一个真实临时文件作为 src_path，验证彻底删除绝不触碰硬盘原文件
            src_doc = os.path.join(self._case_dir, "contract_source.txt")
            with open(src_doc, "w", encoding="utf-8") as f:
                f.write("甲方须在签约后 30 个工作日内完成交割。\n")

            # 创建 4 条知识卡：f1（将被 f2 替代）、f2（替代 f1，挂源文档）、f3（将被归档）、f4（保持 active）
            r1 = kb_mind.add_fact("旧版交割期限为 15 天", topic="合同", tier="note")
            self.assertTrue(r1["ok"], r1)
            fid1 = r1["fact"]["fid"]

            r2 = kb_mind.add_fact(
                "新版交割期限为 30 个工作日", topic="合同", tier="core",
                quote="签约后 30 个工作日内完成交割", src_path=src_doc,
                pinned=True, supersede_fid=fid1,
            )
            self.assertTrue(r2["ok"], r2)
            fid2 = r2["fact"]["fid"]

            r3 = kb_mind.add_fact("测试草稿待归档", topic="草稿", tier="temp")
            r4 = kb_mind.add_fact("长期有效核心规范", topic="规范", tier="core", pinned=True)
            self.assertTrue(r3["ok"] and r4["ok"])
            fid3 = r3["fact"]["fid"]
            fid4 = r4["fact"]["fid"]

            # 确认 fid1 已被 fid2 替代，并构造一条指向 fid2 的 pending UPDATE 影子条目
            f1_before = next(f for f in kb_mind.list_facts() if f["fid"] == fid1)
            self.assertEqual(f1_before["state"], "superseded")
            self.assertEqual(f1_before["superseded_by"], fid2)
            sh_upd = kb_mind.enqueue_shadow("UPDATE", "补充交割细则", topic="合同", target_fid=fid2)
            self.assertTrue(sh_upd["ok"], sh_upd)

            # 2) 通过 Api 彻底删除 fid2
            del_res = api.kb_fact_delete(fid2)
            self.assertTrue(del_res["ok"], del_res)
            self.assertEqual(del_res["fid"], fid2)

            # 硬盘上的源文档完好无损
            self.assertTrue(os.path.isfile(src_doc))

            # fid2 从 kb_facts 与 kb_fact_events 均已彻底清除
            conn = db.get_conn()
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM kb_facts WHERE fid=?", (fid2,)).fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM kb_fact_events WHERE fid=?", (fid2,)).fetchone()[0], 0)
                n_f = conn.execute("SELECT COUNT(*) FROM kb_facts").fetchone()[0]
                n_fts = conn.execute("SELECT COUNT(*) FROM kb_facts_fts").fetchone()[0]
                self.assertEqual(n_f, n_fts)
            finally:
                conn.close()

            # 指向 fid2 的 pending UPDATE 影子条目应自动降级为 ADD 且清空 target_fid，不再卡成僵尸项
            pend_sh = kb_mind.list_shadow("pending")
            sh_after = next(s for s in pend_sh if s["id"] == sh_upd["item"]["id"])
            self.assertEqual(sh_after["action"], "ADD")
            self.assertEqual(sh_after["target_fid"], "")
            self.assertTrue(kb_mind.dismiss_shadow(sh_after["id"])["ok"])

            # fid1 上指向 fid2 的悬空 superseded_by 引用已被清空，且全量事件重放后也不会复活悬空引用
            f1_after = next(f for f in kb_mind.list_facts() if f["fid"] == fid1)
            self.assertEqual(f1_after["superseded_by"], "")
            kb_mind.replay_facts()
            f1_replayed = next(f for f in kb_mind.list_facts() if f["fid"] == fid1)
            self.assertEqual(f1_replayed["superseded_by"], "")

            # FTS 检索不再命中已删除的 fid2
            hits = kb_mind.search_facts("30 个工作日", limit=10, include_pinned=False)
            self.assertFalse(any(h["fid"] == fid2 for h in hits), hits)

            # doctor() 体检健康且不复活 fid2
            doc1 = kb_mind.doctor()
            self.assertTrue(doc1["ok"], doc1)
            self.assertTrue(doc1["fts_synced"], doc1)
            self.assertFalse(doc1["replayed"], doc1)
            self.assertNotIn(fid2, {f["fid"] for f in kb_mind.list_facts()})

            # 3) 将 fid3 归档（state='dead'），此时非 active 共有 fid1(superseded) + fid3(dead) 两条
            self.assertTrue(kb_mind.invalidate_fact(fid3)["ok"])
            purge_res = api.kb_facts_purge_archived()
            self.assertTrue(purge_res["ok"], purge_res)
            self.assertEqual(purge_res["deleted"], 2)

            # 仅剩 active 的 fid4
            rem = kb_mind.list_facts()
            self.assertEqual([f["fid"] for f in rem], [fid4])

            # 对应事件流也已彻底清除，FTS 保持同步
            conn = db.get_conn()
            try:
                ev_fids = {r[0] for r in conn.execute("SELECT DISTINCT fid FROM kb_fact_events").fetchall()}
                self.assertEqual(ev_fids, {fid4})
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM kb_facts").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM kb_facts_fts").fetchone()[0],
                )
            finally:
                conn.close()

            # doctor() 体检健康，且即使人为清空 kb_facts 触发全量重放自愈，也绝不复活已删除/清空的卡片
            doc2 = kb_mind.doctor()
            self.assertTrue(doc2["ok"], doc2)
            self.assertTrue(doc2["fts_synced"], doc2)
            self.assertEqual(doc2["total"], 1)

            conn = db.get_conn()
            try:
                conn.execute("DELETE FROM kb_facts")
                conn.commit()
            finally:
                conn.close()
            doc3 = kb_mind.doctor()
            self.assertTrue(doc3["ok"], doc3)
            self.assertTrue(doc3["replayed"], doc3)
            self.assertEqual(doc3["total"], 1)
            self.assertEqual([f["fid"] for f in kb_mind.list_facts()], [fid4])

    def test_11_extract_from_scope_auto_commit(self):
        """验证 extract_shadow_from_scope(..., auto_commit=True) 经逐字校验与冲突裁决直接入库，不入影子队列。"""
        api = Api()
        vault = tempfile.mkdtemp(prefix="fb_extract_vault_", dir=self._case_dir)
        from backend.knowledge import indexer
        fld_res = indexer.add_folder(vault, source="manual")
        fid_folder = fld_res["id"]

        with mock.patch.object(llm, "embed_available", return_value=False):
            note = kb_mind.save_markdown_note(
                fid_folder,
                "Policy.md",
                "# 报销制度\n\n差旅住宿费一线城市上限为每晚 600 元，须在返程后 15 个工作日内提交电子发票。\n",
            )
            self.assertTrue(note["ok"], note)

            fake_payload = json.dumps([
                {
                    "topic": "报销制度",
                    "tier": "core",
                    "text": "一线城市差旅住宿费上限为每晚 600 元",
                    "quote": "差旅住宿费一线城市上限为每晚 600 元",
                    "source_index": 1,
                },
                {
                    "topic": "报销制度",
                    "tier": "note",
                    "text": "差旅报销须在返程后 15 个工作日内提交电子发票",
                    "quote": "这是一句文档中不存在的幻觉摘录",
                    "source_index": 1,
                },
                {
                    # 同批次重复条目应被内存 existing 列表拦截为 NOOP
                    "topic": "报销制度",
                    "tier": "core",
                    "text": "一线城市差旅住宿费上限为每晚 600 元",
                    "quote": "差旅住宿费一线城市上限为每晚 600 元",
                    "source_index": 1,
                },
            ], ensure_ascii=False)

            class _FakeScopeChat:
                def chat(self, *a, **kw):
                    return fake_payload

            with mock.patch.object(llm, "chat_available", return_value=True), \
                 mock.patch.object(llm, "get_chat_client", return_value=_FakeScopeChat()):
                res = api.kb_extract_from_scope(None, 5, True)

            self.assertTrue(res["ok"], res)
            self.assertTrue(res["committed"])
            self.assertEqual(res["added"], 2, res)
            # 未写入影子待审队列
            self.assertEqual(len(kb_mind.list_shadow("pending")), 0)

            active_facts = kb_mind.list_facts(state="active")
            self.assertEqual(len(active_facts), 2)
            by_text = {f["text"]: f for f in active_facts}
            self.assertIn("每晚 600 元", by_text["一线城市差旅住宿费上限为每晚 600 元"]["quote"])
            # 幻觉摘录应已被逐字校验清空
            self.assertEqual(by_text["差旅报销须在返程后 15 个工作日内提交电子发票"]["quote"], "")

            # 再次触发同样提炼：全部命中 NOOP，不会重复入库
            with mock.patch.object(llm, "chat_available", return_value=True), \
                 mock.patch.object(llm, "get_chat_client", return_value=_FakeScopeChat()):
                res2 = api.kb_extract_from_scope(None, 5, True)
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(res2["added"], 0)
            self.assertEqual(len(kb_mind.list_facts(state="active")), 2)

            # 验证 auto_commit=True 下的 UPDATE（原位保留 fid）与 SUPERSEDE（旧卡标 superseded + 新卡生效）
            orig_fid = by_text["一线城市差旅住宿费上限为每晚 600 元"]["fid"]
            upd_payload = json.dumps([
                {
                    "topic": "报销制度",
                    "tier": "core",
                    "text": "一线城市差旅住宿费上限为每晚 600 元（含税）",
                    "quote": "差旅住宿费一线城市上限为每晚 600 元",
                    "source_index": 1,
                },
            ], ensure_ascii=False)

            class _FakeAdjChat:
                def __init__(self, payload, op):
                    self._payload = payload
                    self._op = op

                def chat(self, messages, *a, **kw):
                    content = messages[0]["content"] if messages else ""
                    if "新候选" in content:
                        return json.dumps({"op": self._op})
                    return self._payload

            # UPDATE 分支：同专题词面重合触发 LLM 裁决 UPDATE → 原位修改且 fid 不变
            with mock.patch.object(llm, "chat_available", return_value=True), \
                 mock.patch.object(llm, "get_chat_client", return_value=_FakeAdjChat(upd_payload, "UPDATE")):
                res_upd = api.kb_extract_from_scope(None, 5, True)
            self.assertTrue(res_upd["ok"], res_upd)
            self.assertEqual(res_upd["added"], 1)
            self.assertEqual(res_upd["items"][0]["fid"], orig_fid)
            self.assertEqual(res_upd["items"][0]["text"], "一线城市差旅住宿费上限为每晚 600 元（含税）")
            self.assertEqual(len(kb_mind.list_shadow("pending")), 0)

            # SUPERSEDE 分支：冲突变更 → 旧卡变为 superseded，新卡成为 active
            sup_payload = json.dumps([
                {
                    "topic": "报销制度",
                    "tier": "core",
                    "text": "一线城市差旅住宿费上限为每晚 700 元",
                    "quote": "差旅住宿费一线城市上限为每晚 600 元",
                    "source_index": 1,
                },
            ], ensure_ascii=False)
            with mock.patch.object(llm, "chat_available", return_value=True), \
                 mock.patch.object(llm, "get_chat_client", return_value=_FakeAdjChat(sup_payload, "SUPERSEDE")):
                res_sup = api.kb_extract_from_scope(None, 5, True)
            self.assertTrue(res_sup["ok"], res_sup)
            self.assertEqual(res_sup["added"], 1)
            new_fid = res_sup["items"][0]["fid"]
            self.assertNotEqual(new_fid, orig_fid)
            all_by_fid = {f["fid"]: f for f in kb_mind.list_facts()}
            self.assertEqual(all_by_fid[orig_fid]["state"], "superseded")
            self.assertEqual(all_by_fid[orig_fid]["superseded_by"], new_fid)
            self.assertEqual(all_by_fid[new_fid]["state"], "active")
            self.assertEqual(len(kb_mind.list_shadow("pending")), 0)

    def test_12_manual_links_and_connected_graph(self):
        """验证手动连线 CRUD（防自环/反向去重/删卡清理）与 build_graph 自动语义/共现/标签/向量连边。"""
        import numpy as np
        from backend.knowledge import indexer

        api = Api()
        vault = tempfile.mkdtemp(prefix="fb_graph_vault_", dir=self._case_dir)
        fld_res = indexer.add_folder(vault, source="manual")
        fid_folder = fld_res["id"]

        with mock.patch.object(llm, "embed_available", return_value=False):
            # 1) 边界校验：空 ID 与自环拒绝
            self.assertFalse(api.kb_link_add("", "doc:1")["ok"])
            self.assertFalse(api.kb_link_add("doc:1", "")["ok"])
            self.assertFalse(api.kb_link_add("doc:1", "doc:1")["ok"])
            self.assertFalse(api.kb_link_remove("", "doc:1")["ok"])

            # 准备 2 份文档 + 共享标签 + 跨主题知识卡
            n1 = kb_mind.save_markdown_note(fid_folder, "Alpha.md", "# Alpha\n\n星海引擎核心架构说明。\n")
            n2 = kb_mind.save_markdown_note(fid_folder, "Beta.md", "# Beta\n\n星海引擎部署与运维指南。\n")
            self.assertTrue(n1["ok"] and n2["ok"])

            # 给两份文档打上同一个标签以触发 doc-doc cooccur 边
            conn = db.get_conn()
            try:
                conn.execute("INSERT OR IGNORE INTO tags(name) VALUES('星海专项')")
                tid = conn.execute("SELECT id FROM tags WHERE name='星海专项'").fetchone()["id"]
                conn.execute("INSERT OR IGNORE INTO file_tags(path, tag_id) VALUES(?,?)", (n1["path"], tid))
                conn.execute("INSERT OR IGNORE INTO file_tags(path, tag_id) VALUES(?,?)", (n2["path"], tid))
                conn.commit()
                doc_rows = conn.execute("SELECT id, path FROM kb_files ORDER BY id").fetchall()
                doc_ids = {os.path.normcase(r["path"]): f"doc:{r['id']}" for r in doc_rows}
            finally:
                conn.close()

            doc_a = doc_ids[os.path.normcase(n1["path"])]
            doc_b = doc_ids[os.path.normcase(n2["path"])]

            # 跨主题知识卡（无向量，共享「星海引擎」「容灾切换」关键词片）
            f1 = kb_mind.add_fact("星海引擎采用分布式容灾切换机制", topic="架构", tier="core", src_path=n1["path"])
            f2 = kb_mind.add_fact("星海引擎在多机房部署时支持容灾切换演练", topic="运维", tier="note", src_path=n1["path"])
            f3 = kb_mind.add_fact("季度预算审批流程需提前五个工作日提交", topic="财务", tier="note", src_path=n2["path"])
            self.assertTrue(f1["ok"] and f2["ok"] and f3["ok"])
            fid1, fid2, fid3 = f1["fact"]["fid"], f2["fact"]["fid"], f3["fact"]["fid"]

            # 2) 手动连线 CRUD + 反向去重
            lk1 = api.kb_link_add(fid1, fid3, "预算支撑")
            self.assertTrue(lk1["ok"] and not lk1["already"], lk1)
            lk_rev = api.kb_link_add(fid3, fid1, "")
            self.assertTrue(lk_rev["ok"] and lk_rev["already"], lk_rev)

            # 验证表里只有 1 条记录
            conn = db.get_conn()
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM kb_manual_links").fetchone()[0]
                self.assertEqual(cnt, 1)
            finally:
                conn.close()

            # 3) build_graph()：应包含 manual、跨主题 semantic、以及 cooccur 边，且无重复边
            g = api.kb_graph(None, 60)
            self.assertTrue(g["ok"], g)
            edges = g["edges"]
            edge_kinds = {e["kind"] for e in edges}
            self.assertIn("manual", edge_kinds, edges)
            self.assertIn("semantic", edge_kinds, edges)
            self.assertIn("cooccur", edge_kinds, edges)

            manual_edges = [e for e in edges if e["kind"] == "manual"]
            self.assertEqual(len(manual_edges), 1)
            self.assertEqual({manual_edges[0]["source"], manual_edges[0]["target"]}, {fid1, fid3})
            self.assertEqual(manual_edges[0].get("label"), "预算支撑")

            # fid1 与 fid2 跨主题应通过关键词/共现相连
            pair_f1_f2 = [e for e in edges if {e["source"], e["target"]} == {fid1, fid2}]
            self.assertTrue(len(pair_f1_f2) >= 1, edges)

            # doc_a 与 doc_b 通过共享标签相连
            pair_docs = [e for e in edges if {e["source"], e["target"]} == {doc_a, doc_b}]
            self.assertTrue(len(pair_docs) >= 1, edges)

            # 4) 反向调用 kb_link_remove 可干净移除
            rm = api.kb_link_remove(fid3, fid1)
            self.assertTrue(rm["ok"] and rm["removed"] == 1, rm)
            g2 = api.kb_graph(None, 60)
            self.assertFalse(any(e["kind"] == "manual" for e in g2["edges"]))

            # 5) 彻底删除知识卡 & 清空已归档知识卡时自动清理悬空 kb_manual_links
            self.assertTrue(api.kb_link_add(fid1, doc_b, "参考")["ok"])
            self.assertTrue(api.kb_link_add(fid2, doc_a, "归档测试")["ok"])
            self.assertTrue(api.kb_fact_delete(fid1)["ok"])

            self.assertTrue(kb_mind.invalidate_fact(fid2)["ok"])
            purge_r = api.kb_facts_purge_archived()
            self.assertTrue(purge_r["ok"] and purge_r["deleted"] >= 1, purge_r)

            conn = db.get_conn()
            try:
                rem_links = conn.execute("SELECT COUNT(*) FROM kb_manual_links").fetchone()[0]
                self.assertEqual(rem_links, 0)
            finally:
                conn.close()

            # 6) 存储向量路径：手动写入 kb_facts.vec 验证内存余弦相似度建 semantic 边
            fv1 = kb_mind.add_fact("量子加密通信协议设计", topic="安全", tier="core")
            fv2 = kb_mind.add_fact("保密传输信道校验方案", topic="合规", tier="core")
            self.assertTrue(fv1["ok"] and fv2["ok"])
            v_blob = np.asarray([0.8, 0.6, 0.0, 0.0], dtype=np.float32).tobytes()
            v_blob2 = np.asarray([0.78, 0.625, 0.0, 0.0], dtype=np.float32).tobytes()
            conn = db.get_conn()
            try:
                conn.execute("UPDATE kb_facts SET vec=? WHERE fid=?", (v_blob, fv1["fact"]["fid"]))
                conn.execute("UPDATE kb_facts SET vec=? WHERE fid=?", (v_blob2, fv2["fact"]["fid"]))
                conn.commit()
            finally:
                conn.close()

            g3 = api.kb_graph(None, 60)
            vec_sem = [
                e for e in g3["edges"]
                if e["kind"] == "semantic"
                and {e["source"], e["target"]} == {fv1["fact"]["fid"], fv2["fact"]["fid"]}
            ]
            self.assertEqual(len(vec_sem), 1, g3["edges"])
            self.assertGreaterEqual(vec_sem[0].get("strength", 0), 0.9)

            # 7) 手动连线覆盖已有边时严格去重（无重复无向对）
            self.assertTrue(api.kb_link_add(doc_a, doc_b, "强关联")["ok"])
            g4 = api.kb_graph(None, 60)
            undirected_pairs = [
                tuple(sorted((e["source"], e["target"])))
                for e in g4["edges"]
            ]
            self.assertEqual(len(undirected_pairs), len(set(undirected_pairs)), g4["edges"])
            ab_edges = [e for e in g4["edges"] if {e["source"], e["target"]} == {doc_a, doc_b}]
            self.assertEqual(len(ab_edges), 1, ab_edges)
            self.assertEqual(ab_edges[0]["kind"], "manual")

            # 8) 文档块向量 chunks.vec Doc↔Doc 余弦分支：
            #    doc_a 与 doc_b 已有手动边（最相似），doc_c 无共同标签且位于不同目录但向量相似度 >= 0.62，
            #    doc_a 应跳过已连的 doc_b 并正确与 doc_c 建立 semantic 边。
            sub_dir = tempfile.mkdtemp(prefix="fb_graph_vault_sub_", dir=self._case_dir)
            fld_res2 = indexer.add_folder(sub_dir, source="manual")
            n3 = kb_mind.save_markdown_note(
                fld_res2["id"],
                "Gamma.md",
                "# Gamma\n\n独立目录文档用于校验 chunks.vec 语义连边。\n",
            )
            self.assertTrue(n3["ok"], n3)
            n3_path = n3["path"]

            conn = db.get_conn()
            try:
                doc_rows2 = conn.execute("SELECT id, path FROM kb_files ORDER BY id").fetchall()
                fid_by_norm = {os.path.normcase(r["path"]): r["id"] for r in doc_rows2}
                id_a = fid_by_norm[os.path.normcase(n1["path"])]
                id_b = fid_by_norm[os.path.normcase(n2["path"])]
                id_c = fid_by_norm[os.path.normcase(n3_path)]
                doc_c = f"doc:{id_c}"
                va = np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32).tobytes()
                vb = np.asarray([0.99, 0.14, 0.0, 0.0], dtype=np.float32).tobytes()
                vc = np.asarray([0.85, 0.526, 0.0, 0.0], dtype=np.float32).tobytes()
                conn.execute("UPDATE chunks SET vec=? WHERE file_id=?", (va, id_a))
                conn.execute("UPDATE chunks SET vec=? WHERE file_id=?", (vb, id_b))
                conn.execute("UPDATE chunks SET vec=? WHERE file_id=?", (vc, id_c))
                conn.commit()
            finally:
                conn.close()

            g5 = api.kb_graph(None, 60)
            ac_sem = [
                e for e in g5["edges"]
                if e["kind"] == "semantic"
                and {e["source"], e["target"]} == {doc_a, doc_c}
            ]
            self.assertEqual(len(ac_sem), 1, g5["edges"])
            self.assertGreaterEqual(ac_sem[0].get("strength", 0), 0.8)


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestUserMemoryAndBackport)
    runner = unittest.TextTestRunner(verbosity=2)
    res = runner.run(suite)
    shutil.rmtree(_SANDBOX_ROOT, ignore_errors=True)
    return 0 if res.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
