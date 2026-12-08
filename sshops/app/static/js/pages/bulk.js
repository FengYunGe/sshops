// 批量作业：目标选择 / 策略 / 进度 / 逐目标输出
import { api } from "../api.js";
import { confirmDialog, copyText, empty, esc, field, fmtTime, formValue, loading, openModal, statusBadge, toast, withBusy } from "../ui.js";

export default async function render(view, ctx) {
  const canRun = ctx.can("bulk_command");
  const state = { jobs: [], assets: [], timer: null };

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
      ${canRun ? `<button class="btn btn-primary" id="btn-new">+ 新建批量作业</button>` : ""}
    </div>
    <div class="card"><div id="list">${loading()}</div></div>`;

  async function load() {
    const box = view.querySelector("#list");
    const status = view.querySelector("#f-status").value;
    try {
      state.jobs = await api.get(`/api/bulk/jobs?limit=50${status ? `&status=${status}` : ""}`);
      if (!state.jobs.length) { box.innerHTML = empty("暂无批量作业"); return; }
      box.innerHTML = `<table class="table"><thead><tr>
          <th>#</th><th>类型</th><th>命令 / 脚本</th><th>状态</th><th>目标</th>
          <th>成功 / 失败 / 拦截</th><th>策略</th><th>创建时间</th><th class="right">操作</th>
        </tr></thead><tbody>${state.jobs.map((j) => `
          <tr>
            <td class="mono-sm">${j.id}</td>
            <td>${j.job_type === "bulk_script" ? `<span class="badge info">脚本</span>` : "命令"}</td>
            <td class="mono-sm" style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc((j.command || "").slice(0, 90))}</td>
            <td>${statusBadge(j.status)}</td>
            <td>${j.total_targets}</td>
            <td class="mono-sm"><span style="color:var(--ok)">${j.success_count}</span> /
              <span style="color:var(--danger)">${j.failed_count}</span> /
              <span style="color:var(--warn)">${j.blocked_count}</span></td>
            <td>${esc(j.execution_strategy)}</td>
            <td class="mono-sm">${fmtTime(j.created_at)}</td>
            <td><div class="actions">
              <button class="btn btn-sm" data-act="detail" data-id="${j.id}">详情</button>
              ${j.status === "running" || j.status === "pending" ? `<button class="btn btn-sm btn-danger" data-act="cancel" data-id="${j.id}">取消</button>` : ""}
            </div></td>
          </tr>`).join("")}</tbody></table>`;
    } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
  }

  async function openCreate() {
    if (!state.assets.length) {
      try { state.assets = await api.get("/api/assets?limit=200"); } catch (err) { toast(err.message, "error"); return; }
    }
    const assetRows = state.assets.map((a) => `
      <label class="check" style="padding:5px 0">
        <input type="checkbox" name="target" value="${a.id}" />
        <span>${esc(a.name)} <span class="faint mono-sm">${esc(a.hostname || a.ip || "")}:${a.port}</span></span>
      </label>`).join("") || `<p class="muted">没有可用资产</p>`;

    const { el, close } = openModal({
      title: "新建批量命令作业",
      wide: true,
      body: `
        <div class="field"><label>命令 *</label>
          <textarea class="textarea" name="command" placeholder="uptime"></textarea>
          <span class="hint">命令会先经过服务端命令规则校验（scope=bulk）</span></div>
        <div class="split">
          ${field("执行策略", "strategy", { options: [
            { value: "parallel", label: "parallel · 并发" },
            { value: "serial", label: "serial · 串行" },
            { value: "rolling", label: "rolling · 分批滚动" }
          ] })}
          ${field("最大并发", "max_concurrency", { type: "number", value: 20 })}
        </div>
        <div class="split" id="rolling-opts" style="display:none">
          ${field("每批数量", "batch_size", { type: "number", value: 10 })}
          ${field("批间隔（秒）", "batch_delay_seconds", { type: "number", value: 2 })}
        </div>
        <div class="split">
          ${field("错误策略", "error_strategy", { options: [
            { value: "continue_on_error", label: "失败继续" },
            { value: "stop_on_error", label: "失败即停" }
          ] })}
          ${field("熔断阈值（0~1，留空不启用）", "batch_failure_threshold", { type: "number", placeholder: "0.5" })}
        </div>
        <div class="field"><label>目标资产 *</label>
          <div style="max-height:220px;overflow:auto;border:1px solid var(--border);border-radius:7px;padding:8px 12px">
            <label class="check" style="border-bottom:1px solid var(--border);padding-bottom:6px;margin-bottom:4px">
              <input type="checkbox" id="sel-all" /> 全选（${state.assets.length}）
            </label>
            ${assetRows}
          </div></div>`,
      footer: `<button class="btn" data-cancel>取消</button>
               <button class="btn" data-preview>预览目标</button>
               <button class="btn btn-primary" data-save>创建并执行</button>`
    });

    el.querySelector('[name="strategy"]').addEventListener("change", (e) => {
      el.querySelector("#rolling-opts").style.display = e.target.value === "rolling" ? "" : "none";
    });
    el.querySelector("#sel-all").addEventListener("change", (e) => {
      el.querySelectorAll('[name="target"]').forEach((c) => { c.checked = e.target.checked; });
    });
    el.querySelector("[data-cancel]").onclick = close;

    const targets = () => [...el.querySelectorAll('[name="target"]:checked')].map((c) => Number(c.value));

    el.querySelector("[data-preview]").onclick = async () => {
      const ids = targets();
      if (!ids.length) { toast("请先选择目标资产", "warn"); return; }
      try {
        const res = await api.post("/api/bulk/preview", { asset_ids: ids });
        toast(`将命中 ${res.total} 台资产`, "ok");
      } catch (err) { toast(err.message, "error"); }
    };

    const saveBtn = el.querySelector("[data-save]");
    saveBtn.onclick = withBusy(saveBtn, async () => {
      const command = el.querySelector('[name="command"]').value.trim();
      const ids = targets();
      if (!command) { toast("请输入命令", "warn"); return; }
      if (!ids.length) { toast("请选择目标资产", "warn"); return; }
      const strategy = formValue(el, "strategy");
      const body = {
        command,
        targets: { asset_ids: ids },
        strategy,
        max_concurrency: Number(formValue(el, "max_concurrency") || 20),
        error_strategy: formValue(el, "error_strategy")
      };
      if (strategy === "rolling") {
        body.batch_size = Number(formValue(el, "batch_size") || 10);
        body.batch_delay_seconds = Number(formValue(el, "batch_delay_seconds") || 0);
      }
      const th = formValue(el, "batch_failure_threshold");
      if (th) body.batch_failure_threshold = Number(th);
      try {
        const job = await api.post("/api/bulk/commands", body);
        toast(`作业 #${job.id} 已创建，正在后台执行`);
        close(); load();
        setTimeout(() => openDetail(job.id), 700);
      } catch (err) { toast(err.message, "error"); }
    });
  }

  async function openDetail(jobId) {
    let timer = null;
    const { el, close } = openModal({
      title: `作业 #${jobId} 详情`,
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
          <div class="toolbar"><div>${statusBadge(job.status)} <span class="faint mono-sm">策略 ${esc(job.execution_strategy)} · 并发 ${job.max_concurrency}</span></div></div>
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
          stop(); load();
        }
      } catch (err) {
        el.querySelector("#detail-body").innerHTML = empty(`加载失败：${err.message}`);
        stop();
      }
    }

    await refresh();
    timer = setInterval(refresh, 2500);
  }

  view.querySelector("#f-status").addEventListener("change", load);
  view.querySelector("#btn-refresh").addEventListener("click", load);
  if (canRun) view.querySelector("#btn-new").addEventListener("click", openCreate);

  view.querySelector("#list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const id = Number(btn.dataset.id);
    if (btn.dataset.act === "detail") openDetail(id);
    if (btn.dataset.act === "cancel") {
      if (!(await confirmDialog({ message: `取消作业 #${id}？已在执行的目标会尽量收尾。`, danger: true, confirmText: "取消作业" }))) return;
      try { await api.post(`/api/bulk/jobs/${id}/cancel`); toast("已发送取消"); load(); }
      catch (err) { toast(err.message, "error"); }
    }
  });

  await load();
  state.timer = setInterval(() => {
    if (document.querySelector(".modal-mask")) return;
    if (state.jobs.some((j) => j.status === "running" || j.status === "pending")) load();
  }, 4000);
  view._cleanup = () => clearInterval(state.timer);
}
