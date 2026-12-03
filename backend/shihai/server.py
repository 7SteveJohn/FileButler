# -*- coding: utf-8 -*-
"""识海纯标准库 HTTP 服务：同时托管记忆星图 UI + 兼容 /api/* + 标准 /v1/* REST API。

安全默认：
- 仅监听 127.0.0.1:9690（如需外网暴露请显式指定 --host 与 --api-key）
- 命名空间经 ?ns= 或 X-Shihai-Namespace 路由，严格防目录穿越
- forget-all 强制要求请求体 {"confirm": true}
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

from .core import CARD_BUDGET, ShihaiMemory
from .hub import ShihaiHub
from .memview_page import PAGE

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9690
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOCK = threading.Lock()
_SERVERS = {}


class ShihaiHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_cls, hub, api_key="",
                 cors_origin="", llm_fn=None):
        self.hub = hub
        self.api_key = (api_key or "").strip()
        self.cors_origin = (cors_origin or "").strip()
        self.llm_fn = llm_fn
        super().__init__(server_address, handler_cls)


class ShihaiHandler(BaseHTTPRequestHandler):
    """统一处理星图 UI、/api/* 兼容接口与 /v1/* REST API。"""

    def _parsed(self):
        p = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(p.query, keep_blank_values=True)
        return p.path, {k: v[-1] for k, v in qs.items()}

    def _send(self, code, ctype, body):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if self.server.cors_origin:
                self.send_header("Access-Control-Allow-Origin",
                                 self.server.cors_origin)
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, Authorization, X-API-Key, X-Shihai-Namespace",
                )
                self.send_header(
                    "Access-Control-Allow-Methods",
                    "GET, POST, PATCH, DELETE, OPTIONS",
                )
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                OSError):
            pass

    def _json(self, code, payload):
        self._send(
            code,
            "application/json; charset=utf-8",
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        )

    def _check_auth(self):
        expected = self.server.api_key
        if not expected:
            return True
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer ") and auth[7:].strip() == expected:
            return True
        if (self.headers.get("X-API-Key") or "").strip() == expected:
            return True
        self._json(401, {"ok": False, "err": "unauthorized"})
        return False

    def _read_json(self, allow_empty=False):
        try:
            raw_len = self.headers.get("Content-Length")
            n = int(raw_len or 0)
            if n == 0 and allow_empty:
                return {}
            if n <= 0 or n > 1048576:
                raise ValueError("invalid content length")
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("json body must be object")
            return data
        except Exception:
            self._json(400, {"ok": False, "err": "bad json"})
            return None

    def _get_mem(self, qs):
        ns = (qs.get("ns") or self.headers.get("X-Shihai-Namespace") or "").strip()
        try:
            return self.server.hub.get(ns or None)
        except ValueError as e:
            self._json(400, {"ok": False, "err": str(e)})
            return None

    def do_OPTIONS(self):
        self._send(204, "text/plain; charset=utf-8", b"")

    # ---------- GET ----------

    _GET_ROUTES = frozenset((
        "/api/graph",
        "/api/overview",
        "/v1/memories",
        "/v1/memories/upcoming",
        "/v1/memories/due",
        "/v1/memories/preview",
        "/v1/memories/live-note",
        "/v1/memories/rhythm",
        "/v1/memories/predict",
        "/v1/memories/recap",
        "/v1/shadow/pending",
        "/v1/shadow/report",
        "/v1/ops/health",
        "/v1/ops/doctor",
        "/v1/ops/audit",
    ))

    _POST_ROUTES = frozenset((
        "/api/edit",
        "/v1/memories",
        "/v1/memories/recall",
        "/v1/memories/card",
        "/v1/memories/observe",
        "/v1/memories/forget",
        "/v1/memories/restore",
        "/v1/memories/forget-all",
        "/v1/memories/calibrate",
        "/v1/shadow/write",
        "/v1/shadow/adjudicate",
        "/v1/shadow/approve",
        "/v1/ops/backup",
        "/v1/ops/night",
    ))

    def do_GET(self):
        path, qs = self._parsed()
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
            return
        if path == "/favicon.ico":
            self._send(204, "text/plain; charset=utf-8", b"")
            return
        if not self._check_auth():
            return

        # 全局命名空间列表（不绑定单命名空间）
        if path == "/v1/namespaces":
            self._json(200, {
                "ok": True,
                "namespaces": self.server.hub.list_namespaces(),
            })
            return

        if path not in self._GET_ROUTES:
            self._json(404, {"ok": False, "err": "not found"})
            return

        mem = self._get_mem(qs)
        if mem is None:
            return

        try:
            # --- 兼容 /api/*（星图工作台） ---
            if path == "/api/graph":
                self._json(200, mem.graph())
            elif path == "/api/overview":
                shadow = [
                    {
                        "idx": i,
                        "text": it.get("text", ""),
                        "kind": it.get("kind") or "general",
                        "verdict": it.get("verdict") or "",
                        "similar_text": it.get("similar_text") or "",
                    }
                    for i, (_bi, it) in enumerate(mem.shadow_pending())
                ]
                self._json(200, {
                    "ok": True,
                    "health": mem.health(),
                    "doctor": mem.doctor(),
                    "card": mem.card(),
                    "shadow": shadow,
                })
            # --- 标准 /v1/* ---
            elif path == "/v1/memories":
                items = mem.all_active()
                self._json(200, {"ok": True, "count": len(items), "items": items})
            elif path == "/v1/memories/upcoming":
                days = int(qs.get("days") or 2)
                items = mem.upcoming(horizon_days=days)
                self._json(200, {"ok": True, "items": items})
            elif path == "/v1/memories/due":
                items = mem.check_due()
                self._json(200, {"ok": True, "items": items})
            elif path == "/v1/memories/preview":
                horizon_h = float(qs.get("horizon_h") or 24)
                min_h = float(qs.get("min_h") or 2)
                items = mem.due_preview(horizon_h=horizon_h, min_h=min_h)
                self._json(200, {"ok": True, "items": items})
            elif path == "/v1/memories/live-note":
                items = mem.live_note()
                self._json(200, {"ok": True, "items": items})
            elif path == "/v1/memories/rhythm":
                days = int(qs.get("days") or 14)
                self._json(200, {
                    "ok": True,
                    "histogram": mem.rhythm(days=days),
                    "active_now": mem.rhythm_now(days=days),
                })
            elif path == "/v1/memories/predict":
                days = int(qs.get("days") or 14)
                top = int(qs.get("top") or 2)
                self._json(200, {
                    "ok": True,
                    "items": mem.predict(days=days, top=top),
                })
            elif path == "/v1/memories/recap":
                date = (qs.get("date") or "").strip() or None
                self._json(200, {"ok": True, "recap": mem.recap(date=date)})
            elif path == "/v1/shadow/pending":
                items = [
                    {"idx": i, **it}
                    for i, (_bi, it) in enumerate(mem.shadow_pending())
                ]
                self._json(200, {"ok": True, "count": len(items), "items": items})
            elif path == "/v1/shadow/report":
                days = int(qs.get("days") or 3)
                self._json(200, {"ok": True, "report": mem.shadow_report(days=days)})
            elif path == "/v1/ops/health":
                h = mem.health()
                self._json(200 if h.get("ok") else 500, h)
            elif path == "/v1/ops/doctor":
                self._json(200, mem.doctor())
            elif path == "/v1/ops/audit":
                days = int(qs.get("days") or 30)
                self._json(200, {"ok": True, "audit": mem.audit(days=days)})
        except (ValueError, TypeError) as e:
            self._json(400, {"ok": False, "err": str(e)})
        except Exception as e:
            self._json(500, {"ok": False, "err": "%s: %s" % (e.__class__.__name__, e)})

    # ---------- POST ----------

    def do_POST(self):
        path, qs = self._parsed()
        if not self._check_auth():
            return

        # /v1/memories/{fid}/restore
        restore_fid = ""
        if path.startswith("/v1/memories/") and path.endswith("/restore"):
            cand = urllib.parse.unquote(
                path[len("/v1/memories/"):-len("/restore")]
            ).strip("/")
            if cand and "/" not in cand:
                restore_fid = cand

        if not restore_fid and path not in self._POST_ROUTES:
            self._json(404, {"ok": False, "err": "not found"})
            return

        mem = self._get_mem(qs)
        if mem is None:
            return

        if restore_fid:
            ok = mem.restore_fid(restore_fid)
            self._json(200 if ok else 404, {
                "ok": ok, "fid": restore_fid,
                "err": "" if ok else "该条不是墓碑或不存在",
            })
            return

        # 兼容 /api/edit
        if path == "/api/edit":
            req = self._read_json()
            if req is None:
                return
            self._handle_legacy_edit(mem, req)
            return

        allow_empty = path in (
            "/v1/ops/backup", "/v1/ops/night",
            "/v1/memories/card", "/v1/shadow/approve",
        )
        req = self._read_json(allow_empty=allow_empty)
        if req is None:
            return

        try:
            if path == "/v1/memories":
                raw_text = str(req.get("text") or "").strip()
                clean_t = raw_text.rstrip("。，！")
                kind = str(req.get("kind") or "general")
                if kind not in ("hard", "general", "note", "temp"):
                    self._json(400, {"ok": False, "err": "invalid kind"})
                    return
                ok, reason, rep = mem.add(
                    raw_text,
                    kind=kind,
                    topic=(str(req.get("topic") or "").strip() or None),
                    source=str(req.get("source") or "api"),
                    quote=str(req.get("quote") or ""),
                    q=str(req.get("q") or ""),
                    force=bool(req.get("force", False)),
                    due=req.get("due"),
                    trust=req.get("trust"),
                )
                fid = ""
                if ok:
                    for f in reversed(mem.all_active()):
                        if f.get("text") == clean_t:
                            fid = f.get("fid") or ""
                            break
                self._json(201 if ok else 400, {
                    "ok": ok, "fid": fid, "reason": reason, "replaced": rep,
                })
            elif path == "/v1/memories/recall":
                word = str(req.get("query") or req.get("word") or "").strip()
                semantic = bool(req.get("semantic", True))
                items = mem.recall(word, semantic=semantic)
                self._json(200, {"ok": True, "count": len(items), "items": items})
            elif path == "/v1/memories/card":
                cue = str(req.get("cue") or "")
                budget = int(req.get("budget") or CARD_BUDGET)
                self._json(200, {"ok": True, "card": mem.card(budget=budget, cue=cue)})
            elif path == "/v1/memories/observe":
                q = str(req.get("q") or req.get("query") or "")
                ans = str(req.get("ans") or req.get("reply") or "")
                source = str(req.get("source") or "api")
                mood = req.get("mood")
                mem.observe_turn(q, ans, source=source, mood=mood)
                self._json(200, {"ok": True})
            elif path == "/v1/memories/forget":
                word = str(req.get("word") or "").strip()
                n = mem.forget(word)
                self._json(200, {"ok": True, "count": n})
            elif path == "/v1/memories/restore":
                word = str(req.get("word") or "").strip()
                n, texts = mem.restore(word)
                self._json(200, {"ok": True, "count": n, "restored": texts})
            elif path == "/v1/memories/forget-all":
                if req.get("confirm") is not True:
                    self._json(400, {
                        "ok": False,
                        "err": "forget-all requires {\"confirm\": true}",
                    })
                    return
                mem.forget_all()
                self._json(200, {"ok": True})
            elif path == "/v1/memories/calibrate":
                act = str(req.get("action") or "").strip().lower()
                if act == "praise":
                    scale = mem.praise()
                elif act == "complain":
                    scale = mem.complain()
                else:
                    self._json(400, {"ok": False, "err": "action must be praise or complain"})
                    return
                self._json(200, {"ok": True, "hl_scale": scale})
            elif path == "/v1/shadow/write":
                cands = req.get("items") or req.get("cands") or []
                if not isinstance(cands, list):
                    self._json(400, {"ok": False, "err": "items must be list"})
                    return
                acc, rej = mem.shadow_write(cands)
                self._json(200, {"ok": True, "accepted": acc, "rejected": rej})
            elif path == "/v1/shadow/adjudicate":
                cands = req.get("items") or req.get("cands") or []
                if not isinstance(cands, list):
                    self._json(400, {"ok": False, "err": "items must be list"})
                    return
                out = mem.adjudicate(cands, llm_fn=self.server.llm_fn)
                self._json(200, {"ok": True, "items": out})
            elif path == "/v1/shadow/approve":
                raw_ids = req.get("ids", "all")
                if raw_ids is None or raw_ids == "all":
                    ids = None
                elif isinstance(raw_ids, list):
                    ids = [int(x) for x in raw_ids]
                else:
                    raise ValueError("ids must be 'all' or list of integers")
                ok_n, skip_n = mem.approve_shadow(ids)
                self._json(200, {"ok": True, "approved": ok_n, "skipped": skip_n})
            elif path == "/v1/ops/backup":
                keep = int(req.get("keep") or 7)
                dst = mem.backup(keep=keep)
                self._json(200, {"ok": bool(dst), "path": dst})
            elif path == "/v1/ops/night":
                rep = mem.night_shift()
                self._json(200, {"ok": True, "report": rep})
        except (ValueError, TypeError) as e:
            self._json(400, {"ok": False, "err": str(e)})
        except Exception as e:
            self._json(500, {"ok": False, "err": "%s: %s" % (e.__class__.__name__, e)})

    # ---------- PATCH ----------

    def do_PATCH(self):
        path, qs = self._parsed()
        if not self._check_auth():
            return
        if not path.startswith("/v1/memories/"):
            self._json(404, {"ok": False, "err": "not found"})
            return
        fid = urllib.parse.unquote(path[len("/v1/memories/"):]).strip("/")
        if not fid or "/" in fid:
            self._json(404, {"ok": False, "err": "not found"})
            return
        mem = self._get_mem(qs)
        if mem is None:
            return
        req = self._read_json()
        if req is None:
            return
        try:
            changed = False
            if "text" in req:
                if not mem.edit_fid(fid, str(req.get("text") or "")):
                    self._json(400, {"ok": False, "err": "edit failed"})
                    return
                changed = True
            if "kind" in req:
                if not mem.set_tier(fid, str(req.get("kind") or "")):
                    self._json(400, {"ok": False, "err": "tier failed"})
                    return
                changed = True
            if "pinned" in req:
                if not mem.pin(fid, on=bool(req.get("pinned"))):
                    self._json(400, {"ok": False, "err": "pin failed"})
                    return
                changed = True
            if not changed:
                self._json(400, {"ok": False, "err": "no updatable field"})
                return
            self._json(200, {"ok": True, "fid": fid})
        except Exception as e:
            self._json(500, {"ok": False, "err": "%s: %s" % (e.__class__.__name__, e)})

    # ---------- DELETE ----------

    def do_DELETE(self):
        path, qs = self._parsed()
        if not self._check_auth():
            return
        if not path.startswith("/v1/memories/"):
            self._json(404, {"ok": False, "err": "not found"})
            return
        fid = urllib.parse.unquote(path[len("/v1/memories/"):]).strip("/")
        if not fid or "/" in fid:
            self._json(404, {"ok": False, "err": "not found"})
            return
        mem = self._get_mem(qs)
        if mem is None:
            return
        ok = mem.forget_by_fid(fid)
        self._json(200 if ok else 404, {
            "ok": ok, "fid": fid,
            "err": "" if ok else "fid 不存在或非活跃事实",
        })

    # ---------- 兼容 /api/edit 处理器 ----------

    def _handle_legacy_edit(self, mem, req):
        act = req.get("action")
        fid = str(req.get("fid") or "")
        resp = {"ok": False, "err": "unknown action"}
        try:
            if act == "tier" and fid:
                ok = mem.set_tier(fid, str(req.get("kind") or "general"))
                resp = {"ok": ok, "err": "" if ok else "tier 拒绝（kind 非法或 fid 不存在）"}
            elif act == "edit":
                ok = bool(fid) and mem.edit_fid(fid, str(req.get("text") or ""))
                resp = {"ok": ok, "err": "" if ok else "改字失败（内容过短或 fid 不存在）"}
            elif act == "invalidate" and fid:
                ok = mem.forget_by_fid(fid)
                resp = {"ok": ok, "err": "" if ok else "fid 不存在"}
            elif act == "restore" and fid:
                ok = mem.restore_fid(fid)
                resp = {"ok": ok, "err": "" if ok else "该条不是墓碑"}
            elif act in ("pin", "unpin") and fid:
                ok = mem.pin(fid, on=(act == "pin"))
                resp = {"ok": ok, "err": "" if ok else "fid 不存在或非活跃事实"}
            elif act == "add":
                raw_text = str(req.get("text") or "").strip()
                clean_t = raw_text.rstrip("。，！")
                kind = str(req.get("kind") or "general")
                topic = str(req.get("topic") or "").strip() or None
                if not clean_t:
                    resp = {"ok": False, "err": "empty", "fid": ""}
                elif kind not in ("hard", "general", "note", "temp"):
                    resp = {"ok": False, "err": "invalid kind", "fid": ""}
                else:
                    ok, reason, rep = mem.add(
                        raw_text, kind=kind, topic=topic,
                        source="console", force=True,
                    )
                    new_fid = ""
                    if ok:
                        for f in reversed(mem.all_active()):
                            if f.get("text") == clean_t:
                                new_fid = f.get("fid") or ""
                                break
                    resp = {
                        "ok": ok,
                        "err": "" if ok else reason,
                        "fid": new_fid if ok else rep,
                        "replaced": rep,
                    }
            elif act == "approve_shadow":
                idx = req.get("idx", "all")
                ids = (None if (idx is None or idx == "all" or idx == "")
                       else [int(idx)])
                ok_n, skip_n = mem.approve_shadow(ids)
                resp = {"ok": True, "err": "", "approved": ok_n, "skipped": skip_n}
        except Exception as e:
            resp = {"ok": False, "err": "%s: %s" % (e.__class__.__name__, e)}
        self._json(200, resp)

    def log_message(self, *_a):
        pass


def _probe(host, port):
    try:
        with _OPENER.open("http://%s:%d/" % (host, port), timeout=1) as r:
            return "识海 · 记忆星图" in r.read().decode("utf-8", "ignore")
    except Exception:
        return False


def _port_occupied(host, port):
    if not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _open_browser(url):
    if sys.platform == "win32":
        try:
            os.startfile(url)
        except OSError:
            pass
    else:
        t = threading.Timer(0.5, lambda: webbrowser.open(url))
        t.daemon = True
        t.start()


def create_server(hub_or_mem, host=DEFAULT_HOST, port=DEFAULT_PORT,
                  api_key="", cors_origin="", llm_fn=None):
    """创建 ShihaiHTTPServer 实例（不阻塞，方便嵌入或测试）。"""
    if isinstance(hub_or_mem, ShihaiMemory):
        hub = ShihaiHub(hub_or_mem.data_dir, flat_default=True)
        hub._instances[hub.default_namespace] = hub_or_mem
    elif isinstance(hub_or_mem, ShihaiHub):
        hub = hub_or_mem
    else:
        hub = ShihaiHub(str(hub_or_mem), flat_default=True)
    return ShihaiHTTPServer(
        (host, int(port)), ShihaiHandler, hub=hub,
        api_key=api_key, cors_origin=cors_origin, llm_fn=llm_fn,
    )


def start(hub_or_mem, host=DEFAULT_HOST, port=DEFAULT_PORT, api_key="",
          cors_origin="", open_browser=False, logger=None):
    """后台线程启动 HTTP 服务，返回 (server, url)。"""
    srv = create_server(
        hub_or_mem, host=host, port=port,
        api_key=api_key, cors_origin=cors_origin,
    )
    actual_port = srv.server_port
    url = "http://%s:%d" % (host, actual_port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if logger:
        logger("识海服务已启动：%s" % url)
    if open_browser:
        _open_browser(url)
    return srv, url
