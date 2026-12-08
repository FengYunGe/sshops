// 定时任务：Cron 预览 / 启停 / 立即执行 / 删除
import { api } from "../api.js";
import { confirmDialog, empty, esc, field, fmtTime, formChecked, formValue, loading, openModal, toast, withBusy } from "../ui.js";

export default async function render(view, ctx) {
  const canManage = ctx.can("schedule_manage");
  const state = { items: [] };

  view.innerHTML = `
    <div class="toolbar">
      <button class="btn" id="btn-refresh">刷新</button>
      <div class="spacer"></div>
      ${canManage ? `<button class="btn btn-primary" id="btn-new">+ 新建定时任务</button>` : ""}
    </div>
    <div class="card"><div id="list">${loading()}</div></div>`;

  async function load() {
    const box = view.querySelector("#list");
    box.innerHTML = loading();
    try {
      const rows = await api.get("/api/scheduled-jobs?limit=200");
      state.items = rows;
      if (!rows.length) { box.innerHTML = empty("暂无定时任务"); return; }
      box.innerHTML = `<table class="table"><thead><tr>
          <th>名称</th><th>Cron</th><th>时区</th><th>状态</th><th>下次执行</th>
          <th>连续失败</th><th class="right">操作</th></tr></thead>
        <tbody>${rows.map((j) => `
          <tr>
            <td><b>${esc(j.name)}</b><div class="sub">${j.job_type === "bulk_script" ? `脚本 #${j.script_id}` : "命令"}</div></td>
            <td class="mono-sm">${esc(j.cron_expression)}</td>
            <td class="mono-sm">${esc(j.timezone)}</td>
            <td>${j.enabled ? `<span class="badge ok">启用</span>` : `<span class="badge">停用</span>`}</td>
            <td class="mono-sm">${fmtTime(j.next_run_at)}</td>
            <td class="mono-sm">${j.consecutive_failures > 0 ? `<span class="badge danger">${j.consecutive_failures}</span>` : "0"}</td>
            <td><div class="actions">
              ${canManage ? `<button class="btn btn-sm" data-act="toggle" data-id="${j.id}">${j.enabled ? "停用" : "启用"}</button>
              <button class="btn btn-sm" data-act="trigger" data-id="${j.id}">立即执行</button>
              <button class="btn btn-sm btn-danger" data-act="del" data-id="${j.id}">删除</button>` : ""}
            </div></td>
          </tr>`).join("")}</tbody></table>`;
    } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
  }

  async function openCreate() {
    const { el, close } = openModal({
      title: "新建定时任务",
      wide: true,
      body: `
        ${field("名称", "name", { required: true })}
        ${field("任务类型", "job_type", { options: [
          { value: "bulk_command", label: "执行命令" },
          { value: "bulk_script", label: "执行脚本" }
        ] })}
        <div id="cmd-wrap"><div class="field"><label>命令 *</label>
          <textarea class="textarea" name="command" placeholder="uptime"></textarea></div></div>
        <div id="script-wrap" style="display:none">${field("脚本 ID", "script_id", { type: "number", hint: "在脚本库中查看 ID" })}</div>
        ${field("目标资产 ID（逗号分隔）", "asset_ids", { placeholder: "1,2,3", hint: "执行时解析为动态目标" })}
        <div class="split">
          ${field("Cron 表达式", "cron_expression", { value: "0 2 * * *", required: true, hint: "5 或 6 段" })}
          ${field("时区", "timezone", { value: "Asia/Shanghai" })}
        </div>
        <div class="split">
          ${field("重叠策略", "overlap_policy", { options: [
            { value: "skip", label: "skip · 跳过本次" }, { value: "queue", label: "queue · 排队等待" }
          ] })}
          ${field("连续失败阈值（0=关闭）", "failure_threshold", { type: "number", value: 3 })}
        </div>
        <div class="toolbar"><button class="btn" id="btn-preview" type="button">预览未来 5 次执行</button></div>
        <div id="cron-preview" class="pre" style="display:none"></div>
        <label class="check"><input type="checkbox" name="enabled" checked /> 创建后立即启用</label>`,
      footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>创建</button>`
    });

    el.querySelector('[name="job_type"]').addEventListener("change", (e) => {
      const script = e.target.value === "bulk_script";
      el.querySelector("#cmd-wrap").style.display = script ? "none" : "";
      el.querySelector("#script-wrap").style.display = script ? "" : "none";
    });
    el.querySelector("#btn-preview").onclick = async () => {
      try {
        const res = await api.post("/api/scheduled-jobs/cron-preview", {
          cron: formValue(el, "cron_expression"), timezone: formValue(el, "timezone") || "UTC"
        });
        const box = el.querySelector("#cron-preview");
        box.style.display = "";
        box.textContent = res.valid
          ? `未来 5 次执行：\n${res.next_5_runs.join("\n")}`
          : `Cron 无效：${res.error}`;
      } catch (err) { toast(err.message, "error"); }
    };
    el.querySelector("[data-cancel]").onclick = close;
    const saveBtn = el.querySelector("[data-save]");
    saveBtn.onclick = withBusy(saveBtn, async () => {
      const type = formValue(el, "job_type");
      const ids = formValue(el, "asset_ids").split(",").map((s) => Number(s.trim())).filter(Boolean);
      if (!ids.length) { toast("请填写目标资产 ID", "warn"); return; }
      const body = {
        name: formValue(el, "name"),
        job_type: type,
        target_selector: { asset_ids: ids },
        cron_expression: formValue(el, "cron_expression"),
        timezone: formValue(el, "timezone") || "UTC",
        overlap_policy: formValue(el, "overlap_policy"),
        failure_threshold: Number(formValue(el, "failure_threshold") || 0),
        enabled: formChecked(el, "enabled")
      };
      if (type === "bulk_script") body.script_id = Number(formValue(el, "script_id") || 0);
      else body.command = el.querySelector('[name="command"]').value.trim();
      try { await api.post("/api/scheduled-jobs", body); toast("定时任务已创建"); close(); load(); }
      catch (err) { toast(err.message, "error"); }
    });
  }

  view.querySelector("#btn-refresh").addEventListener("click", load);
  if (canManage) view.querySelector("#btn-new").addEventListener("click", openCreate);

  view.querySelector("#list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const job = state.items.find((j) => j.id === Number(btn.dataset.id));
    if (!job) return;
    try {
      if (btn.dataset.act === "toggle") {
        await api.patch(`/api/scheduled-jobs/${job.id}`, { enabled: !job.enabled });
        toast(job.enabled ? "已停用" : "已启用"); load();
      }
      if (btn.dataset.act === "trigger") {
        if (!(await confirmDialog({ message: `立即执行「${job.name}」？`, confirmText: "执行" }))) return;
        // 防重复点击：手动触发不是幂等操作，双击会创建两次执行记录
        btn.disabled = true;
        try {
          const res = await api.post(`/api/scheduled-jobs/${job.id}/trigger`, { reason: "manual_trigger", force: true });
          toast(`已触发，执行记录 #${res.job_execution_id}`);
        } finally {
          if (btn.isConnected) btn.disabled = false;
        }
      }
      if (btn.dataset.act === "del") {
        if (!(await confirmDialog({ message: `删除定时任务「${job.name}」？`, danger: true, confirmText: "删除" }))) return;
        await api.del(`/api/scheduled-jobs/${job.id}`); toast("已删除"); load();
      }
    } catch (err) { toast(err.message, "error"); }
  });

  await load();
}
