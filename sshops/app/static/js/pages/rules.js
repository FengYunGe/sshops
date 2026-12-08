// 命令规则：block / confirm / warn 列表与维护 + 即时测试
import { api } from "../api.js";
import { confirmDialog, empty, esc, field, fmtTime, formChecked, formValue, loading, openModal, toast, withBusy } from "../ui.js";

const ACTION_LABEL = { block: ["danger", "拦截"], confirm: ["warn", "需确认"], warn: ["", "告警"] };
const SCOPE_LABEL = { all: "全部", bulk: "批量作业", terminal: "终端" };

export default async function render(view, ctx) {
  const canManage = ctx.can("config_change");
  const state = { items: [] };

  view.innerHTML = `
    <div class="toolbar">
      <select class="select" style="max-width:170px" id="f-scope">
        <option value="">全部范围</option><option value="bulk">批量作业</option><option value="terminal">终端</option>
      </select>
      <div class="spacer"></div>
      ${canManage ? `<button class="btn btn-primary" id="btn-new">+ 新建规则</button>` : ""}
    </div>
    <div class="grid cols-2">
      <div class="card">
        <div class="card-head"><h3>规则列表</h3><span class="hint" id="f-count"></span></div>
        <div id="list">${loading()}</div>
      </div>
      <div class="card">
        <div class="card-head"><h3>规则即时测试</h3><span class="hint">不会执行命令</span></div>
        <div class="card-pad">
          <div class="field"><label>命令内容</label><textarea class="textarea" id="test-cmd" placeholder="rm -rf /"></textarea></div>
          <div class="field"><label>作用范围</label>
            <select class="select" id="test-scope"><option value="bulk">批量作业</option><option value="terminal">终端</option></select></div>
          <button class="btn btn-primary" id="btn-test">测试匹配</button>
          <div class="mt" id="test-result"></div>
        </div>
      </div>
    </div>`;

  async function load() {
    const box = view.querySelector("#list");
    box.innerHTML = loading();
    const scope = view.querySelector("#f-scope").value;
    try {
      const rows = await api.get(`/api/command-rules?limit=200${scope ? `&scope=${scope}` : ""}`);
      state.items = rows;
      view.querySelector("#f-count").textContent = `${rows.length} 条`;
      if (!rows.length) { box.innerHTML = empty("还没有命令规则"); return; }
      box.innerHTML = `<table class="table"><thead><tr>
          <th>名称</th><th>处置</th><th>范围</th><th>启用</th><th>创建时间</th><th class="right">操作</th>
        </tr></thead><tbody>${rows.map((r) => {
          const [cls, label] = ACTION_LABEL[r.action] || ["", r.action];
          return `<tr>
            <td><b>${esc(r.name)}</b><div class="sub mono-sm">${esc(String(r.pattern || "").slice(0, 80))}</div></td>
            <td><span class="badge ${esc(cls)}">${esc(label)}</span></td>
            <td>${esc(SCOPE_LABEL[r.scope] || r.scope)}</td>
            <td>${r.enabled ? `<span class="badge ok">启用</span>` : `<span class="badge">停用</span>`}</td>
            <td class="mono-sm">${fmtTime(r.created_at)}</td>
            <td><div class="actions">
              ${canManage ? `<button class="btn btn-sm" data-act="toggle" data-id="${r.id}">${r.enabled ? "停用" : "启用"}</button>
              <button class="btn btn-sm" data-act="edit" data-id="${r.id}">编辑</button>
              <button class="btn btn-sm btn-danger" data-act="del" data-id="${r.id}">删除</button>` : ""}
            </div></td>
          </tr>`;
        }).join("")}</tbody></table>`;
    } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
  }

  function form(r = {}) {
    return `
      ${field("规则名称", "name", { value: r.name, required: true })}
      ${field("处置方式", "action", { value: r.action || "block", options: [
        { value: "block", label: "block · 直接拦截" },
        { value: "confirm", label: "confirm · 需人工确认" },
        { value: "warn", label: "warn · 仅告警" }
      ] })}
      ${field("作用范围", "scope", { value: r.scope || "all", options: [
        { value: "all", label: "全部" }, { value: "bulk", label: "批量作业" }, { value: "terminal", label: "终端" }
      ] })}
      <div class="field"><label>正则表达式 *</label>
        <textarea class="textarea" name="pattern" placeholder="^\\s*rm\\s+-rf\\s+/">${esc(r.pattern || "")}</textarea>
        <span class="hint">服务端会做正则校验与 ReDoS 风险检测</span></div>
      ${field("描述", "description", { value: r.description })}
      <label class="check"><input type="checkbox" name="enabled" ${r.enabled !== false ? "checked" : ""} /> 启用</label>`;
  }

  function openEditor(rule = null) {
    const { el, close } = openModal({
      title: rule ? "编辑规则" : "新建规则",
      body: form(rule || {}),
      wide: true,
      footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>保存</button>`
    });
    el.querySelector("[data-cancel]").onclick = close;
    const saveBtn = el.querySelector("[data-save]");
    saveBtn.onclick = withBusy(saveBtn, async () => {
      const body = {
        name: formValue(el, "name"),
        action: formValue(el, "action"),
        scope: formValue(el, "scope"),
        pattern: el.querySelector('[name="pattern"]').value.trim(),
        description: formValue(el, "description") || null,
        enabled: formChecked(el, "enabled")
      };
      if (!body.name || !body.pattern) { toast("名称与正则必填", "warn"); return; }
      try {
        if (rule) await api.patch(`/api/command-rules/${rule.id}`, body);
        else await api.post("/api/command-rules", body);
        toast("规则已保存"); close(); load();
      } catch (err) { toast(err.message, "error"); }
    });
  }

  view.querySelector("#f-scope").addEventListener("change", load);
  if (canManage) view.querySelector("#btn-new").addEventListener("click", () => openEditor());

  view.querySelector("#btn-test").addEventListener("click", async () => {
    const command = view.querySelector("#test-cmd").value;
    const scope = view.querySelector("#test-scope").value;
    if (!command.trim()) { toast("请输入命令", "warn"); return; }
    try {
      const res = await api.post("/api/command-rules/test", { command, scope });
      view.querySelector("#test-result").innerHTML = res.matched
        ? `<div class="pre">命中规则 #${res.rule_id} · ${esc(res.rule_name)}
处置：<b>${esc(res.action)}</b></div>`
        : `<div class="pre">未命中任何规则（命令将被放行）</div>`;
    } catch (err) { toast(err.message, "error"); }
  });

  view.querySelector("#list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const rule = state.items.find((r) => r.id === Number(btn.dataset.id));
    if (!rule) return;
    try {
      if (btn.dataset.act === "edit") openEditor(rule);
      if (btn.dataset.act === "toggle") {
        await api.patch(`/api/command-rules/${rule.id}`, { enabled: !rule.enabled });
        toast(rule.enabled ? "规则已停用" : "规则已启用"); load();
      }
      if (btn.dataset.act === "del") {
        if (!(await confirmDialog({ message: `删除规则「${rule.name}」？`, danger: true, confirmText: "删除" }))) return;
        await api.del(`/api/command-rules/${rule.id}`); toast("已删除"); load();
      }
    } catch (err) { toast(err.message, "error"); }
  });

  await load();
}
