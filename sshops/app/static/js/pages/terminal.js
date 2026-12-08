// 远程终端：xterm.js 多标签 + WebSocket 会话（SSH / Telnet）
import { api, wsUrl } from "../api.js";
import { currentTheme, onThemeChange } from "../theme.js";
import { empty, esc, loading, toast } from "../ui.js";

const VENDOR_TIMEOUT_MS = 15_000;
let vendorPromise = null;

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    const timer = setTimeout(() => {
      s.remove();
      reject(new Error(`${src} 加载超时`));
    }, VENDOR_TIMEOUT_MS);
    s.onload = () => { clearTimeout(timer); resolve(); };
    s.onerror = () => { clearTimeout(timer); s.remove(); reject(new Error(`${src} 加载失败`)); };
    document.head.appendChild(s);
  });
}

function loadVendor() {
  if (vendorPromise) return vendorPromise;
  // 缓存失败时重置，允许用户重新进入页面后重试，而不是永久卡在失败状态
  vendorPromise = (async () => {
    await loadScript("/static/js/vendor/xterm.js");
    await loadScript("/static/js/vendor/addon-fit.js");
  })().catch((err) => {
    vendorPromise = null;
    throw err;
  });
  return vendorPromise;
}

// 深色/浅色各一套 ANSI 调色板：浅色使用更深的彩色值，避免白底对比度不足
const THEMES = {
  dark: {
    background: "#0a0e14", foreground: "#d6e0ec", cursor: "#3b82f6",
    selectionBackground: "#264f78", black: "#1b2330", red: "#ef4444", green: "#22c55e",
    yellow: "#f59e0b", blue: "#60a5fa", magenta: "#c084fc", cyan: "#22d3ee", white: "#e5edf7",
    brightBlack: "#475569", brightRed: "#f87171", brightGreen: "#4ade80", brightYellow: "#fbbf24",
    brightBlue: "#93c5fd", brightMagenta: "#d8b4fe", brightCyan: "#67e8f9", brightWhite: "#f8fafc"
  },
  light: {
    background: "#ffffff", foreground: "#1f2937", cursor: "#2563eb",
    selectionBackground: "#bfdbfe", black: "#0f172a", red: "#b91c1c", green: "#15803d",
    yellow: "#92400e", blue: "#1d4ed8", magenta: "#7e22ce", cyan: "#0e7490", white: "#334155",
    brightBlack: "#475569", brightRed: "#dc2626", brightGreen: "#16a34a", brightYellow: "#b45309",
    brightBlue: "#2563eb", brightMagenta: "#9333ea", brightCyan: "#0891b2", brightWhite: "#0f172a"
  }
};

function terminalTheme() {
  return currentTheme() === "light" ? THEMES.light : THEMES.dark;
}

export default async function render(view, ctx) {
  let assets = [];
  const tabs = [];
  let active = null;
  let seq = 0;

  view.innerHTML = `
    <div class="warn-banner">
      交互式终端发送的是按键流，命令规则只能记录会话风险、无法逐条拦截（与批量作业的强制拦截不同）。
      Telnet 会话为明文传输，凭证与命令可被中间人截获。
    </div>
    <div class="term-shell">
      <div class="term-tabs" id="tabs"><div class="term-tab active">选择主机</div></div>
      <div class="term-statusbar" id="status">
        <span id="status-text">未连接</span>
        <button class="btn btn-sm" id="reconnect" hidden>重新连接</button>
      </div>
      <div class="term-hosts" id="hosts">${loading("加载资产…")}</div>
      <div class="term-body" id="body"><div class="term-placeholder">从上方选择一台资产开始会话</div></div>
    </div>`;

  try { await loadVendor(); }
  catch (err) {
    if (view.isConnected) view.querySelector("#body").innerHTML = empty(err.message);
    return;
  }
  if (!view.isConnected) return; // 加载期间已切换路由

  try {
    assets = await api.get("/api/assets?limit=200");
  } catch (err) {
    if (view.isConnected) view.querySelector("#hosts").innerHTML = empty(`资产加载失败：${err.message}`);
    return;
  }
  if (!view.isConnected) return;

  const hosts = view.querySelector("#hosts");
  hosts.innerHTML = assets.length
    ? assets.map((a) => `
      <div class="host-chip" data-id="${a.id}">
        <b>${esc(a.name)}</b>
        <span>${esc(a.hostname || a.ip || "?")}:${a.port}</span>
        <span>${a.allow_telnet ? "SSH / Telnet" : "SSH"}</span>
      </div>`).join("")
    : empty("没有可用资产");

  hosts.addEventListener("click", (e) => {
    const chip = e.target.closest(".host-chip");
    if (!chip) return;
    const asset = assets.find((a) => a.id === Number(chip.dataset.id));
    if (asset) openTab(asset);
  });

  function setStatus(text, cls = "", canReconnect = false) {
    const bar = view.querySelector("#status");
    if (!bar) return;
    // 用 textContent 写入，避免资产名等数据被当作 HTML 解释
    bar.className = cls ? `term-statusbar ${cls}` : "term-statusbar";
    const span = bar.querySelector("#status-text");
    if (span) span.textContent = text;
    const retry = bar.querySelector("#reconnect");
    if (retry) retry.hidden = !canReconnect;
  }

  function renderTabs() {
    const box = view.querySelector("#tabs");
    box.innerHTML = tabs.map((t) => `
      <div class="term-tab ${t.id === active ? "active" : ""}" data-tab="${t.id}">
        <span>${esc(t.asset.name)}</span>
        <span class="x" data-close="${t.id}">✕</span>
      </div>`).join("") || `<div class="term-tab active">选择主机</div>`;
  }

  function openTab(asset) {
    if (tabs.find((t) => t.asset.id === asset.id && t.status !== "closed")) {
      activate(tabs.find((t) => t.asset.id === asset.id));
      return;
    }
    const id = ++seq;
    const wrap = document.createElement("div");
    wrap.style.height = "100%";
    wrap.dataset.wrap = String(id);
    const body = view.querySelector("#body");
    if (!tabs.length) body.innerHTML = "";
    body.appendChild(wrap);

    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    const terminalFonts = getComputedStyle(document.documentElement).getPropertyValue("--mono").trim()
      || '"JetBrains Mono", "Cascadia Code", "SF Mono", Consolas, Menlo, monospace';
    const term = new window.Terminal({
      theme: terminalTheme(),
      fontFamily: terminalFonts,
      fontSize: 13,
      lineHeight: 1.42,
      letterSpacing: 0.8,
      cursorBlink: true,
      cursorStyle: "bar",
      drawBoldTextInBrightColors: true,
      minimumContrastRatio: 4.5,
      smoothScrollDuration: reduceMotion ? 0 : 150,
      scrollback: 5000,
      convertEol: false
    });
    // Bell 视觉反馈：远程终端中的 \a（命令完成提示等）在状态栏/Toast 可能被错过，
    // 用终端容器自身的短暂闪烁来让用户"在终端里"感知到；prefers-reduced-motion 下禁用。
    if (!reduceMotion) {
      const shell = view.querySelector(".term-shell");
      shell.addEventListener("animationend", () => shell.classList.remove("bell-flash"));
      term.onBell(() => {
        if (!shell.classList.contains("bell-flash")) {
          shell.classList.remove("bell-flash");
          // 强制 reflow 才能重新触发动画
          void shell.offsetWidth;
          shell.classList.add("bell-flash");
        }
      });
    }
    const fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(wrap);
    fit.fit();

    const tab = { id, asset, term, fit, wrap, ws: null, status: "connecting", protocol: "ssh" };
    // 输入/尺寸监听只注册一次；重连时复用同一 tab，避免重复监听导致按键被发送多次
    term.onData((data) => {
      const ws = tab.ws;
      if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "input", data }));
    });
    term.onResize(({ cols, rows }) => {
      const ws = tab.ws;
      if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "resize", cols, rows }));
    });
    tabs.push(tab);
    activate(tab);
    renderTabs();
    connect(tab);
  }

  function activate(tab) {
    active = tab.id;
    tabs.forEach((t) => { t.wrap.style.display = t.id === tab.id ? "block" : "none"; });
    renderTabs();
    requestAnimationFrame(() => { try { tab.fit.fit(); tab.term.focus(); } catch { /* ignore */ } });
    const stateText = tab.status === "ready"
      ? "已连接"
      : ["failed", "closed"].includes(tab.status) ? "已断开" : "连接中…";
    setStatus(
      `${tab.asset.name} · ${tab.protocol.toUpperCase()} · ${stateText}`,
      "",
      ["failed", "closed"].includes(tab.status)
    );
  }

  function connect(tab) {
    // 认证在 101 握手前完成：同源 WS 自动携带 HttpOnly Cookie（子协议 "cookie"），
    // 失败时服务端直接返回 HTTP 401，不会建立会话。
    if (tab.ws && (tab.ws.readyState === WebSocket.CONNECTING || tab.ws.readyState === WebSocket.OPEN)) return;
    const url = wsUrl(`/api/terminal/${tab.asset.id}?cols=${tab.term.cols}&rows=${tab.term.rows}`);
    let ws;
    try {
      // Cookie 模式：同源 WS 握手自动携带 HttpOnly Cookie，不再把令牌暴露给 JS
      ws = new WebSocket(url, ["cookie"]);
    } catch (err) {
      tab.status = "failed";
      tab.term.writeln(`\r\n\x1b[31m无法建立 WebSocket 连接：${String(err?.message || err)}\x1b[0m`);
      if (tab.id === active) setStatus(`${tab.asset.name} · 无法建立连接`, "", true);
      return;
    }
    ws.binaryType = "arraybuffer";
    tab.ws = ws;

    ws.onopen = () => {
      // 认证已在握手阶段完成，不再发送 token
    };

    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        let msg = null;
        try { msg = JSON.parse(ev.data); } catch { return; }
        if (msg.type === "ready") {
          tab.status = "ready";
          tab.protocol = msg.protocol || "ssh";
          tab.term.writeln(`\r\n\x1b[32m● 已连接 ${msg.asset}（${tab.protocol.toUpperCase()}）\x1b[0m`);
          if (msg.insecure) tab.term.writeln("\x1b[33m⚠ Telnet 明文会话：所有数据未加密\x1b[0m");
          if (tab.id === active) setStatus(`${tab.asset.name} · ${tab.protocol.toUpperCase()} · 已连接`);
        } else if (msg.type === "error") {
          tab.term.writeln(`\r\n\x1b[31m连接失败：${esc(msg.message)}\x1b[0m`);
          tab.status = "failed";
        }
        return;
      }
      tab.term.write(new Uint8Array(ev.data));
    };

    ws.onclose = (ev) => {
      tab.status = ev.code === 1000 ? "closed" : "failed";
      const reason = {
        4401: "认证失败，请重新登录", 4403: "无该资产终端权限",
        4408: "握手超时", 4502: "连接目标失败"
      }[ev.code] || `连接已关闭（${ev.code}）`;
      tab.term.writeln(`\r\n\x1b[33m${reason}\x1b[0m`);
      // 认证/权限失败重连无意义，只有网络类/目标类中断才提供重连
      const retryable = ![4401, 4403].includes(ev.code);
      if (tab.id === active) setStatus(`${tab.asset.name} · ${reason}`, "", retryable);
    };

    ws.onerror = () => { /* onclose 统一处理 */ };
  }

  view.querySelector("#reconnect").addEventListener("click", () => {
    const tab = tabs.find((t) => t.id === active);
    if (!tab) return;
    tab.status = "connecting";
    tab.term.writeln("\r\n\x1b[36m正在重新连接…\x1b[0m");
    setStatus(`${tab.asset.name} · ${tab.protocol.toUpperCase()} · 连接中…`);
    connect(tab);
  });

  view.querySelector("#tabs").addEventListener("click", (e) => {
    const closeId = e.target.dataset?.close;
    if (closeId) {
      const tab = tabs.find((t) => t.id === Number(closeId));
      if (tab) {
        try { tab.ws?.close(1000); } catch { /* ignore */ }
        tab.wrap.remove();
        const idx = tabs.indexOf(tab);
        tabs.splice(idx, 1);
        if (active === tab.id) {
          const next = tabs[Math.max(0, idx - 1)];
          if (next) activate(next);
          else {
            active = null;
            view.querySelector("#body").innerHTML = `<div class="term-placeholder">从上方选择一台资产开始会话</div>`;
            setStatus("未连接");
            renderTabs();
          }
        } else renderTabs();
      }
      return;
    }
    const tabEl = e.target.closest("[data-tab]");
    if (tabEl) {
      const tab = tabs.find((t) => t.id === Number(tabEl.dataset.tab));
      if (tab) activate(tab);
    }
  });

  // 页面主题切换时，已打开的终端同步换用对应 ANSI 调色板
  const offTheme = onThemeChange(() => {
    const theme = terminalTheme();
    tabs.forEach((t) => {
      try { t.term.options.theme = theme; } catch { /* 老版本 xterm 不支持动态主题时忽略 */ }
    });
  });
  const resizeHandler = () => { const t = tabs.find((x) => x.id === active); if (t) { try { t.fit.fit(); } catch { /* ignore */ } } };
  window.addEventListener("resize", resizeHandler);
  view._cleanup = () => {
    offTheme();
    window.removeEventListener("resize", resizeHandler);
    tabs.forEach((t) => { try { t.ws?.close(1000); } catch { /* ignore */ } });
    toast("终端会话已关闭", "warn", 1600);
  };
}
