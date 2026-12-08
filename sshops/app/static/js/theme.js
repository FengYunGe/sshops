// 主题偏好：深色 / 浅色，未选择时跟随系统。
// 安全边界：localStorage 只存 "light" | "dark"，绝不写入用户信息、令牌或 CSRF。
const root = document.documentElement;
const KEY = (window.SSHopsTheme && window.SSHopsTheme.KEY) || "sshops_theme";
const lightQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: light)") : null;
const THEME_COLOR = { dark: "#0b0f16", light: "#f3f6fa" };

export function currentTheme() {
  return root.dataset.theme === "light" ? "light" : "dark";
}

function cookieTheme() {
  try {
    for (const part of document.cookie.split(";")) {
      const item = part.trim();
      if (!item.startsWith(`${KEY}=`)) continue;
      const value = item.slice(KEY.length + 1);
      return value === "light" || value === "dark" ? value : null;
    }
  } catch {
    // Cookie 被禁用时忽略，继续走本地偏好
  }
  return null;
}

function localTheme() {
  try {
    const value = localStorage.getItem(KEY);
    return value === "light" || value === "dark" ? value : null;
  } catch {
    return null;
  }
}

/** 用户显式选择过的主题；Cookie 优先（服务端也读它），未选择时返回 null。 */
export function storedTheme() {
  return cookieTheme() || localTheme();
}

function writeCookie(theme) {
  try {
    const secure = location.protocol === "https:" ? "; Secure" : "";
    document.cookie = `${KEY}=${theme}; Max-Age=31536000; Path=/; SameSite=Lax${secure}`;
  } catch {
    // Cookie 写入失败时仍由 localStorage 兜底
  }
}

function apply(theme) {
  const next = theme === "light" ? "light" : "dark";
  root.dataset.theme = next;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", THEME_COLOR[next]);
  window.dispatchEvent(new CustomEvent("sshops:theme", { detail: { theme: next } }));
}

export function setTheme(theme) {
  const next = theme === "light" ? "light" : "dark";
  apply(next);
  // Cookie 供服务端首屏渲染（无闪烁、无 JS 也能正确）；localStorage 供跨标签页同步
  writeCookie(next);
  try {
    localStorage.setItem(KEY, next);
  } catch {
    // 隐私模式或存储配额异常：本次切换仍然生效，只是无法跨标签页同步
  }
}

export function toggleTheme() {
  setTheme(currentTheme() === "light" ? "dark" : "light");
}

/** 订阅主题变化，返回取消订阅函数（页面卸载时调用，避免监听器泄漏）。 */
export function onThemeChange(handler) {
  const listener = (event) => handler(event.detail?.theme || currentTheme());
  window.addEventListener("sshops:theme", listener);
  return () => window.removeEventListener("sshops:theme", listener);
}

// 用户未显式选择时跟随系统主题变化；已选择则尊重用户意愿，不被系统覆盖
lightQuery?.addEventListener?.("change", (event) => {
  if (!storedTheme()) apply(event.matches ? "light" : "dark");
});

// 跨标签页同步主题；只响应主题键，不触碰任何会话存储
window.addEventListener("storage", (event) => {
  if (event.key !== KEY) return;
  apply(storedTheme() || (lightQuery?.matches ? "light" : "dark"));
});

// 兜底校正：若引导脚本因缓存、策略或加载顺序未生效，模块加载时再应用一次。
// 有显式偏好用偏好，否则跟随系统；重复应用是幂等的。
apply(storedTheme() || (lightQuery?.matches ? "light" : "dark"));
