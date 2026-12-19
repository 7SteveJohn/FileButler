"""FileButler v2.0.0 双模桥接与 Tauri 路由契约测试：
1. 静态 + Node.js 运行时验证 frontend/src/lib/bridge.js 同时支持 Tauri 与 pywebview 双模；
2. 验证 src-tauri/app/src/router.rs 编译期嵌入 contracts/rpc-protocol-v2.json 且覆盖全部 4 类路由归属；
3. 验证 Phase 2 Lane C 全部桌面壳模块落位，且严守安全隔离边界（不硬编码生产路径、不碰真实自启键）。
"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BRIDGE_JS = ROOT / "frontend" / "src" / "lib" / "bridge.js"
RPC_CONTRACT = ROOT / "contracts" / "rpc-protocol-v2.json"
APP_SRC = ROOT / "src-tauri" / "app" / "src"

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


def run_node_bridge_tests():
    """在 Node.js 中真实加载 frontend/src/lib/bridge.js 并验证 Tauri 与 pywebview 双模行为。"""
    bridge_url = BRIDGE_JS.resolve().as_uri()
    script = f"""
import assert from 'node:assert/strict';

const bridgeUrl = {json.dumps(bridge_url)};

async function testTauriInternalsMode() {{
  const calls = [];
  let listenCount = 0;
  let fbEventHandler = null;
  let unlistenCalled = 0;

  globalThis.window = {{
    __TAURI_INTERNALS__: {{
      invoke: async (cmd, payload) => {{
        calls.push({{ cmd, payload }});
        if (payload.method === 'boom') throw new Error('simulated rpc error');
        return {{ ok: true, echoed: payload.method, args: payload.args }};
      }},
    }},
    __TAURI__: {{
      event: {{
        listen: async (evtName, cb) => {{
          listenCount += 1;
          assert.equal(evtName, 'fb-event');
          fbEventHandler = cb;
          return () => {{ unlistenCalled += 1; }};
        }},
      }},
    }},
  }};

  const mod = await import(bridgeUrl + '?case=tauri_internals');
  assert.equal(typeof mod.on, 'function');
  assert.equal(typeof mod.api, 'function');
  assert.equal(typeof mod.bridgeStatus, 'function');
  assert.equal(typeof mod.resetBridge, 'function');
  assert.equal(typeof mod.isTauri, 'function');
  assert.equal(mod.isTauri(), true);

  const r1 = await mod.api('win_state');
  assert.deepEqual(r1, {{ ok: true, echoed: 'win_state', args: [] }});
  const r2 = await mod.api('set_titlebar_theme', true, '#0b0e13', '#ffffff');
  assert.deepEqual(r2.args, [true, '#0b0e13', '#ffffff']);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].cmd, 'dispatch');
  assert.deepEqual(calls[0].payload, {{ method: 'win_state', args: [] }});
  assert.equal(mod.bridgeStatus().ready, true);
  assert.equal(mod.bridgeStatus().lastError, null);

  // 事件订阅：懒绑定 Tauri fb-event（多次 on 仅绑定一次）并兼容 window.__fbEvent
  const received = [];
  const off1 = mod.on('lib_scan_done', (p) => received.push(['a', p]));
  const off2 = mod.on('lib_scan_progress', (p) => received.push(['b', p]));
  await Promise.resolve();
  assert.equal(listenCount, 1);
  assert.ok(typeof fbEventHandler === 'function');

  fbEventHandler({{ payload: {{ name: 'lib_scan_done', payload: {{ total: 42 }} }} }});
  globalThis.window.__fbEvent({{ name: 'lib_scan_progress', payload: {{ i: 3 }} }});
  assert.deepEqual(received, [['a', {{ total: 42 }}], ['b', {{ i: 3 }}]]);

  // 退订生效
  off1();
  fbEventHandler({{ payload: {{ name: 'lib_scan_done', payload: {{ total: 99 }} }} }});
  assert.equal(received.length, 2);
  off2();

  // 错误记录与 resetBridge 释放监听
  await assert.rejects(() => mod.api('boom'), /simulated rpc error/);
  assert.ok(mod.bridgeStatus().lastError instanceof Error);
  mod.resetBridge();
  assert.equal(mod.bridgeStatus().ready, false);
  assert.equal(mod.bridgeStatus().lastError, null);
  assert.equal(unlistenCalled, 1);
}}

async function testTauriGlobalCoreFallback() {{
  const calls = [];
  globalThis.window = {{
    __TAURI__: {{
      core: {{
        invoke: async (cmd, payload) => {{
          calls.push({{ cmd, payload }});
          return {{ version: '2.0.0' }};
        }},
      }},
    }},
  }};

  const mod = await import(bridgeUrl + '?case=tauri_core_fallback');
  assert.equal(mod.isTauri(), true);
  const res = await mod.api('app_version');
  assert.deepEqual(res, {{ version: '2.0.0' }});
  assert.equal(calls.length, 1);
  assert.equal(calls[0].cmd, 'dispatch');
  assert.deepEqual(calls[0].payload, {{ method: 'app_version', args: [] }});
}}

async function testPywebviewLegacyMode() {{
  let failOnce = true;
  globalThis.window = {{
    pywebview: {{
      api: {{
        app_version: async () => ({{ name: 'FileButler', version: '1.6.1' }}),
        set_ui_state: async (k, v) => {{
          if (failOnce) {{
            failOnce = false;
            throw new Error('temporary busy');
          }}
          return {{ ok: true, k, v }};
        }},
      }},
    }},
  }};

  const mod = await import(bridgeUrl + '?case=pywebview_legacy');
  assert.equal(mod.isTauri(), false);

  const ver = await mod.api('app_version');
  assert.equal(ver.version, '1.6.1');
  assert.equal(mod.bridgeStatus().ready, true);

  // window.__fbEvent 正常派发
  const evts = [];
  const off = mod.on('lib_resync', (p) => evts.push(p));
  globalThis.window.__fbEvent({{ name: 'lib_resync', payload: {{ ok: true }} }});
  assert.deepEqual(evts, [{{ ok: true }}]);
  off();

  // 单次调用失败后自动清理并允许重连成功
  await assert.rejects(() => mod.api('set_ui_state', 'theme', 'cyber'), /temporary busy/);
  const recovered = await mod.api('set_ui_state', 'theme', 'cyber');
  assert.deepEqual(recovered, {{ ok: true, k: 'theme', v: 'cyber' }});

  mod.resetBridge();
  assert.equal(mod.bridgeStatus().ready, false);
}}

await testTauriInternalsMode();
await testTauriGlobalCoreFallback();
await testPywebviewLegacyMode();
console.log('NODE_BRIDGE_TESTS_OK');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    ok = proc.returncode == 0 and "NODE_BRIDGE_TESTS_OK" in proc.stdout
    detail = f"rc={proc.returncode} stdout={proc.stdout.strip()} stderr={proc.stderr.strip()}"
    check("Node.js 运行时验证 bridge.js 双模（Tauri / __TAURI__.core / pywebview）", ok, detail)


def main():
    # 1. bridge.js 静态导出与双模特征校验
    check("frontend/src/lib/bridge.js 存在", BRIDGE_JS.is_file())
    bridge_src = BRIDGE_JS.read_text(encoding="utf-8")

    for sym in ("on", "api", "bridgeStatus", "resetBridge", "isTauri"):
        check(
            f"bridge.js 导出 {sym}",
            bool(re.search(rf"export\s+function\s+{sym}\b", bridge_src)),
        )
    check("bridge.js 检测 window.__TAURI_INTERNALS__", "__TAURI_INTERNALS__" in bridge_src)
    check("bridge.js 兼容 window.__TAURI__.core.invoke", "__TAURI__.core" in bridge_src)
    check("bridge.js 懒绑定 Tauri fb-event 事件", "fb-event" in bridge_src and "event.listen" in bridge_src)
    check("bridge.js 保留 pywebview 降级与 __fbEvent 兼容",
          "window.pywebview" in bridge_src and "window.__fbEvent" in bridge_src)

    # 2. Node.js 真实执行双模测试
    run_node_bridge_tests()

    # 3. Rust 桌面壳模块文件落位检查
    expected_rs = [
        "dwm.rs",
        "tray.rs",
        "single_instance.rs",
        "ocr.rs",
        "thumb.rs",
        "window.rs",
        "router.rs",
        "main.rs",
    ]
    for fname in expected_rs:
        check(f"src-tauri/app/src/{fname} 存在", (APP_SRC / fname).is_file())

    # 4. router.rs 与 contracts/rpc-protocol-v2.json 契约对齐检查
    rpc = json.loads(RPC_CONTRACT.read_text(encoding="utf-8"))
    methods = rpc.get("methods", {})
    summary = rpc.get("summary", {})
    check("rpc-protocol-v2.json 共 230 个方法", len(methods) == 230, f"got={len(methods)}")

    owner_counts = {}
    for spec in methods.values():
        owner = spec["owner"]
        owner_counts[owner] = owner_counts.get(owner, 0) + 1
    check(
        "rpc-protocol-v2.json 四类归属与 summary 一致",
        owner_counts == summary,
        f"counts={owner_counts} summary={summary}",
    )

    router_src = (APP_SRC / "router.rs").read_text(encoding="utf-8")
    check(
        "router.rs 编译期嵌入 contracts/rpc-protocol-v2.json",
        'include_str!("../../../contracts/rpc-protocol-v2.json")' in router_src,
    )
    for variant in ("HostInternal", "Rust", "Hybrid", "Sidecar"):
        check(f"router.rs 覆盖 MethodOwner::{variant}", variant in router_src)
    check("router.rs 定义 BackendDelegate 异步转发 trait", "pub trait BackendDelegate" in router_src)

    # 核对 router.rs 中声明的本地托管壳层方法全部落在契约 methods 中且归属 rust
    m_local = re.search(r"LOCAL_SHELL_METHODS\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];", router_src, re.S)
    local_methods = re.findall(r'"([a-z0-9_]+)"', m_local.group(1)) if m_local else []
    required_local = {
        "app_version",
        "win_minimize",
        "win_toggle_maximize",
        "win_state",
        "win_close",
        "set_titlebar_theme",
        "pick_folder",
        "open_path",
        "open_location",
        "open_url",
        "autostart_status",
        "set_autostart",
        "hotkey_status",
        "set_hotkey",
        "ocr_status",
        "ocr_extract",
        "thumb_base",
        "get_thumb_cache_settings",
        "set_thumb_cache_settings",
        "clear_thumb_cache",
    }
    check(
        "router.rs 本地托管覆盖全部 20 个壳层/OCR/缩略图/系统方法",
        required_local.issubset(set(local_methods)),
        f"missing={sorted(required_local - set(local_methods))}",
    )
    bad_owner = [m for m in local_methods if m not in methods or methods[m]["owner"] != "rust"]
    check("router.rs 本地托管方法全部位于契约表且归属 rust", not bad_owner, str(bad_owner))

    # 5. 安全边界与 Tauri Builder 接线检查
    main_src = (APP_SRC / "main.rs").read_text(encoding="utf-8")
    check("main.rs 注册 fbthumb 自定义协议", 'register_uri_scheme_protocol("fbthumb"' in main_src)
    check("main.rs 集成单实例检查", "SingleInstanceGuard::try_acquire_default" in main_src)
    check("main.rs 集成托盘与关闭拦截",
          "setup_tray" in main_src and "handle_window_close_requested" in main_src)
    check("main.rs 集成全局热键插件", "build_global_shortcut_plugin" in main_src)

    # 安全红线：严禁出现对用户生产目录 F:\filebutler 的硬编码读写
    leaked_prod = []
    for p in APP_SRC.glob("*.rs"):
        txt = p.read_text(encoding="utf-8")
        if re.search(r"f:[\\/]+filebutler", txt, re.I):
            leaked_prod.append(p.name)
    check("src-tauri/app/src 零硬编码生产数据路径", not leaked_prod, str(leaked_prod))

    print(f"\ntest_v200_bridge_contract: {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
