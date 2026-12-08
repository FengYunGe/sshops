// 执行历史：批量 / 定时作业的统一查询与详情
import { api } from "../api.js";
import { confirmDialog, copyText, empty, esc, fmtTime, loading, openModal, statusBadge, toast } from "../ui.js";

export default async function render(view, ctx) {
  const canCancel = ctx.can("bulk_command");
  const state = { items: [], offset: 0, limit: 50, hasMore: false };

  view.innerHTML = `
    <div class="toolbar">
      <select class="select" style="max-width:170px" id="f-status">
        <option value="">全部状态</option>
        <option value="running">执行中</option><option value="success">成功</option>
        <option value="partial_success">部分成功</option><option value="failed">失败</option>
        <option value="cancelled">已取消</option><option value="pending">等待中</option>
      </select>
      <button class="btn" id="btn-refresh">刷新</button>
      <div class="spacer"></div>
      <span class="faint mono-sm" id="page-info"></span>
    </div>
    <div class="card"><div id="list">${loading()}</div></div>
    <div class="pager">
      <button class="btn btn-sm" id="prev">上一页</button>
      <button class="btn btn-sm" id="next">下一页</button>
    </div>`;

  async function load() {
    const box = view.querySelector("#list");
    const status = view.querySelector("#f-status").value;
    box.innerHTML = loading();
    try {
      const rows = await api.get(
        `/api/bulk/jobs?limit=${state.limit}&offset=${state.offset}${status ? `&status=${status}` : ""}`
      );
      state.items = rows;
      state.hasMore = rows.length === state.limit;
      view.querySelector("#page-info").textContent =
        `第 ${Math.floor(state.offset / state.limit) + 1} 页 · 本页 ${rows.length} 条`;
      view.querySelector("#prev").disabled = state.offset === 0;
      view.querySelector("#next").disabled = !state.hasMore;
      if (!rows.length) { box.innerHTML = empty("暂无执行记录"); return; }
      box.innerHTML = `<table class="table"><thead><tr>
          <th>#</th><th>类型</th><th>命令 / 脚本</th><th>用户</th><th>状态</th>
          <th>成功 / 失败 / 拦截</th><th>开始时间</th><th>结束时间</th><th class="right">操作</th>
        </tr></thead><tbody>${rows.map((j) => `
          <tr>
            <td class="mono-sm">${j.id}</td>
            <td>${j.job_type === "bulk_script" ? `<span class="badge info">脚本 v${j.script_version ?? "?"}</span>` : "命令"}</td>
            <td class="mono-sm" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc((j.command || "").slice(0, 90))}</td>
            <td class="mono-sm">#${j.user_id}</td>
            <td>${statusBadge(j.status)}</td>
            <td class="mono-sm"><span style="color:var(--ok)">${j.success_count}</span> /
              <span style="color:var(--danger)">${j.failed_count}</span> /
              <span style="color:var(--warn)">${j.blocked_count}</span>
              <span class="faint">/ ${j.total_targets}</span></td>
            <td class="mono-sm">${fmtTime(j.started_at)}</td>
            <td class="mono-sm">${fmtTime(j.finished_at)}</td>
            <td><div class="actions">
              <button class="btn btn-sm" data-act="detail" data-id="${j.id}">详情</button>
              ${canCancel && (j.status === "running" || j.status === "pending")
                ? `<button class="btn btn-sm btn-danger" data-act="cancel" data-id="${j.id}">取消</button>` : ""}
            </div></td>
          </tr>`).join("")}</tbody></table>`;
    } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
  }

  async function openDetail(jobId) {
    let timer = null;
    const { el, close } = openModal({
      title: `执行记录 #${jobId}`,
      wide: true,
      body: `<div id="detail-body">${loading()}</div>`,
      footer: `<button class="btn" data-cancel>关闭</button>`,
      // 任何关闭方式（按钮/遮罩/✕/Esc/路由切换）都必须停止轮询
      onClose: () => stop()
    });
    const stop = () => { if (timer) clearInterval(timer); };
    el.querySelector("[data-cancel]").onclick = () => { stop(); close(); };

    async function refresh() {
      try {
        const [job, targets] = await Promise.all([
          api.get(`/api/bulk/jobs/${jobId}`),
          api.get(`/api/bulk/jobs/${jobId}/targets?limit=200`)
        ]);
        el.querySelector("#detail-body").innerHTML = `
          <div class="grid cols-4" style="margin-bottom:16px">
            <div class="card card-pad kpi"><span class="n">${job.total_targets}</span><span class="l">目标总数</span></div>
            <div class="card card-pad kpi"><span class="n" style="color:var(--ok)">${job.success_count}</span><span class="l">成功</span></div>
            <div class="card card-pad kpi"><span class="n" style="color:var(--danger)">${job.failed_count}</span><span class="l">失败</span></div>
            <div class="card card-pad kpi"><span class="n" style="color:var(--warn)">${job.blocked_count}</span><span class="l">拦截</span></div>
          </div>
          <div class="toolbar"><div>${statusBadge(job.status)}
            <span class="faint mono-sm">策略 ${esc(job.execution_strategy)} · 并发 ${job.max_concurrency}
            · 触发用户 #${job.user_id}</span></div></div>
          <div class="pre" id="job-command" style="margin-bottom:8px">${esc(job.command || "")}</div>
          <div class="toolbar" style="margin-bottom:14px"><button class="btn btn-sm" data-copy-cmd>复制命令</button></div>
          ${targets.length ? `<table class="table"><thead><tr>
            <th>资产</th><th>状态</th><th>退出码</th><th>原因</th><th>耗时</th><th></th></tr></thead>
            <tbody>${targets.map((t) => `<tr>
              <td>${esc(t.asset_name || `#${t.asset_id}`)} ${t.insecure_channel ? `<span class="badge warn">Telnet</span>` : ""}</td>
              <td>${statusBadge(t.status)}</td>
              <td class="mono-sm">${t.exit_code ?? "—"}</td>
              <td class="mono-sm">${esc(t.error_reason || "—")}</td>
              <td class="mono-sm">${t.duration_ms ? Math.round(t.duration_ms) + " ms" : "—"}</td>
              <td class="right">${t.stdout_preview || t.stderr_preview
                ? `<button class="btn btn-sm" data-out="${t.id}">输出</button>` : ""}</td>
            </tr>`).join("")}</tbody></table>` : empty("暂无目标记录")}`;

        el.querySelector("[data-copy-cmd]")?.addEventListener("click", () => {
          copyText(el.querySelector("#job-command")?.textContent || "");
        });

        el.querySelectorAll("[data-out]").forEach((btn) => {
          btn.onclick = () => {
            const t = targets.find((x) => x.id === Number(btn.dataset.out));
            if (!t) return;
            const output = [t.stdout_preview || "", t.stderr_preview ? `--- stderr ---\n${t.stderr_preview}` : ""]
              .filter(Boolean).join("\n");
            const out = openModal({
              title: `输出 · ${t.asset_name || t.asset_id}`,
              wide: true,
              body: `<div class="pre">${esc(t.stdout_preview || "")}</div>
                ${t.stderr_preview ? `<h4 style="margin:12px 0 6px">stderr</h4><div class="pre">${esc(t.stderr_preview)}</div>` : ""}`,
              footer: `<button class="btn" data-copy-out>复制输出</button>`
            });
            out.el.querySelector("[data-copy-out]").onclick = () => copyText(output);
          };
        });

        if (["success", "failed", "partial_success", "cancelled"].includes(job.status)) {
          stop();
          load();
        }
      } catch (err) {
        el.querySelector("#detail-body").innerHTML = empty(`加载失败：${err.message}`);
        stop();
      }
    }

    await refresh();
    timer = setInterval(refresh, 3000);
  }

  view.querySelector("#f-status").addEventListener("change", () => { state.offset = 0; load(); });
  view.querySelector("#btn-refresh").addEventListener("click", load);
  view.querySelector("#prev").addEventListener("click", () => {
    state.offset = Math.max(0, state.offset - state.limit);
    load();
  });
  view.querySelector("#next").addEventListener("click", () => {
    if (!state.hasMore) return;
    state.offset += state.limit;
    load();
  });

  view.querySelector("#list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const id = Number(btn.dataset.id);
    if (btn.dataset.act === "detail") { openDetail(id); return; }
    if (btn.dataset.act === "cancel") {
      if (!(await confirmDialog({ message: `取消作业 #${id}？`, danger: true, confirmText: "取消作业" }))) return;
      try { await api.post(`/api/bulk/jobs/${id}/cancel`); toast("已发送取消"); load(); }
      catch (err) { toast(err.message, "error"); }
    }
  });

  await load();
}
