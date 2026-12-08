// SSHops 前端入口：会话、Shell 布局、Hash 路由、权限控制
import { api, ApiError, session } from "./api.js";
import { closeAllModals, esc, toast } from "./ui.js";
import { currentTheme, onThemeChange, toggleTheme } from "./theme.js";

const ICON_SUN = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
  stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4.2"/>
  <path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.2 5.2l1.6 1.6M17.2 17.2l1.6 1.6
  M18.8 5.2l-1.6 1.6M6.8 17.2l-1.6 1.6"/></svg>`;
const ICON_MOON = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
  stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <path d="M20.5 14.2A8.5 8.5 0 0 1 9.8 3.5a8.5 8.5 0 1 0 10.7 10.7Z"/></svg>`;

/** 主题切换按钮：图标表示“切换后”的模式，aria 状态与当前主题保持一致。 */
function themeButton(extraClass = "") {
  const light = currentTheme() === "light";
  const label = light ? "切换到深色模式" : "切换到浅色模式";
  return `<button type="button" class="btn btn-ghost btn-sm theme-toggle ${extraClass}"
    data-theme-toggle aria-label="${label}" title="${label}" aria-pressed="${light}">
    ${light ? ICON_MOON : ICON_SUN}</button>`;
}

function syncThemeButtons() {
  const light = currentTheme() === "light";
  const label = light ? "切换到深色模式" : "切换到浅色模式";
  document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
    btn.innerHTML = light ? ICON_MOON : ICON_SUN;
    btn.setAttribute("aria-label", label);
    btn.setAttribute("title", label);
    btn.setAttribute("aria-pressed", String(light));
  });
}

// 事件委托：登录页与主框架重渲染后无需重复绑定，也不会累积监听器
document.addEventListener("click", (e) => {
  if (e.target instanceof Element && e.target.closest("[data-theme-toggle]")) toggleTheme();
});
onThemeChange(syncThemeButtons);

const PAGES = {
  assets: () => import("./pages/assets.js"),
  credentials: () => import("./pages/credentials.js"),
  terminal: () => import("./pages/terminal.js"),
  sftp: () => import("./pages/sftp.js"),
  rules: () => import("./pages/rules.js"),
  bulk: () => import("./pages/bulk.js"),
  scripts: () => import("./pages/scripts.js"),
  scheduled: () => import("./pages/scheduled.js"),
  executions: () => import("./pages/executions.js"),
  audit: () => import("./pages/audit.js"),
  users: () => import("./pages/users.js")
};

const NAV = [
  {
    group: "运维工作台",
    items: [
      { id: "terminal", label: "远程终端", icon: "▣", perm: "terminal" },
      { id: "sftp", label: "文件管理", icon: "▤", perm: "terminal" },
      { id: "bulk", label: "批量作业", icon: "⚙", perm: "bulk_command" },
      { id: "scripts", label: "脚本库", icon: "❐", perm: "script_view" },
      { id: "scheduled", label: "定时任务", icon: "◷", perm: "schedule_manage" }
    ]
  },
  {
    group: "资源与安全",
    items: [
      { id: "assets", label: "资产管理", icon: "▦", perm: "asset_view" },
      { id: "credentials", label: "凭证管理", icon: "⚿", perm: "credential_manage" },
      { id: "rules", label: "命令规则", icon: "⛔", perm: "config_change" }
    ]
  },
  {
    group: "审计与系统",
    items: [
      { id: "executions", label: "执行历史", icon: "≡", perm: "audit_view" },
      { id: "audit", label: "审计日志", icon: "◎", perm: "audit_view" },
      { id: "users", label: "用户与角色", icon: "◉", perm: "user_manage" }
    ]
  }
];

const TITLES = {
  terminal: ["远程终端", "SSH / Telnet 交互式会话（Telnet 为明文传输）"],
  sftp: ["文件管理", "基于 SFTP 的远程文件浏览、上传与下载"],
  bulk: ["批量作业", "对多个资产并发执行命令，逐目标回传结果"],
  scripts: ["脚本库", "版本化脚本管理与批量下发"],
  scheduled: ["定时任务", "Cron 调度、重叠策略与失败告警"],
  assets: ["资产管理", "CMDB 资产、资产组与变更历史"],
  credentials: ["凭证管理", "AES-256-GCM 加密存储，永不回显明文"],
  rules: ["命令规则", "block / confirm / warn 三级命令处置策略"],
  executions: ["执行历史", "批量与定时作业的执行记录"],
  audit: ["审计日志", "只读、append-only 的操作审计"],
  users: ["用户与角色", "账号、角色与 RBAC 权限分配"]
};

const state = { user: null, perms: { roles: [], operations: [] }, path: "" };

function can(perm) {
  if (!perm) return true;
  const ops = state.perms.operations || [];
  return ops.includes(perm) || (state.perms.roles || []).includes("super_admin");
}

/** 窄屏导航抽屉：打开时锁背景滚动，并同步 aria-expanded。 */
function setMobileNav(open) {
  const app = document.querySelector(".app");
  if (!app) return;
  app.classList.toggle("nav-open", open);
  document.body.classList.toggle("nav-open", open && window.matchMedia("(max-width: 860px)").matches);
  app.querySelector("#nav-toggle")?.setAttribute("aria-expanded", String(open));
  const backdrop = app.querySelector(".nav-backdrop");
  if (backdrop) backdrop.hidden = !open;
}

window.addEventListener("resize", () => {
  if (window.innerWidth > 860) setMobileNav(false);
});

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, "") || "terminal";
  const [pathPart, queryPart] = raw.split("?");
  const params = new URLSearchParams(queryPart || "");
  return { page: pathPart || "terminal", params };
}

function loginView() {
  const app = document.getElementById("app");
  app.className = "";
  app.innerHTML = `
    <div class="login">
      ${themeButton("login-theme")}
      <form class="login-card" id="login-form" autocomplete="on">
        <div class="logo-mark">S</div>
        <h1>SSHops</h1>
        <p class="sub">商业级 Web 远程运维平台 · SSH / Telnet</p>
        <div class="field">
          <label for="u">用户名</label>
          <input class="input" id="u" name="username" autocomplete="username" required />
        </div>
        <div class="field">
          <label for="p">密码</label>
          <input class="input" id="p" name="password" type="password" autocomplete="current-password" required />
          <span class="hint" id="caps-hint" hidden>大写锁定已开启</span>
        </div>
        <button class="btn btn-primary" style="width:100%" type="submit" id="login-btn">登录</button>
        <p class="login-foot">凭据仅通过 HTTPS 传输 · 登录受 IP 级限速保护</p>
      </form>
    </div>`;

  syncThemeButtons();
  const form = app.querySelector("#login-form");
  const btn = app.querySelector("#login-btn");
  const inputs = [...form.querySelectorAll("input")];
  const password = form.querySelector("#p");
  const capsHint = form.querySelector("#caps-hint");
  const syncCapsLock = (event) => {
    capsHint.hidden = !(event.getModifierState && event.getModifierState("CapsLock"));
  };
  password.addEventListener("keydown", syncCapsLock);
  password.addEventListener("keyup", syncCapsLock);
  password.addEventListener("blur", () => { capsHint.hidden = true; });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    // 提交期间禁用全部输入，避免修改字段导致“提交的与看到的不一致”
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    btn.textContent = "登录中…";
    inputs.forEach((input) => { input.disabled = true; });
    try {
      const payload = await api.login(form.username.value.trim(), form.password.value);
      session.save(payload);
      toast(`欢迎回来，${payload.user?.username || form.username.value}`, "ok");
      // 先同步替换 hash（不触发 hashchange），再执行唯一一次 boot：
      // 既保证登录后会话/权限已加载，又避免 boot 与 hashchange 双重渲染。
      if (location.hash !== "#/terminal") history.replaceState(null, "", "#/terminal");
      await boot();
    } catch (err) {
      toast(err.message || "登录失败", "error");
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      btn.textContent = "登录";
      inputs.forEach((input) => { input.disabled = false; });
    }
  });
}

function shell() {
  const app = document.getElementById("app");
  app.className = "app";
  app.innerHTML = `
    <aside class="sidebar">
      <div class="brand"><div class="logo-mark">S</div><b>SSHops</b></div>
      <nav id="nav"></nav>
      <div class="who">
        <b id="who-name">—</b>
        <span id="who-roles">—</span>
        <div style="margin-top:8px"><button class="btn btn-ghost btn-sm" id="logout">退出登录</button></div>
      </div>
    </aside>
    <section class="main">
      <header class="topbar">
        <div class="topbar-title">
          <button class="btn btn-ghost btn-sm nav-toggle" id="nav-toggle"
                  aria-label="打开导航" aria-expanded="false" aria-controls="nav">☰</button>
          <div><h2 id="page-title">—</h2><div class="crumbs" id="page-sub"></div></div>
        </div>
        <div class="topbar-right">
          <div id="top-actions" class="toolbar" style="margin:0"></div>
          ${themeButton()}
        </div>
      </header>
      <main class="content" id="view"></main>
    </section>`;

  syncThemeButtons();
  const nav = app.querySelector("#nav");
  nav.innerHTML = NAV.map((g) => `
    <div class="nav-group">${esc(g.group)}</div>
    ${g.items.filter((i) => can(i.perm)).map((i) => `
      <div class="nav-item" data-page="${i.id}" role="link" tabindex="0"><span class="ico">${i.icon}</span>${esc(i.label)}</div>`).join("")}
  `).join("");

  const navToggle = app.querySelector("#nav-toggle");
  const navBackdrop = document.createElement("div");
  navBackdrop.className = "nav-backdrop";
  navBackdrop.hidden = true;
  app.appendChild(navBackdrop);
  navToggle.addEventListener("click", () => {
    setMobileNav(!app.classList.contains("nav-open"));
  });
  navBackdrop.addEventListener("click", () => setMobileNav(false));

  nav.addEventListener("click", (e) => {
    const item = e.target.closest(".nav-item");
    if (item) {
      location.hash = `#/${item.dataset.page}`;
      setMobileNav(false);
    }
  });
  // 键盘可操作：Enter/Space 等价于点击，避免只能用鼠标导航
  nav.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const item = e.target.closest(".nav-item");
    if (!item) return;
    e.preventDefault();
    location.hash = `#/${item.dataset.page}`;
  });

  app.querySelector("#who-name").textContent = state.user?.username || "—";
  app.querySelector("#who-roles").textContent = (state.perms.roles || []).join(" / ") || "无角色";

  app.querySelector("#logout").addEventListener("click", async () => {
    // api.logout 内部负责吊销令牌、清理 Cookie 并广播跨标签页登出
    try { await api.logout(); } catch { /* 会话已失效也要回到登录页 */ }
    location.hash = "#/login";
    loginView();
  });
}

async function renderPage() {
  const { page, params } = parseHash();
  if (page === "login") { loginView(); return; }

  if (!session.isLoggedIn()) { loginView(); return; }
  if (!PAGES[page]) { location.hash = "#/terminal"; return; }

  if (!document.querySelector(".app")) {
    shell();
  } else {
    setMobileNav(false);
  }

  document.querySelectorAll(".nav-item").forEach((el) => {
    const active = el.dataset.page === page;
    el.classList.toggle("active", active);
    if (active) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
  });
  const [title, sub] = TITLES[page] || [page, ""];
  document.getElementById("page-title").textContent = title;
  document.getElementById("page-sub").textContent = sub;
  document.getElementById("top-actions").innerHTML = "";

  // 路由切换时关闭遗留模态框，触发其 onClose（停止轮询、释放引用）
  closeAllModals();
  const oldView = document.getElementById("view");
  if (typeof oldView?._cleanup === "function") {
    try { oldView._cleanup(); } catch { /* 忽略清理异常 */ }
    oldView._cleanup = null;
  }
  // 每次路由使用全新容器：上一页面的异步请求即使晚到，也只能写入已脱离文档的旧节点，
  // 不会覆盖当前页面内容（消除快速切换时的渲染竞态）。
  const view = document.createElement("main");
  view.className = "content";
  view.id = "view";
  view.dataset.page = page;
  if (oldView) oldView.replaceWith(view);
  else document.querySelector(".main")?.appendChild(view);
  view.innerHTML = `<div class="loading-row"><span class="spinner"></span>加载中…</div>`;

  const requiredPerm = NAV.flatMap((g) => g.items).find((i) => i.id === page)?.perm;
  if (!can(requiredPerm)) {
    view.innerHTML = `<div class="empty"><div class="big">⛔</div>
      <div>当前账号没有访问「${esc(title)}」的权限</div>
      <div class="faint" style="margin-top:6px">请联系管理员分配对应操作权限</div></div>`;
    return;
  }

  try {
    const mod = await PAGES[page]();
    await mod.default(view, {
      params,
      user: state.user,
      perms: state.perms,
      can,
      navigate: (hash) => { location.hash = hash; }
    });
  } catch (err) {
    view.innerHTML = `<div class="empty"><div class="big">⚠</div>
      <div>页面加载失败：${esc(err.message || err)}</div>
      <button class="btn btn-primary" style="margin-top:14px" id="page-retry">重试</button></div>`;
    view.querySelector("#page-retry")?.addEventListener("click", () => { renderPage(); });
  }
  state.path = page;
}

async function boot() {
  session.purgeLegacy();
  if (!session.isLoggedIn()) { loginView(); return; }
  try {
    const [me, perms] = await Promise.all([api.me(), api.permissions()]);
    state.user = me;
    state.perms = perms;
  } catch (err) {
    // 只有明确的认证失败才清除会话；网络抖动/服务端 5xx 不应把用户踢回登录页，
    // 否则正在进行的终端会话和本地上下文会被无辜丢弃。
    if (err?.status === 401) {
      session.clear();
      loginView();
      return;
    }
    const app = document.getElementById("app");
    app.className = "";
    app.innerHTML = `
      <div class="login"><div class="login-card">
        <div class="logo-mark">S</div><h1>SSHops</h1>
        <p class="sub">无法加载会话信息</p>
        <p class="hint">${esc(err?.message || "网络异常")}</p>
        <button class="btn btn-primary" id="boot-retry" style="width:100%">重试</button>
        <button class="btn btn-ghost" id="boot-relogin" style="width:100%;margin-top:8px">重新登录</button>
      </div></div>`;
    app.querySelector("#boot-retry").addEventListener("click", () => { boot(); });
    app.querySelector("#boot-relogin").addEventListener("click", () => {
      session.clear();
      location.hash = "#/login";
      loginView();
    });
    return;
  }
  shell();
  await renderPage();
}

window.addEventListener("hashchange", () => {
  if (!session.isLoggedIn()) { loginView(); return; }
  // 会话/权限尚未加载（例如直接深链接进入）时先走完整 boot
  if (!state.user) { boot(); return; }
  renderPage();
});

// 事件处理器里的漏网异步异常统一提示，避免"点了没反应"且控制台无痕
window.addEventListener("unhandledrejection", (e) => {
  console.error("Unhandled promise rejection", e.reason);
  const message = e.reason instanceof ApiError ? e.reason.message : "操作未完成，请稍后重试";
  toast(message, "error");
});

// 跨标签页登出/令牌被清除时，本标签页同步回到登录页，避免继续展示已失效数据
window.addEventListener("storage", (e) => {
  if (e.key && e.key.startsWith("sshops.") && !session.isLoggedIn()) {
    location.hash = "#/login";
    loginView();
  }
});

function updateNetworkBanner() {
  const banner = document.getElementById("net-banner");
  if (!banner) return;
  const offline = navigator.onLine === false;
  banner.hidden = !offline;
  banner.textContent = offline ? "网络已断开：当前操作可能失败，恢复后再重试" : "";
}

window.addEventListener("offline", () => { updateNetworkBanner(); toast("网络已断开", "warn"); });
window.addEventListener("online", () => { updateNetworkBanner(); toast("网络已恢复", "ok"); });
updateNetworkBanner();

// 全局键盘：Esc 收起移动端导航；"/" 聚焦当前页搜索框（终端等输入控件内不拦截）
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") setMobileNav(false);
  if (e.key === "/" && !document.querySelector(".modal-mask")
      && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "")) {
    const search = document.querySelector("#view input[type=search], #view .input");
    if (search) {
      e.preventDefault();
      search.focus();
    }
  }
});

if (location.hash === "" || location.hash === "#/") {
  location.hash = session.isLoggedIn() ? "#/terminal" : "#/login";
}
boot();
