"""前端静态安全不变量测试（无浏览器依赖）。

这些断言用于防止后续改动重新引入已修复的高风险模式：
- 浏览器令牌不得回到 localStorage/sessionStorage；
- 不得出现 eval/new Function/document.write；
- 终端必须通过 Cookie 子协议鉴权；
- 模态框必须支持 onClose，路由必须统一关闭模态框；
- 页面不得引用外部脚本/样式（禁止 CDN）。
"""

from __future__ import annotations

from pathlib import Path

STATIC = Path(__file__).resolve().parents[2] / "app" / "static"
JS = STATIC / "js"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_no_token_storage_in_browser_js() -> None:
    api = _read(JS / "api.js")
    assert "localStorage.setItem(KEY" not in api
    assert "sessionStorage.setItem" not in api
    # 令牌只能由服务端写入 HttpOnly Cookie
    assert "Bearer ${" not in api
    assert "X-Auth-Mode" in api and "X-CSRF-Token" in api


def test_no_dangerous_dynamic_execution() -> None:
    for path in [JS / "app.js", JS / "api.js", JS / "ui.js", *sorted((JS / "pages").glob("*.js"))]:
        code = _read(path)
        assert "eval(" not in code, f"{path.name} 不得使用 eval"
        assert "new Function" not in code, f"{path.name} 不得使用 new Function"
        assert "document.write" not in code, f"{path.name} 不得使用 document.write"


def test_terminal_uses_cookie_subprotocol() -> None:
    terminal = _read(JS / "pages" / "terminal.js")
    assert 'new WebSocket(url, ["cookie"])' in terminal
    assert "session.access" not in terminal


def test_modal_lifecycle_and_route_cleanup() -> None:
    ui = _read(JS / "ui.js")
    app = _read(JS / "app.js")
    assert "onClose" in ui and "closeAllModals" in ui
    assert "closeAllModals()" in app
    # 旧实现依赖不存在的 remove 事件
    assert 'addEventListener("remove"' not in _read(JS / "pages" / "bulk.js")


def test_no_external_cdn_references() -> None:
    for path in [STATIC / "index.html", *sorted(JS.glob("*.js")), *sorted((JS / "pages").glob("*.js"))]:
        code = _read(path)
        assert 'src="http' not in code
        assert 'href="http' not in code


def test_theme_boot_is_external_and_runs_before_app() -> None:
    html = _read(STATIC / "index.html")
    assert '<script src="/static/js/theme-boot.js"></script>' in html
    assert html.index("theme-boot.js") < html.index("js/app.js")
    # CSP script-src 'self'：主题引导必须是同源外部脚本，不能改成内联脚本
    assert "<script>" not in html


def test_theme_preference_never_touches_session_storage() -> None:
    boot = _read(JS / "theme-boot.js")
    theme = _read(JS / "theme.js")
    assert "sshops_theme" in boot and "SSHopsTheme" in theme
    for code in (boot, theme):
        assert '"light"' in code and '"dark"' in code
        # localStorage 可能被隐私模式禁用，读写必须有兜底
        assert "try" in code and "catch" in code
    for forbidden in ("sshops.access", "sshops.refresh", "sshops.user", "Bearer", "csrf"):
        assert forbidden not in theme, f"主题模块不得触碰 {forbidden}"


def test_terminal_theme_follows_app_theme() -> None:
    terminal = _read(JS / "pages" / "terminal.js")
    assert 'from "../theme.js"' in terminal
    assert "currentTheme" in terminal
    assert "THEMES" in terminal and "light" in terminal and "dark" in terminal
    # 切换主题后必须更新已打开终端，并在页面卸载时取消订阅
    assert "options.theme" in terminal
    assert "offTheme" in terminal


def test_theme_toggle_is_accessible_and_light_tokens_exist() -> None:
    app = _read(JS / "app.js")
    assert "data-theme-toggle" in app
    assert "aria-pressed" in app
    css = _read(STATIC / "css" / "app.css")
    assert ':root[data-theme="light"]' in css
    for token in ("--bg:", "--panel:", "--text:", "--border:", "--accent:", "--term-bg:"):
        assert token in css
