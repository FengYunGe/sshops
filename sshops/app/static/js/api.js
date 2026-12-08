// API 客户端：HttpOnly Cookie 会话、CSRF 双重提交、自动刷新、统一错误处理。
// JWT 不再进入 localStorage/sessionStorage；JS 只能读取非 HttpOnly 的 CSRF Token。
const LEGACY_KEY = { access: "sshops.access", refresh: "sshops.refresh", user: "sshops.user" };
const CSRF_COOKIE = "sshops_csrf";
const CSRF_HEADER = "X-CSRF-Token";
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

function readCookie(name) {
  const prefix = `${name}=`;
  for (const part of document.cookie.split(";")) {
    const item = part.trim();
    if (!item.startsWith(prefix)) continue;
    try { return decodeURIComponent(item.slice(prefix.length)); } catch { return null; }
  }
  return null;
}

export const session = {
  get csrf() { return readCookie(CSRF_COOKIE); },
  save(payload) {
    // Cookie 模式只把用户信息交给调用方；令牌由浏览器自动管理
    if (!payload || !payload.user) throw new Error("登录响应无效");
  },
  purgeLegacy() {
    // 升级清理：旧版本可能把 JWT 留在 localStorage，尽早移除
    localStorage.removeItem(LEGACY_KEY.access);
    localStorage.removeItem(LEGACY_KEY.refresh);
    localStorage.removeItem(LEGACY_KEY.user);
  },
  clear() {
    this.purgeLegacy();
    // CSRF Cookie 非 HttpOnly，可由前端删除；HttpOnly 会话 Cookie 由服务端清理
    document.cookie = `${CSRF_COOKIE}=; Max-Age=0; Path=/; SameSite=Lax`;
  },
  isLoggedIn() { return Boolean(this.csrf); }
};

function describeDetail(detail) {
  if (Array.isArray(detail)) {
    return detail.slice(0, 3).map((e) => {
      const loc = (e.loc || []).filter((x) => !["body", "query", "path"].includes(x)).join(".");
      const msg = String(e.msg || "参数无效").replace(/^Value error,\s*/, "");
      return loc ? `${loc}：${msg}` : msg;
    }).join("；");
  }
  if (detail && typeof detail === "object") return detail.message || "";
  return String(detail || "");
}

export class ApiError extends Error {
  constructor(status, detail) {
    let d = detail;
    if (Array.isArray(d)) d = { message: describeDetail(d) };
    else if (!d || typeof d !== "object") d = { message: String(d || "") };
    const message = d.message || describeDetail(d.detail) || d.error_code;
    super(message || `请求失败（HTTP ${status}）`);
    this.status = status;
    this.code = d.error_code || `HTTP_${status}`;
    this.traceId = d.trace_id;
  }
}

const DEFAULT_TIMEOUT_MS = 30_000;
const RAW_TIMEOUT_MS = 120_000;
const REFRESH_TIMEOUT_MS = 15_000;

function fetchWithTimeout(path, init, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  return fetch(path, { ...init, signal: controller.signal })
    .finally(() => clearTimeout(timer));
}

let refreshInFlight = null;

async function doRefreshNow() {
  if (!refreshInFlight) {
    const headers = { "Content-Type": "application/json", "X-Auth-Mode": "cookie" };
    if (session.csrf) headers[CSRF_HEADER] = session.csrf;
    refreshInFlight = fetchWithTimeout("/api/auth/refresh", {
      method: "POST",
      headers,
      body: "{}",
      cache: "no-store",
      credentials: "same-origin"
    }, REFRESH_TIMEOUT_MS).then(async (res) => {
      if (!res.ok) return false;
      session.save(await res.json());
      return true;
    }).catch(() => false).finally(() => { refreshInFlight = null; });
  }
  return refreshInFlight;
}

async function doRefresh() {
  if (!session.isLoggedIn()) return false;
  // 同一 Refresh Token 被两个标签页并发轮换会触发重放检测并撤销全部会话。
  // Web Locks 跨标签页串行化刷新；不支持时退化为单标签页去重。
  if (navigator.locks?.request) {
    try {
      return await navigator.locks.request("sshops.token-refresh", doRefreshNow);
    } catch {
      return false;
    }
  }
  return doRefreshNow();
}

function parseDetail(body) {
  if (!body) return null;
  try {
    const j = JSON.parse(body);
    return j.detail ?? j;
  } catch {
    return { message: body.slice(0, 300) };
  }
}

export async function request(path, options = {}) {
  const {
    method = "GET", body, raw = false, headers = {}, retry = true,
    timeout = raw ? RAW_TIMEOUT_MS : DEFAULT_TIMEOUT_MS
  } = options;
  const methodUpper = String(method).toUpperCase();
  const h = { ...headers };
  if (body !== undefined && !(body instanceof Blob) && !(body instanceof ArrayBuffer)) {
    h["Content-Type"] = h["Content-Type"] || "application/json";
  }
  // Cookie 会话的写请求必须带 CSRF 双重提交头
  if (!SAFE_METHODS.has(methodUpper)) {
    const csrf = session.csrf;
    if (csrf) h[CSRF_HEADER] = csrf;
  }

  // cache: no-store 避免浏览器缓存携带权限数据的响应；超时防止请求永久挂起
  const init = { method, headers: h, cache: "no-store", credentials: "same-origin" };
  if (body !== undefined) {
    init.body = (typeof body === "string" || body instanceof Blob || body instanceof ArrayBuffer)
      ? body : JSON.stringify(body);
  }

  let res;
  try {
    res = await fetchWithTimeout(path, init, timeout);
  } catch (err) {
    console.error("API request failed", path, err);
    const message = err?.name === "AbortError"
      ? `请求超时（${Math.round(timeout / 1000)} 秒），请稍后重试`
      : "网络异常，无法连接服务器";
    throw new ApiError(0, { message });
  }
  if (res.status === 401 && retry && session.isLoggedIn() && !path.startsWith("/api/auth/")) {
    if (await doRefresh()) return request(path, { ...options, retry: false });
    session.clear();
    location.hash = "#/login";
    throw new ApiError(401, { message: "登录已过期，请重新登录" });
  }
  if (!res.ok) {
    throw new ApiError(res.status, parseDetail(await res.text()));
  }
  if (raw) return res;
  if (res.status === 204) return null;
  const text = await res.text();
  if (!text) return null;
  try { return JSON.parse(text); } catch { return text; }
}

export const api = {
  login: (username, password) => request("/api/auth/login", {
    method: "POST",
    body: { username, password },
    headers: { "X-Auth-Mode": "cookie" }
  }),
  async logout() {
    try {
      try {
        await request("/api/auth/logout", { method: "POST", body: {} });
      } catch (err) {
        // Access Token 恰好过期时，先用 Cookie 刷新再撤销，确保 Refresh Token 被真正吊销
        if (err?.status === 401 && await doRefresh()) {
          await request("/api/auth/logout", { method: "POST", body: {}, retry: false });
        } else {
          throw err;
        }
      }
    } finally {
      session.clear();
      // 通知其他标签页同步登出（storage 事件仅跨标签页触发）
      localStorage.setItem("sshops.logged_out", String(Date.now()));
    }
  },
  me: () => request("/api/auth/me"),
  permissions: () => request("/api/auth/permissions"),
  get: (p) => request(p),
  post: (p, b) => request(p, { method: "POST", body: b }),
  patch: (p, b) => request(p, { method: "PATCH", body: b }),
  put: (p, b) => request(p, { method: "PUT", body: b }),
  del: (p) => request(p, { method: "DELETE" }),
  download: (p) => request(p, { raw: true }),
  upload: (p, file) => request(p, {
    method: "POST",
    body: file,
    headers: { "Content-Type": "application/octet-stream" },
    timeout: RAW_TIMEOUT_MS
  })
};

export function wsUrl(path) {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${location.host}${path}`;
}
