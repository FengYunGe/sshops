// 审计与命令日志：只读查询（append-only）
import { api } from "../api.js";
import { empty, esc, fmtTime, loading, openModal, statusBadge } from "../ui.js";

const LIMIT = 100;

export default async function render(view) {
  const state = { tab: "audit", auditOffset: 0, auditTotal: 0, cmdOffset: 0 };

  view.innerHTML = `
    <div class="tabs">
      <div class="tab active" data-tab="audit">审计日志</div>
      <div class="tab" data-tab="command">命令日志</div>
    </div>
    <div id="panel"></div>`;

  const panel = view.querySelector("#panel");

  function auditPanel() {
    panel.innerHTML = `
      <div class="toolbar">
        <input class="input" style="max-width:130px" id="a-user" type="number" placeholder="用户 ID" />
        <input class="input" style="max-width:220px" id="a-action" placeholder="动作，如 terminal.open" />
        <select class="select" style="max-width:150px" id="a-result">
          <option value="">全部结果</option><option value="success">success</option>
          <option value="failed">failed</option><option value="blocked">blocked</option>
        </select>
        <input class="input" style="max-width:210px" id="a-since" type="datetime-local" title="起始时间" />
        <input class="input" style="max-width:210px" id="a-until" type="datetime-local" title="结束时间" />
        <button class="btn btn-primary" id="a-search">查询</button>
        <div class="spacer"></div>
        <span class="faint mono-sm" id="a-total">—</span>
      </div>
      <div class="card"><div id="a-list">${loading()}</div></div>
      <div class="pager">
        <button class="btn btn-sm" id="a-prev">上一页</button>
        <button class="btn btn-sm" id="a-next">下一页</button>
      </div>`;

    async function load() {
      const box = panel.querySelector("#a-list");
      box.innerHTML = loading();
      const q = new URLSearchParams({ limit: LIMIT, offset: state.auditOffset });
      const user = panel.querySelector("#a-user").value.trim();
      const action = panel.querySelector("#a-action").value.trim();
      const result = panel.querySelector("#a-result").value;
      const since = panel.querySelector("#a-since").value;
      const until = panel.querySelector("#a-until").value;
      if (user) q.set("user_id", user);
      if (action) q.set("action", action);
      if (result) q.set("result", result);
      if (since) q.set("since", new Date(since).toISOString());
      if (until) q.set("until", new Date(until).toISOString());

      try {
        const res = await api.get(`/api/audit-logs?${q}`);
        state.auditTotal = res.total;
        panel.querySelector("#a-total").textContent = `共 ${res.total} 条`;
        panel.querySelector("#a-prev").disabled = state.auditOffset === 0;
        panel.querySelector("#a-next").disabled = state.auditOffset + LIMIT >= res.total;
        if (!res.items.length) { box.innerHTML = empty("没有匹配的审计日志"); return; }
        box.innerHTML = `<table class="table"><thead><tr>
            <th>时间</th><th>用户</th><th>动作</th><th>对象</th><th>结果</th>
            <th>来源 IP</th><th>风险</th><th class="right">详情</th>
          </tr></thead><tbody>${res.items.map((r) => `
            <tr>
              <td class="mono-sm">${fmtTime(r.created_at)}</td>
              <td class="mono-sm">${r.user_id ?? "—"}</td>
              <td><b>${esc(r.action)}</b></td>
              <td class="mono-sm">${esc(r.object_type || "—")}${r.object_id ? ` #${esc(r.object_id)}` : ""}</td>
              <td>${statusBadge(r.result === "success" ? "success" : "failed", r.result)}</td>
              <td class="mono-sm">${esc(r.source_ip || "—")}</td>
              <td>${(r.risk_flags || []).map((f) => `<span class="badge warn">${esc(f)}</span>`).join(" ") || "—"}</td>
              <td class="right"><button class="btn btn-sm" data-detail="${r.id}">查看</button></td>
            </tr>`).join("")}</tbody></table>`;

        box.querySelectorAll("[data-detail]").forEach((btn) => {
          btn.onclick = () => {
            const row = res.items.find((x) => x.id === Number(btn.dataset.detail));
            if (!row) return;
            openModal({
              title: `审计日志 #${row.id}`,
              wide: true,
              body: `<div class="pre">${esc(JSON.stringify(row, null, 2))}</div>`
            });
          };
        });
      } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
    }

    panel.querySelector("#a-search").addEventListener("click", () => { state.auditOffset = 0; load(); });
    panel.querySelector("#a-user").addEventListener("keydown", (e) => { if (e.key === "Enter") { state.auditOffset = 0; load(); } });
    panel.querySelector("#a-action").addEventListener("keydown", (e) => { if (e.key === "Enter") { state.auditOffset = 0; load(); } });
    panel.querySelector("#a-prev").addEventListener("click", () => {
      state.auditOffset = Math.max(0, state.auditOffset - LIMIT);
      load();
    });
    panel.querySelector("#a-next").addEventListener("click", () => {
      if (state.auditOffset + LIMIT >= state.auditTotal) return;
      state.auditOffset += LIMIT;
      load();
    });
    load();
  }

  function commandPanel() {
    panel.innerHTML = `
      <div class="toolbar">
        <input class="input" style="max-width:130px" id="c-user" type="number" placeholder="用户 ID" />
        <input class="input" style="max-width:130px" id="c-asset" type="number" placeholder="资产 ID" />
        <select class="select" style="max-width:150px" id="c-channel">
          <option value="">全部通道</option><option value="ssh">ssh</option><option value="telnet">telnet</option>
        </select>
        <button class="btn btn-primary" id="c-search">查询</button>
        <div class="spacer"></div>
        <span class="faint mono-sm">命令内容已脱敏 · Telnet 为明文通道</span>
      </div>
      <div class="card"><div id="c-list">${loading()}</div></div>
      <div class="pager"><button class="btn btn-sm" id="c-next">下一页</button></div>`;

    async function load() {
      const box = panel.querySelector("#c-list");
      box.innerHTML = loading();
      const q = new URLSearchParams({ limit: LIMIT, offset: state.cmdOffset });
      const user = panel.querySelector("#c-user").value.trim();
      const asset = panel.querySelector("#c-asset").value.trim();
      const channel = panel.querySelector("#c-channel").value;
      if (user) q.set("user_id", user);
      if (asset) q.set("asset_id", asset);
      if (channel) q.set("channel", channel);

      try {
        const res = await api.get(`/api/command-logs?${q}`);
        panel.querySelector("#c-next").disabled = res.items.length < LIMIT;
        if (!res.items.length) { box.innerHTML = empty("暂无命令日志"); return; }
        box.innerHTML = `<table class="table"><thead><tr>
            <th>时间</th><th>用户</th><th>资产</th><th>通道</th><th>风险处置</th>
            <th>结果</th><th>命令</th><th>会话</th>
          </tr></thead><tbody>${res.items.map((r) => `
            <tr>
              <td class="mono-sm">${fmtTime(r.executed_at)}</td>
              <td class="mono-sm">${r.user_id ?? "—"}</td>
              <td class="mono-sm">${r.asset_id ?? "—"}</td>
              <td>${r.channel === "telnet"
                ? `<span class="badge warn">telnet · 明文</span>`
                : `<span class="badge info">${esc(r.channel || "ssh")}</span>`}</td>
              <td>${r.risk_action ? statusBadge(r.risk_action === "block" ? "blocked" : "pending", r.risk_action) : "—"}</td>
              <td>${statusBadge(r.result_status || "unknown", r.result_status || "—")}</td>
              <td class="mono-sm" style="max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(r.command || "")}">${esc(r.command || "—")}</td>
              <td class="faint mono-sm">${esc(r.session_id || "—")}</td>
            </tr>`).join("")}</tbody></table>`;
      } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
    }

    panel.querySelector("#c-search").addEventListener("click", () => { state.cmdOffset = 0; load(); });
    panel.querySelector("#c-user").addEventListener("keydown", (e) => { if (e.key === "Enter") { state.cmdOffset = 0; load(); } });
    panel.querySelector("#c-asset").addEventListener("keydown", (e) => { if (e.key === "Enter") { state.cmdOffset = 0; load(); } });
    panel.querySelector("#c-next").addEventListener("click", () => { state.cmdOffset += LIMIT; load(); });
    load();
  }

  function switchTab(tab) {
    state.tab = tab;
    view.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tab));
    if (tab === "audit") auditPanel();
    else commandPanel();
  }

  view.querySelectorAll(".tab").forEach((t) => {
    t.addEventListener("click", () => switchTab(t.dataset.tab));
  });

  auditPanel();
}
