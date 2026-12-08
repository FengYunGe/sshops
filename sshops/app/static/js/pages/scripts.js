// 脚本库：列表 / 新建 / 编辑描述 / 版本管理 / 删除
import { api } from "../api.js";
import { confirmDialog, empty, esc, field, fmtTime, formValue, loading, openModal, toast, withBusy } from "../ui.js";

export default async function render(view, ctx) {
  const canManage = ctx.can("script_manage");
  const state = { items: [] };

  view.innerHTML = `
    <div class="toolbar">
      <input class="input" style="max-width:260px" id="f-search" placeholder="搜索脚本名称" />
      <div class="spacer"></div>
      ${canManage ? `<button class="btn btn-primary" id="btn-new">+ 新建脚本</button>` : ""}
    </div>
    <div class="card"><div id="list">${loading()}</div></div>`;

  async function load() {
    const box = view.querySelector("#list");
    box.innerHTML = loading();
    const search = view.querySelector("#f-search").value.trim();
    try {
      const rows = await api.get(`/api/scripts?limit=200${search ? `&search=${encodeURIComponent(search)}` : ""}`);
      state.items = rows;
      if (!rows.length) { box.innerHTML = empty("脚本库为空"); return; }
      box.innerHTML = `<table class="table"><thead><tr>
          <th>名称</th><th>最新版本</th><th>参数</th><th>状态</th><th>更新时间</th><th class="right">操作</th>
        </tr></thead><tbody>${rows.map((s) => `
          <tr>
            <td><b>${esc(s.name)}</b><div class="sub">${esc(s.description || "")}</div></td>
            <td class="mono-sm">v${s.latest_version}</td>
            <td class="mono-sm">${(s.parameters || []).length} 个</td>
            <td>${s.enabled ? `<span class="badge ok">启用</span>` : `<span class="badge">停用</span>`}</td>
            <td class="mono-sm">${fmtTime(s.updated_at)}</td>
            <td><div class="actions">
              ${canManage ? `<button class="btn btn-sm" data-act="versions" data-id="${s.id}">版本</button>
              <button class="btn btn-sm" data-act="newver" data-id="${s.id}">新版本</button>
              <button class="btn btn-sm" data-act="toggle" data-id="${s.id}">${s.enabled ? "停用" : "启用"}</button>
              <button class="btn btn-sm btn-danger" data-act="del" data-id="${s.id}">删除</button>` : ""}
            </div></td>
          </tr>`).join("")}</tbody></table>`;
    } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
  }

  function openCreate() {
    const { el, close } = openModal({
      title: "新建脚本",
      wide: true,
      body: `
        ${field("脚本名称", "name", { required: true })}
        ${field("描述", "description")}
        <div class="field"><label>脚本内容 *</label>
          <textarea class="textarea" name="content" style="min-height:220px" placeholder="#!/bin/bash&#10;set -e&#10;uptime"></textarea>
          <span class="hint">内容作为命令在目标 shell 中执行；批量作业会先经过命令规则校验</span></div>
        ${field("变更说明", "change_summary", { placeholder: "初版" })}`,
      footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>创建</button>`
    });
    el.querySelector("[data-cancel]").onclick = close;
    const saveBtn = el.querySelector("[data-save]");
    saveBtn.onclick = withBusy(saveBtn, async () => {
      const body = {
        name: formValue(el, "name"),
        description: formValue(el, "description") || null,
        content: el.querySelector('[name="content"]').value,
        change_summary: formValue(el, "change_summary") || null,
        parameters: []
      };
      if (!body.name || !body.content) { toast("名称与内容必填", "warn"); return; }
      try { await api.post("/api/scripts", body); toast("脚本已创建"); close(); load(); }
      catch (err) { toast(err.message, "error"); }
    });
  }

  async function openVersions(script) {
    let rows = [];
    try { rows = await api.get(`/api/scripts/${script.id}/versions`); } catch (err) { toast(err.message, "error"); return; }
    openModal({
      title: `版本历史 · ${script.name}`,
      wide: true,
      body: rows.length ? `<table class="table"><thead><tr><th>版本</th><th>说明</th><th>时间</th><th></th></tr></thead>
        <tbody>${rows.map((v) => `<tr>
          <td class="mono-sm">v${v.version}</td>
          <td>${esc(v.change_summary || "—")}</td>
          <td class="mono-sm">${fmtTime(v.created_at)}</td>
          <td class="right"><button class="btn btn-sm" data-view="${v.version}">查看</button></td>
        </tr>`).join("")}</tbody></table>` : empty("暂无版本"),
      onMount: (el) => {
        el.addEventListener("click", (e) => {
          const ver = e.target.dataset?.view;
          if (!ver) return;
          const v = rows.find((x) => String(x.version) === ver);
          if (v) openModal({ title: `v${v.version} 内容`, wide: true, body: `<div class="pre">${esc(v.content)}</div>` });
        });
      }
    });
  }

  function openNewVersion(script) {
    const { el, close } = openModal({
      title: `新建版本 · ${script.name}`,
      wide: true,
      body: `<div class="field"><label>新内容 *</label>
          <textarea class="textarea" name="content" style="min-height:220px"></textarea></div>
        ${field("变更说明", "change_summary")}`,
      footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>提交</button>`
    });
    el.querySelector("[data-cancel]").onclick = close;
    el.querySelector("[data-save]").onclick = async () => {
      const content = el.querySelector('[name="content"]').value;
      if (!content) { toast("内容不能为空", "warn"); return; }
      try {
        await api.post(`/api/scripts/${script.id}/versions`, {
          content, change_summary: formValue(el, "change_summary") || null
        });
        toast("新版本已创建"); close(); load();
      } catch (err) { toast(err.message, "error"); }
    };
  }

  view.querySelector("#f-search").addEventListener("input", () => {
    clearTimeout(view._t); view._t = setTimeout(load, 280);
  });
  if (canManage) view.querySelector("#btn-new").addEventListener("click", openCreate);

  view.querySelector("#list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const script = state.items.find((s) => s.id === Number(btn.dataset.id));
    if (!script) return;
    try {
      if (btn.dataset.act === "versions") openVersions(script);
      if (btn.dataset.act === "newver") openNewVersion(script);
      if (btn.dataset.act === "toggle") {
        await api.patch(`/api/scripts/${script.id}`, { enabled: !script.enabled });
        toast(script.enabled ? "已停用" : "已启用"); load();
      }
      if (btn.dataset.act === "del") {
        if (!(await confirmDialog({ message: `删除脚本「${script.name}」？`, danger: true, confirmText: "删除" }))) return;
        await api.del(`/api/scripts/${script.id}`); toast("已删除"); load();
      }
    } catch (err) { toast(err.message, "error"); }
  });

  await load();
  view._cleanup = () => clearTimeout(view._t);
}
