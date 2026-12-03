# -*- coding: utf-8 -*-
"""识海纯标准库 MCP Server（stdio JSON-RPC 2.0，零外部 MCP SDK 依赖）。

协议版本：2024-11-05
支持方法：
- initialize / notifications/initialized / ping
- tools/list / tools/call（11 个工具）
- resources/list / resources/read（3 个资源）
"""

import json
import sys
import urllib.parse

from .core import CARD_BUDGET, ShihaiMemory
from .hub import ShihaiHub

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "shihai-memory", "version": "1.0.0"}

_NS_PROP = {
    "type": "string",
    "description": "可选命名空间（多用户/多项目隔离），省略则使用 default",
}

TOOLS = [
    {
        "name": "shihai_remember",
        "description": "向识海写入一条长期记忆（过写入门与同 topic 冲突裁决）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "一句话事实文本"},
                "kind": {
                    "type": "string",
                    "enum": ["hard", "general", "note", "temp"],
                    "default": "general",
                    "description": "重要度档位：hard 永不衰减，general 一般，note 笔记，temp 临时",
                },
                "topic": {"type": "string", "description": "可选冲突键，如 person / birthday / pref:香菜"},
                "force": {"type": "boolean", "default": False, "description": "是否跳过门 1 内容过滤"},
                "due": {"type": "number", "description": "可选到期时间戳（Unix epoch）"},
                "namespace": _NS_PROP,
            },
            "required": ["text"],
        },
    },
    {
        "name": "shihai_recall",
        "description": "从识海召回相关记忆（FTS5/关键词优先 + 联想扩散 + 可选语义召回）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "查询词或语境片段"},
                "semantic": {"type": "boolean", "default": True, "description": "是否启用联想扩散与语义兜底"},
                "namespace": _NS_PROP,
            },
            "required": ["query"],
        },
    },
    {
        "name": "shihai_card",
        "description": "生成当前语境的识海注入卡（hard 保底 + 语境命中置前 + 分数降序）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cue": {"type": "string", "default": "", "description": "当前对话语境"},
                "budget": {"type": "integer", "default": CARD_BUDGET, "description": "字数预算"},
                "namespace": _NS_PROP,
            },
        },
    },
    {
        "name": "shihai_observe_turn",
        "description": "记录一轮对话：写入 L0 原文日志、触发高精度规则抽取与既有事实提及刷新",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "用户说的话"},
                "reply": {"type": "string", "default": "", "description": "助手回复"},
                "source": {"type": "string", "default": "mcp", "description": "来源标识"},
                "mood": {"type": "number", "description": "可选情绪价效值 (-1.0 ~ 1.0)"},
                "namespace": _NS_PROP,
            },
            "required": ["query"],
        },
    },
    {
        "name": "shihai_forget",
        "description": "选择性遗忘（按关键词或 fid 作废为可恢复墓碑）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "word": {"type": "string", "description": "关键词（至少 2 字）"},
                "fid": {"type": "string", "description": "精确事实 ID（提供 fid 时优先按 fid 作废）"},
                "namespace": _NS_PROP,
            },
        },
    },
    {
        "name": "shihai_restore",
        "description": "恢复被作废的墓碑记忆（按关键词或 fid）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "word": {"type": "string", "description": "关键词（至少 2 字）"},
                "fid": {"type": "string", "description": "精确事实 ID"},
                "namespace": _NS_PROP,
            },
        },
    },
    {
        "name": "shihai_update",
        "description": "更新单条记忆：原地改字、改档位（hard/general/note/temp）或钉住/解除钉住",
        "inputSchema": {
            "type": "object",
            "properties": {
                "fid": {"type": "string", "description": "目标事实 ID"},
                "text": {"type": "string", "description": "新的事实文本（2~240 字）"},
                "kind": {"type": "string", "enum": ["hard", "general", "note", "temp"]},
                "pinned": {"type": "boolean", "description": "true 钉住豁免衰减，false 解除钉住"},
                "namespace": _NS_PROP,
            },
            "required": ["fid"],
        },
    },
    {
        "name": "shihai_upcoming",
        "description": "查看近期快到期的约定、到点待播提醒与生日预告",
        "inputSchema": {
            "type": "object",
            "properties": {
                "horizon_days": {"type": "integer", "default": 7, "description": "前瞻天数"},
                "namespace": _NS_PROP,
            },
        },
    },
    {
        "name": "shihai_recap",
        "description": "回顾某天（默认最近一个历史对话日）的对话轮次、活跃时段与原话片段",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "可选日期 YYYY-MM-DD"},
                "max_quotes": {"type": "integer", "default": 3},
                "namespace": _NS_PROP,
            },
        },
    },
    {
        "name": "shihai_shadow",
        "description": "管理影子候选通道：查看待审队列（pending）、通过率报告（report）或转正落库（approve）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["pending", "report", "approve"],
                    "default": "pending",
                },
                "ids": {
                    "description": "action=approve 时指定序号数组或 'all'",
                },
                "days": {"type": "integer", "default": 3},
                "namespace": _NS_PROP,
            },
        },
    },
    {
        "name": "shihai_status",
        "description": "获取识海健康状态、体检报告与全部命名空间列表",
        "inputSchema": {
            "type": "object",
            "properties": {
                "namespace": _NS_PROP,
            },
        },
    },
]

RESOURCES = [
    {
        "uri": "shihai://card",
        "name": "识海当前记忆注入卡",
        "description": "当前命名空间的长期记忆注入卡文本",
        "mimeType": "text/plain",
    },
    {
        "uri": "shihai://stats",
        "name": "识海健康与体检统计",
        "description": "当前命名空间的 health 与 doctor 体检 JSON",
        "mimeType": "application/json",
    },
    {
        "uri": "shihai://namespaces",
        "name": "识海命名空间列表",
        "description": "当前数据目录下全部可用命名空间",
        "mimeType": "application/json",
    },
]


_TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


class ShihaiMCPServer:
    """识海 MCP JSON-RPC 2.0 服务内核。"""

    def __init__(self, hub_or_mem):
        if isinstance(hub_or_mem, ShihaiMemory):
            self.hub = ShihaiHub(hub_or_mem.data_dir, flat_default=True)
            self.hub._instances[self.hub.default_namespace] = hub_or_mem
        elif isinstance(hub_or_mem, ShihaiHub):
            self.hub = hub_or_mem
        else:
            self.hub = ShihaiHub(str(hub_or_mem), flat_default=True)

    def _ok(self, req_id, result):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(self, req_id, code, message):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    def _tool_result(self, payload, is_error=False):
        return {
            "content": [{
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }],
            "isError": bool(is_error),
        }

    def _dispatch_tool(self, name, args):
        if name not in _TOOL_NAMES:
            return self._tool_result({"ok": False, "err": "unknown tool: " + name},
                                     is_error=True)
        args = args if isinstance(args, dict) else {}
        ns = args.get("namespace") or None
        mem = self.hub.get(ns)

        if name == "shihai_remember":
            text = str(args.get("text") or "").strip()
            kind = str(args.get("kind") or "general")
            if kind not in ("hard", "general", "note", "temp"):
                return self._tool_result(
                    {"ok": False, "err": "invalid kind: " + kind},
                    is_error=True,
                )
            topic = (str(args.get("topic") or "").strip() or None)
            force = bool(args.get("force", False))
            due = args.get("due")
            ok, reason, rep = mem.add(
                text, kind=kind, topic=topic, source="mcp",
                force=force, due=due,
            )
            fid = ""
            if ok:
                clean = text.rstrip("。，！")
                for f in reversed(mem.all_active()):
                    if f["text"] == clean:
                        fid = f["fid"]
                        break
            return self._tool_result({
                "ok": ok, "fid": fid, "reason": reason, "replaced": rep,
            }, is_error=not ok)

        if name == "shihai_recall":
            q = str(args.get("query") or "").strip()
            sem = bool(args.get("semantic", True))
            items = mem.recall(q, semantic=sem)
            return self._tool_result({"count": len(items), "items": items})

        if name == "shihai_card":
            cue = str(args.get("cue") or "")
            budget = int(args.get("budget") or CARD_BUDGET)
            return self._tool_result({"card": mem.card(budget=budget, cue=cue)})

        if name == "shihai_observe_turn":
            q = str(args.get("query") or "")
            ans = str(args.get("reply") or "")
            src = str(args.get("source") or "mcp")
            mood = args.get("mood")
            mem.observe_turn(q, ans, source=src, mood=mood)
            return self._tool_result({"ok": True})

        if name == "shihai_forget":
            fid = str(args.get("fid") or "").strip()
            if fid:
                ok = mem.forget_by_fid(fid)
                return self._tool_result({"ok": ok, "fid": fid}, is_error=not ok)
            word = str(args.get("word") or "").strip()
            n = mem.forget(word)
            return self._tool_result({"ok": True, "count": n})

        if name == "shihai_restore":
            fid = str(args.get("fid") or "").strip()
            if fid:
                ok = mem.restore_fid(fid)
                return self._tool_result({"ok": ok, "fid": fid}, is_error=not ok)
            word = str(args.get("word") or "").strip()
            n, texts = mem.restore(word)
            return self._tool_result({"ok": True, "count": n, "restored": texts})

        if name == "shihai_update":
            fid = str(args.get("fid") or "").strip()
            if not fid:
                return self._tool_result({"ok": False, "err": "fid required"},
                                         is_error=True)
            changed = False
            if "text" in args and args["text"] is not None:
                if not mem.edit_fid(fid, str(args["text"])):
                    return self._tool_result({"ok": False, "err": "edit failed"},
                                             is_error=True)
                changed = True
            if "kind" in args and args["kind"] is not None:
                if not mem.set_tier(fid, str(args["kind"])):
                    return self._tool_result({"ok": False, "err": "tier failed"},
                                             is_error=True)
                changed = True
            if "pinned" in args and args["pinned"] is not None:
                if not mem.pin(fid, on=bool(args["pinned"])):
                    return self._tool_result({"ok": False, "err": "pin failed"},
                                             is_error=True)
                changed = True
            return self._tool_result({"ok": changed, "fid": fid},
                                     is_error=not changed)

        if name == "shihai_upcoming":
            days = int(args.get("horizon_days") or 7)
            return self._tool_result({
                "upcoming": mem.upcoming(horizon_days=days),
                "due": mem.check_due(),
                "preview": mem.due_preview(),
            })

        if name == "shihai_recap":
            date = (str(args.get("date") or "").strip() or None)
            max_q = int(args.get("max_quotes") or 3)
            return self._tool_result({
                "recap": mem.recap(date=date, max_quotes=max_q),
            })

        if name == "shihai_shadow":
            act = str(args.get("action") or "pending").strip().lower()
            if act == "pending":
                items = [
                    {"idx": i, **it}
                    for i, (_bi, it) in enumerate(mem.shadow_pending())
                ]
                return self._tool_result({"count": len(items), "items": items})
            if act == "report":
                days = int(args.get("days") or 3)
                return self._tool_result(mem.shadow_report(days=days))
            if act == "approve":
                raw_ids = args.get("ids", "all")
                ids = (None if (raw_ids is None or raw_ids == "all")
                       else [int(x) for x in raw_ids])
                ok_n, skip_n = mem.approve_shadow(ids)
                return self._tool_result({
                    "ok": True, "approved": ok_n, "skipped": skip_n,
                })
            return self._tool_result({"ok": False, "err": "unknown action"},
                                     is_error=True)

        if name == "shihai_status":
            return self._tool_result({
                "health": mem.health(),
                "doctor": mem.doctor(),
                "namespaces": self.hub.list_namespaces(),
            })

        return self._tool_result({"ok": False, "err": "unknown tool: " + name},
                                 is_error=True)

    def _read_resource(self, uri):
        parsed = urllib.parse.urlsplit(uri or "")
        qs = urllib.parse.parse_qs(parsed.query)
        ns = (qs.get("ns") or [""])[-1].strip() or None
        base_uri = "%s://%s" % (parsed.scheme, parsed.netloc)
        if base_uri == "shihai://card":
            mem = self.hub.get(ns)
            return {
                "contents": [{
                    "uri": uri,
                    "mimeType": "text/plain",
                    "text": mem.card() or "",
                }]
            }
        if base_uri == "shihai://stats":
            mem = self.hub.get(ns)
            return {
                "contents": [{
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(
                        {"health": mem.health(), "doctor": mem.doctor()},
                        ensure_ascii=False,
                    ),
                }]
            }
        if base_uri == "shihai://namespaces":
            return {
                "contents": [{
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(
                        {"namespaces": self.hub.list_namespaces()},
                        ensure_ascii=False,
                    ),
                }]
            }
        raise KeyError("unknown resource: " + str(uri))

    def handle_message(self, msg):
        """处理单条 JSON-RPC 2.0 消息；通知返回 None，请求返回响应 dict。"""
        if not isinstance(msg, dict):
            return self._err(None, -32600, "Invalid Request")
        req_id = msg.get("id")
        method = msg.get("method")
        raw_params = msg.get("params")
        if raw_params is None:
            params = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            if req_id is None:
                return None
            return self._err(req_id, -32602, "params must be object")

        # 通知（无 id）
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return self._ok(req_id, {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": SERVER_INFO,
                })
            if method == "ping":
                return self._ok(req_id, {})
            if method == "tools/list":
                return self._ok(req_id, {"tools": TOOLS})
            if method == "tools/call":
                name = str(params.get("name") or "")
                args = params.get("arguments") or {}
                return self._ok(req_id, self._dispatch_tool(name, args))
            if method == "resources/list":
                return self._ok(req_id, {"resources": RESOURCES})
            if method == "resources/read":
                uri = str(params.get("uri") or "")
                return self._ok(req_id, self._read_resource(uri))
            return self._err(req_id, -32601, "Method not found: %s" % method)
        except KeyError as e:
            return self._err(req_id, -32602, str(e))
        except ValueError as e:
            return self._err(req_id, -32602, str(e))
        except Exception as e:
            return self._err(req_id, -32603,
                             "%s: %s" % (e.__class__.__name__, e))

    def serve_stdio(self, stdin=None, stdout=None):
        """标准 stdio 行分隔 JSON-RPC 2.0 主循环。"""
        inp = stdin if stdin is not None else sys.stdin
        out = stdout if stdout is not None else sys.stdout
        for raw in inp:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                resp = self._err(None, -32700, "Parse error")
            else:
                resp = self.handle_message(msg)
            if resp is not None:
                out.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out.flush()
