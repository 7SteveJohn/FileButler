"""前端绑定守卫：模板里的事件处理函数 / ref / v-model 变量必须在 <script> 里定义。

设置页「配置导出 / 导入」两个按钮曾经只有模板、没有函数（点了毫无反应），
后端方法因此长期无人调用。这类断线让 CI 拦住，不靠人点。

只查三类真会断线的绑定：
- @事件="fn"          → fn 要有定义（内联箭头函数/表达式跳过）
- v-model="x"         → x 要有定义
- ref="x"             → x 要有定义（本项目约定 ref 名与变量名一致）
:prop="x" 不查：模板里大量 v-for 局部变量与作用域变量，误报率高、收益低。
"""
import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, "frontend", "src")

# 模板里合法但不来自 script 的标识符
_BUILTIN = {"$event", "$refs", "$props", "$emit", "$slots", "$attrs",
            "true", "false", "null", "undefined"}

_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_SCRIPT = re.compile(r"<script[^>]*>(.*?)</script>", re.S)
_TPL = re.compile(r"<template[^>]*>([\s\S]*)</template>")
_EVENT = re.compile(r'@[\w:.-]+="([^"]*)"')
_VMODEL = re.compile(r'v-model(?::[\w-]+)?="([^"]*)"')
_REF = re.compile(r'\bref="([^"]*)"')
_VFOR = re.compile(r'v-for="([^"]*)"')
_API_CALL = re.compile(r"""\bapi\s*\(\s*['"]([a-zA-Z0-9_]+)['"]""")
_NTAG = re.compile(r"<n-([a-z0-9-]+)")
_NAIVE_IMP = re.compile(r"""import\s*\{([^}]*)\}\s*from\s*['"]naive-ui['"]""")

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


def _script_locals(tpl):
    """v-for 引入的局部变量（item / (v, k) / {a, b}）。"""
    names = set()
    for expr in _VFOR.findall(tpl):
        head = re.split(r"\s+(?:in|of)\s+", expr, maxsplit=1)[0]
        names |= set(_IDENT.findall(head))
    return names


def _bound_names(tpl):
    """模板里要求 script 提供定义的标识符。"""
    names = set()
    for expr in _EVENT.findall(tpl):
        e = expr.strip()
        # 内联语句（x = 1）、箭头函数、立即调用一律跳过：它们不依赖顶层同名定义
        if not e or e.startswith("(") or "=>" in e or "=" in e.split("(")[0]:
            continue
        m = _IDENT.match(e)
        if m:
            names.add(m.group(0))
    for expr in _VMODEL.findall(tpl):
        m = _IDENT.match(expr.strip())
        if m:
            names.add(m.group(0))
    for expr in _REF.findall(tpl):
        if expr.strip():
            names.add(expr.strip())
    return names


def check_file(path):
    text = open(path, encoding="utf-8").read()
    m = _SCRIPT.search(text)
    script = m.group(1) if m else ""
    tpl = text[m.end():] if m else text
    defined = set(_IDENT.findall(script))
    missing = sorted(n for n in _bound_names(tpl)
                     if n not in _BUILTIN and n not in defined
                     and n not in _script_locals(tpl))
    try:
        rel = os.path.relpath(path, _ROOT)
    except ValueError:      # 传入仓库外/另一盘符的文件（自检用），保留原路径
        rel = path
    check(f"{rel} 绑定均有定义", not missing, f"未定义: {missing}")
    return missing


def main():
    files = []
    for root, dirs, names in os.walk(_SRC):
        dirs[:] = [d for d in dirs if d not in ("node_modules", "dist")]
        files += [os.path.join(root, n) for n in names if n.endswith(".vue")]
    files.sort()
    check("扫描到 vue 组件", len(files) > 0, f"{len(files)} 个")

    missing_all = []
    for p in files:
        missing_all += check_file(p)

    # 反向自检：注入一段已知会断线的模板，确认检查器真能抓到
    probe = '<template><n-button @click="fbGhostHandler">x</n-button></template>'
    tpl = probe
    check("检查器能抓到断线按钮",
          "fbGhostHandler" in _bound_names(tpl), str(_bound_names(tpl)))

    # UI 稳定性守卫：禁止在 App.vue 中用 <transition mode="out-in"> 包裹 <KeepAlive>
    # （隐藏/遮挡 WebView2 不推进 rAF/transitionend，会导致切页永久卡死）
    app_vue = open(os.path.join(_SRC, "App.vue"), encoding="utf-8").read()
    check("App.vue 未使用易卡死的 out-in transition 包裹 KeepAlive",
          not re.search(r'<transition[^>]*mode="out-in"[^>]*>\s*<KeepAlive', app_vue))

    # 样式完整性守卫：所有 fb-* 自定义类名（除纯语义根包装 fb-dash-root）必须在 CSS 中有定义
    css_all = open(os.path.join(_SRC, "style.css"), encoding="utf-8").read()
    for p in files:
        t_src = open(p, encoding="utf-8").read()
        for blk in re.findall(r"<style[^>]*>(.*?)</style>", t_src, re.S):
            css_all += "\n" + blk
    defined_cls = set(re.findall(r"\.([a-zA-Z0-9_-]+)", css_all))
    used_fb = set()
    for p in files:
        t_src = open(p, encoding="utf-8").read()
        for m in re.findall(r"class\s*[:=]\s*['\"]([^'\"]+)['\"]", t_src):
            for c in m.split():
                if c.startswith("fb-") and c != "fb-dash-root":
                    used_fb.add(c)
    unstyled = sorted(used_fb - defined_cls)
    check("全部 fb-* 自定义样式类均在 CSS 中有定义", not unstyled, f"未定义样式: {unstyled}")

    # API 契约守卫：前端所有静态 api('xxx'...) 必须在 backend.api.Api 类上存在对应方法
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    from backend.api import Api

    src_code_files = []
    for root, dirs, names in os.walk(_SRC):
        dirs[:] = [d for d in dirs if d not in ("node_modules", "dist")]
        for n in names:
            if n.endswith((".vue", ".js")):
                src_code_files.append(os.path.join(root, n))
    api_calls = set()
    for p in src_code_files:
        api_calls |= set(_API_CALL.findall(open(p, encoding="utf-8").read()))
    missing_apis = sorted(name for name in api_calls if not hasattr(Api, name))
    check(f"前端 {len(api_calls)} 个 api('...') 调用均在 backend.api.Api 中存在",
          not missing_apis, f"缺失方法: {missing_apis}")

    # Naive UI 按需打包守卫：移除 app.use(naive) 后每个 .vue 模板里的 <n-*> 必须显式导入
    missing_naive = []
    for p in files:
        t_src = open(p, encoding="utf-8").read()
        tm = _TPL.search(t_src)
        tpl = tm.group(1) if tm else ""
        tags = sorted(set(_NTAG.findall(tpl)))
        pascal = ["N" + "".join(seg.capitalize() for seg in tag.split("-")) for tag in tags]
        im = _NAIVE_IMP.search(t_src)
        imps = set(re.findall(r"\b(N[A-Za-z0-9]+)\b", im.group(1))) if im else set()
        miss = [c for c in pascal if c not in imps]
        if miss:
            missing_naive.append(f"{os.path.relpath(p, _ROOT)}: {miss}")
    check("全部 .vue 模板 <n-*> 组件均有显式 naive-ui 导入",
          not missing_naive, "; ".join(missing_naive))

    print(f"\n{'ALL PASS' if FAIL == 0 else 'FAILURES: ' + str(FAIL)} ({PASS} passed, {FAIL} failed)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
