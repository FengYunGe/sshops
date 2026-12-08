// 资产管理：列表 / 筛选 / 新建 / 编辑 / 删除 / 变更历史 / 资产组
import { api } from "../api.js";
import { confirmDialog, empty, esc, field, fmtTime, formChecked, formValue, loading, openModal, statusBadge, toast, withBusy } from "../ui.js";

const CI_TYPES = [
  ["physical_server", "物理服务器"], ["virtual_machine", "虚拟机"],
  ["network_device", "网络设备"], ["security_device", "安全设备"], ["generic_ssh", "通用 SSH"]
];
const CI_LABEL = Object.fromEntries(CI_TYPES);

export default async function render(view, ctx) {
  const canWrite = ctx.can("asset_manage");
  const canGroupManage = ctx.can("group_manage");
  const state = { search: "", ci_type: "", group_id: "", limit: 50, offset: 0, items: [], groups: [] };

  view.innerHTML = `
    <div class="toolbar">
      <input class="input" style="max-width:240px" id="f-search" placeholder="搜索名称 / IP / 主机名" />
      <select class="select" style="max-width:160px" id="f-ci"><option value="">全部类型</option>
        ${CI_TYPES.map(([v, l]) => `<option value="${v}">${l}</option>`).join("")}</select>
      <select class="select" style="max-width:200px" id="f-group"><option value="">全部资产组</option></select>
      <button class="btn" id="btn-groups">资产组</button>
      <div class="spacer"></div>
      ${canWrite ? `<button class="btn btn-primary" id="btn-new">+ 新建资产</button>` : ""}
    </div>
    <div class="card"><div id="list">${loading()}</div></div>
    <div class="pager" id="pager"></div>`;

  async function loadGroups() {
    try {
      state.groups = await api.get("/api/asset-groups");
      const sel = view.querySelector("#f-group");
      sel.innerHTML = `<option value="">全部资产组</option>` +
        state.groups.map((g) => `<option value="${g.id}">${esc(g.name)}</option>`).join("");
    } catch { /* 忽略 */ }
  }

  async function load() {
    const box = view.querySelector("#list");
    box.innerHTML = loading();
    const q = new URLSearchParams();
    if (state.search) q.set("search", state.search);
    if (state.ci_type) q.set("ci_type", state.ci_type);
    if (state.group_id) q.set("group_id", state.group_id);
    q.set("limit", state.limit);
    q.set("offset", state.offset);
    try {
      const items = await api.get(`/api/assets?${q}`);
      state.items = items;
      renderTable(items);
    } catch (err) {
      box.innerHTML = empty(`加载失败：${err.message}`);
    }
  }

  function renderTable(items) {
    const box = view.querySelector("#list");
    if (!items.length) { box.innerHTML = empty("还没有资产，先创建资产组与凭证再添加资产"); return; }
    box.innerHTML = `
      <table class="table">
        <thead><tr>
          <th>名称</th><th>地址</th><th>类型</th><th>协议</th><th>资产组</th>
          <th>状态</th><th>更新时间</th><th class="right">操作</th>
        </tr></thead>
        <tbody>${items.map((a) => `
          <tr>
            <td><b>${esc(a.name)}</b>${(a.tags || []).length ? `<div class="sub">${a.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join(" ")}</div>` : ""}</td>
            <td class="mono-sm">${esc(a.hostname || a.ip || "—")}:${a.port}</td>
            <td>${esc(CI_LABEL[a.ci_type] || a.ci_type)}</td>
            <td>${a.protocol_pref === "telnet" || a.allow_telnet
              ? `<span class="badge warn">Telnet</span>`
              : `<span class="badge">SSH</span>`}</td>
            <td>${esc(groupName(a.group_id))}</td>
            <td>${statusBadge(a.status === "active" ? "ok" : a.status, a.status)}</td>
            <td class="mono-sm">${fmtTime(a.updated_at)}</td>
            <td><div class="actions">
              <button class="btn btn-sm" data-act="versions" data-id="${a.id}">历史</button>
              <button class="btn btn-sm" data-act="relations" data-id="${a.id}">关系</button>
              ${canWrite ? `<button class="btn btn-sm" data-act="edit" data-id="${a.id}">编辑</button>
              <button class="btn btn-sm btn-danger" data-act="del" data-id="${a.id}">删除</button>` : ""}
            </div></td>
          </tr>`).join("")}</tbody>
      </table>`;
  }

  function groupName(id) {
    const g = state.groups.find((x) => x.id === id);
    return g ? g.name : (id ? `#${id}` : "—");
  }

  function assetForm(a = {}) {
    return `
      ${field("名称", "name", { value: a.name, required: true })}
      <div class="split">
        ${field("IP 地址", "ip", { value: a.ip, placeholder: "10.0.0.10" })}
        ${field("主机名", "hostname", { value: a.hostname, placeholder: "web-01.example.com" })}
      </div>
      <div class="split">
        ${field("端口", "port", { type: "number", value: a.port ?? 22 })}
        ${field("CI 类型", "ci_type", { value: a.ci_type || "generic_ssh", options: CI_TYPES.map(([v, l]) => ({ value: v, label: l })) })}
      </div>
      <div class="split">
        ${field("首选协议", "protocol_pref", { value: a.protocol_pref || "ssh", options: [
          { value: "ssh", label: "SSH" }, { value: "telnet", label: "Telnet" }, { value: "auto", label: "自动降级" }
        ] })}
        ${field("资产组", "group_id", { value: String(a.group_id ?? ""), options:
          [{ value: "", label: "（不分组）" }, ...state.groups.filter((g) => !g.inherited || g.id === a.group_id).map((g) => ({ value: String(g.id), label: g.name }))] })}
      </div>
      ${field("凭证", "credential_id", { value: String(a.credential_id ?? ""), hint: "需先在「凭证管理」中创建", options: [{ value: "", label: "（未绑定）" }] })}
      <div class="split">
        ${field("厂商", "vendor", { value: a.vendor })}
        ${field("型号", "model", { value: a.model })}
      </div>
      ${field("标签", "tags", { value: (a.tags || []).join(", "), hint: "逗号分隔" })}
      <label class="check"><input type="checkbox" name="allow_telnet" ${a.allow_telnet ? "checked" : ""} />
        允许 Telnet 降级（明文传输，风险自负）</label>`;
  }

  async function openAssetModal(asset = null) {
    const { el, close } = openModal({
      title: asset ? "编辑资产" : "新建资产",
      body: assetForm(asset || {}),
      wide: true,
      footer: `<button class="btn" data-cancel>取消</button>
               <button class="btn btn-primary" data-save>${asset ? "保存" : "创建"}</button>`
    });
    // 凭证下拉
    try {
      const creds = await api.get("/api/credentials");
      const sel = el.querySelector('[name="credential_id"]');
      sel.innerHTML = `<option value="">（未绑定）</option>` +
        creds.map((c) => `<option value="${c.id}" ${c.id === asset?.credential_id ? "selected" : ""}>${esc(c.name)} (${esc(c.username)})</option>`).join("");
    } catch { /* 无权限时保持空 */ }

    el.querySelector("[data-cancel]").onclick = close;
    const saveBtn = el.querySelector("[data-save]");
    saveBtn.onclick = withBusy(saveBtn, async () => {
      const body = {
        name: formValue(el, "name"),
        ip: formValue(el, "ip") || null,
        hostname: formValue(el, "hostname") || null,
        port: Number(formValue(el, "port") || 22),
        ci_type: formValue(el, "ci_type"),
        protocol_pref: formValue(el, "protocol_pref"),
        group_id: formValue(el, "group_id") ? Number(formValue(el, "group_id")) : null,
        credential_id: formValue(el, "credential_id") ? Number(formValue(el, "credential_id")) : null,
        vendor: formValue(el, "vendor") || null,
        model: formValue(el, "model") || null,
        tags: formValue(el, "tags") ? formValue(el, "tags").split(",").map((s) => s.trim()).filter(Boolean) : [],
        allow_telnet: formChecked(el, "allow_telnet")
      };
      if (!body.name) { toast("名称必填", "warn"); return; }
      try {
        if (asset) await api.patch(`/api/assets/${asset.id}`, body);
        else await api.post("/api/assets", body);
        toast(asset ? "资产已更新" : "资产已创建");
        close(); load();
      } catch (err) { toast(err.message, "error"); }
    });
  }

  async function openVersions(asset) {
    let rows = [];
    try { rows = await api.get(`/api/assets/${asset.id}/versions`); } catch (err) { toast(err.message, "error"); return; }
    openModal({
      title: `变更历史 · ${asset.name}`,
      wide: true,
      body: rows.length ? `<table class="table"><thead><tr><th>时间</th><th>原因</th><th>变更字段</th></tr></thead>
        <tbody>${rows.map((v) => `<tr>
          <td class="mono-sm">${fmtTime(v.created_at)}</td>
          <td>${esc(v.change_reason || "—")}</td>
          <td class="mono-sm">${esc(Object.keys(v.diff || {}).join(", ") || "初始版本")}</td>
        </tr>`).join("")}</tbody></table>` : empty("暂无变更记录")
    });
  }

  async function openGroups() {
    openModal({
      title: "资产组",
      body: `<div id="group-list">${loading()}</div>
             ${canGroupManage ? `<div class="mt" style="display:flex;gap:8px">
               <input class="input" id="new-group" placeholder="新资产组名称" />
               <button class="btn btn-primary" id="add-group">添加</button>
             </div>` : ""}`,
      onMount: async (el, close) => {
        async function reload() {
          try {
            state.groups = await api.get("/api/asset-groups");
            el.querySelector("#group-list").innerHTML = state.groups.length
              ? `<table class="table"><thead><tr><th>名称</th><th>描述</th><th></th></tr></thead><tbody>
                  ${state.groups.map((g) => `<tr><td>${esc(g.name)}${g.inherited ? ` <span class="badge">只读</span>` : ""}</td><td class="muted">${esc(g.description || "—")}</td>
                    <td class="right">${canGroupManage && !g.inherited ? `<button class="btn btn-sm" data-gren="${g.id}">重命名</button> <button class="btn btn-sm btn-danger" data-gdel="${g.id}">删除</button>` : ""}</td></tr>`).join("")}
                </tbody></table>`
              : empty("还没有资产组");
            const sel = view.querySelector("#f-group");
            sel.innerHTML = `<option value="">全部资产组</option>` +
              state.groups.map((g) => `<option value="${g.id}" ${String(g.id) === state.group_id ? "selected" : ""}>${esc(g.name)}</option>`).join("");
          } catch (err) { toast(err.message, "error"); }
        }
        el.querySelector("#add-group")?.addEventListener("click", async () => {
          const name = el.querySelector("#new-group").value.trim();
          if (!name) return;
          try { await api.post("/api/asset-groups", { name }); el.querySelector("#new-group").value = ""; toast("资产组已创建"); await reload(); }
          catch (err) { toast(err.message, "error"); }
        });
        el.addEventListener("click", async (e) => {
          const renId = e.target.dataset?.gren;
          if (renId) {
            const current = state.groups.find((x) => String(x.id) === String(renId))?.name || "";
            const name = window.prompt("新的资产组名称", current)?.trim();
            if (!name || name === current) return;
            try { await api.patch(`/api/asset-groups/${renId}`, { name }); toast("资产组已更新"); await reload(); }
            catch (err) { toast(err.message, "error"); }
            return;
          }
          const id = e.target.dataset?.gdel;
          if (!id) return;
          if (!(await confirmDialog({ message: "删除该资产组？组内存在子组或资产时会被拒绝。", danger: true, confirmText: "删除" }))) return;
          try { await api.del(`/api/asset-groups/${id}`); toast("已删除"); await reload(); }
          catch (err) { toast(err.message, "error"); }
        });
        reload();
        void close;
      }
    });
  }

  async function openRelations(asset) {
    openModal({
      title: `资产关系 · ${asset.name}`,
      body: `<div id="rel-box">${loading()}</div>`,
      onMount: async (el, close) => {
        const box = el.querySelector("#rel-box");
        async function reload() {
          box.innerHTML = loading();
          try {
            const rels = await api.get(`/api/assets/relations/${asset.id}?direction=both`);
            const nameOf = (id) => state.items.find((x) => x.id === id)?.name || `#${id}`;
            box.innerHTML = `
              ${rels.length ? `<table class="table"><thead><tr><th>方向</th><th>关联资产</th><th>类型</th><th></th></tr></thead><tbody>
                ${rels.map((r) => `<tr>
                  <td>${r.from_asset_id === asset.id ? "出" : "入"}</td>
                  <td>${esc(nameOf(r.from_asset_id === asset.id ? r.to_asset_id : r.from_asset_id))}</td>
                  <td class="mono-sm">${esc(r.relation_type)}</td>
                  <td class="right">${canWrite ? `<button class="btn btn-sm btn-danger" data-rdel="${r.id}">删除</button>` : ""}</td>
                </tr>`).join("")}</tbody></table>` : empty("暂无关系")}
              ${canWrite ? `<div class="mt" style="display:flex;gap:8px;flex-wrap:wrap">
                <select class="select" id="rel-target" style="max-width:220px">
                  ${state.items.filter((x) => x.id !== asset.id).map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("")}
                </select>
                <select class="select" id="rel-type" style="max-width:200px">
                  <option value="depends_on">依赖 depends_on</option>
                  <option value="deployed_on">部署于 deployed_on</option>
                  <option value="connects_to">连接 connects_to</option>
                </select>
                <button class="btn btn-primary" id="rel-add">添加</button>
              </div>` : ""}`;
          } catch (err) {
            box.innerHTML = empty(`加载失败：${err.message}`);
          }
        }
        el.addEventListener("click", async (e) => {
          const rid = e.target.dataset?.rdel;
          if (rid) {
            try { await api.del(`/api/assets/relations/${rid}`); toast("关系已删除"); await reload(); }
            catch (err) { toast(err.message, "error"); }
            return;
          }
          if (e.target.id === "rel-add") {
            const target = el.querySelector("#rel-target").value;
            const type = el.querySelector("#rel-type").value;
            if (!target) return;
            try {
              await api.post("/api/assets/relations", { from_asset_id: asset.id, to_asset_id: Number(target), relation_type: type });
              toast("关系已添加");
              await reload();
            } catch (err) { toast(err.message, "error"); }
          }
        });
        await reload();
        void close;
      }
    });
  }

  // 事件绑定
  view.querySelector("#f-search").addEventListener("input", (e) => {
    state.search = e.target.value.trim();
    state.offset = 0;
    clearTimeout(view._t); view._t = setTimeout(load, 280);
  });
  view.querySelector("#f-ci").addEventListener("change", (e) => { state.ci_type = e.target.value; state.offset = 0; load(); });
  view.querySelector("#f-group").addEventListener("change", (e) => { state.group_id = e.target.value; state.offset = 0; load(); });
  view.querySelector("#btn-groups").addEventListener("click", openGroups);
  if (canWrite) view.querySelector("#btn-new").addEventListener("click", () => openAssetModal());

  view.querySelector("#list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const asset = state.items.find((a) => a.id === Number(btn.dataset.id));
    if (!asset) return;
    if (btn.dataset.act === "edit") openAssetModal(asset);
    if (btn.dataset.act === "versions") openVersions(asset);
    if (btn.dataset.act === "relations") openRelations(asset);
    if (btn.dataset.act === "del") {
      if (!(await confirmDialog({ message: `确认删除资产「${asset.name}」？这是软删除，会保留变更历史。`, danger: true, confirmText: "删除" }))) return;
      try { await api.del(`/api/assets/${asset.id}`); toast("资产已删除"); load(); }
      catch (err) { toast(err.message, "error"); }
    }
  });

  await loadGroups();
  await load();
  updatePager();
  function updatePager() {
    view.querySelector("#pager").innerHTML = `
      <button class="btn btn-sm" id="prev" ${state.offset === 0 ? "disabled" : ""}>上一页</button>
      <span>第 ${state.offset / state.limit + 1} 页</span>
      <button class="btn btn-sm" id="next" ${state.items.length < state.limit ? "disabled" : ""}>下一页</button>`;
    view.querySelector("#prev").onclick = () => { state.offset = Math.max(0, state.offset - state.limit); load().then(updatePager); };
    view.querySelector("#next").onclick = () => { state.offset += state.limit; load().then(updatePager); };
  }
  view._cleanup = () => clearTimeout(view._t);
}
