// 通用 UI 工具：toast、确认框、模态框、格式化
export function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

const MAX_TOASTS = 5;

export function toast(message, type = "ok", timeout = 3200) {
  const root = document.getElementById("toast-root");
  if (!root) return;
  // 错误风暴时限制同时存在的 toast 数量，防止 DOM 与定时器无界增长
  while (root.children.length >= MAX_TOASTS) root.firstElementChild?.remove();
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.setAttribute("role", type === "error" ? "alert" : "status");
  el.textContent = message;
  root.appendChild(el);
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .2s"; }, timeout - 220);
  setTimeout(() => el.remove(), timeout);
}

export function fmtTime(v) {
  if (!v) return "—";
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return String(v);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

export function fmtBytes(n) {
  if (n === null || n === undefined) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = Number(n); let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

const STATUS_MAP = {
  success: ["ok", "成功"], ok: ["ok", "正常"], active: ["ok", "正常"],
  running: ["info", "执行中"], pending: ["warn", "等待中"],
  failed: ["danger", "失败"], blocked: ["danger", "已拦截"], cancelled: ["warn", "已取消"],
  partial_success: ["warn", "部分成功"], skipped: ["", "已跳过"], disabled: ["", "已停用"],
  online: ["ok", "在线"], offline: ["danger", "离线"], unknown: ["", "未知"]
};

export function statusBadge(status, text) {
  const [cls, label] = STATUS_MAP[status] || ["", status || "—"];
  return `<span class="badge ${cls}">${esc(text || label)}</span>`;
}

export function empty(text = "暂无数据") {
  return `<div class="empty"><div class="big">◍</div>${esc(text)}</div>`;
}

export function loading(text = "加载中…") {
  return `<div class="loading-row" role="status" aria-busy="true"><span class="spinner"></span>${esc(text)}</div>`;
}

export function errorState(message) {
  return `<div class="empty"><div class="big">⚠</div><div>${esc(message)}</div></div>`;
}

// 当前打开的模态框关闭函数集合：路由切换时统一关闭，避免轮询/监听器脱离页面后继续运行
const activeModalClosers = new Set();
const modalStack = [];
let modalSeq = 0;

export function closeAllModals() {
  for (const close of [...activeModalClosers]) {
    try { close(); } catch { /* 单个关闭失败不影响其余 */ }
  }
}

export function openModal({ title, body, footer = "", wide = false, onMount, onClose, initialFocus = null }) {
  const root = document.getElementById("modal-root");
  if (!root) return { el: document.createElement("div"), close: () => {} };
  const titleId = `modal-title-${++modalSeq}`;
  const mask = document.createElement("div");
  mask.className = "modal-mask";
  mask.innerHTML = `
    <div class="modal ${wide ? "wide" : ""}" role="dialog" aria-modal="true" aria-labelledby="${titleId}">
      <div class="modal-head"><h3 id="${titleId}">${esc(title)}</h3>
        <button class="btn btn-ghost btn-sm" data-close aria-label="关闭">✕</button></div>
      <div class="modal-body">${body}</div>
      ${footer ? `<div class="modal-foot">${footer}</div>` : ""}
    </div>`;
  const previousFocus = document.activeElement;
  let closed = false;
  const isTop = () => modalStack[modalStack.length - 1] === close;
  const onKey = (e) => {
    // 只处理最上层模态框：嵌套弹窗时 Esc/Tab 不能影响父级
    if (!isTop()) return;
    if (e.key === "Escape") { e.preventDefault(); close(); return; }
    if (e.key !== "Tab") return;
    const focusables = [...mask.querySelectorAll(
      'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])'
    )].filter((el) => el.getClientRects().length > 0);
    if (focusables.length === 0) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  };
  const close = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKey);
    activeModalClosers.delete(close);
    const idx = modalStack.indexOf(close);
    if (idx >= 0) modalStack.splice(idx, 1);
    mask.remove();
    try { onClose?.(); } catch (err) { console.error("modal onClose failed", err); }
    if (previousFocus instanceof HTMLElement && previousFocus.isConnected) {
      try { previousFocus.focus(); } catch { /* ignore */ }
    }
  };
  mask.addEventListener("click", (e) => { if (e.target === mask) close(); });
  mask.querySelector("[data-close]").addEventListener("click", close);
  document.addEventListener("keydown", onKey);
  activeModalClosers.add(close);
  modalStack.push(close);
  root.appendChild(mask);
  onMount?.(mask, close);
  try {
    const target = initialFocus
      ? mask.querySelector(initialFocus)
      : mask.querySelector(".modal-body input, .modal-body select, .modal-body textarea");
    target?.focus();
  } catch { /* ignore */ }
  return { el: mask, close };
}

export function confirmDialog({ title = "确认操作", message, confirmText = "确认", danger = false }) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    const { el, close } = openModal({
      title,
      // 关闭（遮罩/✕/Esc）也必须 resolve，否则调用方会永久等待
      onClose: () => finish(false),
      // 危险操作默认聚焦“取消”，避免误按 Enter 直接执行删除/撤销
      initialFocus: danger ? "[data-no]" : "[data-yes]",
      body: `<p style="margin:0;color:var(--muted)">${esc(message)}</p>`,
      footer: `<button class="btn" data-no>取消</button>
               <button class="btn ${danger ? "btn-danger" : "btn-primary"}" data-yes>${esc(confirmText)}</button>`
    });
    el.querySelector("[data-no]").onclick = () => { finish(false); close(); };
    el.querySelector("[data-yes]").onclick = () => { finish(true); close(); };
  });
}

export function formValue(mask, name) {
  const el = mask.querySelector(`[name="${name}"]`);
  return el ? el.value.trim() : "";
}

export function formChecked(mask, name) {
  const el = mask.querySelector(`[name="${name}"]`);
  return el ? el.checked : false;
}

export function field(label, name, { type = "text", value = "", placeholder = "", hint = "", required = false, options = null } = {}) {
  const safeName = esc(name);
  const inputId = `fld-${safeName}`;
  if (options) {
    const opts = options.map((o) => `<option value="${esc(o.value)}" ${o.value === value ? "selected" : ""}>${esc(o.label)}</option>`).join("");
    return `<div class="field"><label for="${inputId}">${esc(label)}${required ? " *" : ""}</label>
      <select class="select" id="${inputId}" name="${safeName}">${opts}</select>${hint ? `<span class="hint">${esc(hint)}</span>` : ""}</div>`;
  }
  return `<div class="field"><label for="${inputId}">${esc(label)}${required ? " *" : ""}</label>
    <input class="input" id="${inputId}" name="${safeName}" type="${esc(type)}" value="${esc(value)}" placeholder="${esc(placeholder)}" />
    ${hint ? `<span class="hint">${esc(hint)}</span>` : ""}</div>`;
}

/** 异步操作期间禁用按钮，防止双击重复提交（创建、触发、删除等）。 */
export function withBusy(button, fn) {
  return async (...args) => {
    if (!button || button.disabled) return undefined;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    try { return await fn(...args); }
    finally {
      if (button.isConnected) {
        button.disabled = false;
        button.removeAttribute("aria-busy");
      }
    }
  };
}

/** 复制文本到剪贴板；失败时提示用户手动选择，不静默失败。 */
export async function copyText(text) {
  const value = String(text ?? "");
  if (!value.trim()) { toast("没有可复制的内容", "warn"); return; }
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
    } else {
      const area = document.createElement("textarea");
      area.value = value;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand("copy");
      area.remove();
      if (!ok) throw new Error("copy rejected");
    }
    toast("已复制到剪贴板");
  } catch {
    toast("复制失败，请手动选择文本", "error");
  }
}

export function debounce(fn, ms = 260) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}
