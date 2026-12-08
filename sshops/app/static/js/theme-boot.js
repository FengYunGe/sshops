// 主题引导脚本（classic script，必须同步加载）。
// 用途：在首次绘制前把 data-theme 写到 <html>，避免“深色默认 → 浅色偏好”的闪白。
// 约束：只读取非敏感的主题偏好；localStorage 不可用（隐私模式/禁用）时回退系统偏好。
(function () {
  "use strict";
  var KEY = "sshops_theme";
  var root = document.documentElement;

  function stored() {
    try {
      var value = window.localStorage.getItem(KEY);
      return value === "light" || value === "dark" ? value : null;
    } catch (err) {
      return null;
    }
  }

  function fromCookie() {
    try {
      var parts = document.cookie.split(";");
      for (var i = 0; i < parts.length; i++) {
        var item = parts[i].trim();
        if (item.indexOf(KEY + "=") !== 0) continue;
        var value = item.slice(KEY.length + 1);
        return value === "light" || value === "dark" ? value : null;
      }
    } catch (err) {
      // Cookie 被禁用时忽略，继续走本地/系统偏好
    }
    return null;
  }

  function system() {
    try {
      if (!window.matchMedia) return "dark";
      return window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
    } catch (err) {
      return "dark";
    }
  }

  var cookieTheme = fromCookie();
  var localTheme = stored();
  // 旧版本只写了 localStorage：首次加载时补写 Cookie，使服务端下次能直接渲染正确主题
  if (!cookieTheme && localTheme) {
    try {
      var secure = window.location.protocol === "https:" ? "; Secure" : "";
      document.cookie = KEY + "=" + localTheme + "; Max-Age=31536000; Path=/; SameSite=Lax" + secure;
    } catch (err) {
      // 写 Cookie 失败不影响本次主题应用
    }
  }
  var theme = cookieTheme || localTheme || system();
  root.setAttribute("data-theme", theme);
  try {
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "light" ? "#f3f6fa" : "#0b0f16");
  } catch (err) {
    // meta 缺失不影响主题本体的应用
  }

  // 供 ES Module 复用同一个存储键，避免两处常量漂移
  window.SSHopsTheme = { KEY: KEY, current: theme };
})();
