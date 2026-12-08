// 用户与角色：账号 CRUD、角色分配、RBAC 权限授予/撤销
import { api } from "../api.js";
import {
  confirmDialog, empty, esc, field, fmtTime, formChecked, formValue, loading, openModal, toast, withBusy
} from "../ui.js";

const OPERATIONS = [
  ["terminal", "终端登录"],
  ["bulk_command", "批量命令"],
  ["bulk_script", "批量脚本"],
  ["script_manage", "脚本管理"],
  ["schedule_manage", "定时任务"],
  ["asset_manage", "资产管理"],
  ["credential_manage", "凭证管理"],
  ["audit_view", "审计查看"],
  ["user_manage", "用户管理"],
  ["read_only_command", "只读命令"],
  ["config_change", "配置变更"],
  ["asset_view", "资产查看"],
  ["group_view", "资产组查看"],
  ["group_manage", "资产组管理"],
  ["script_view", "脚本查看"],
  ["rule_view", "规则查看"],
  ["schedule_view", "定时任务查看"],
  ["job_view", "作业查看"]
];
const OP_LABEL = Object.fromEntries(OPERATIONS);

export default async function render(view, ctx) {
  const canManage = ctx.can("user_manage");
  const state = { tab: "users", users: [], roles: [], groups: [] };

  view.innerHTML = `
    <div class="tabs">
      <div class="tab active" data-tab="users">用户</div>
      <div class="tab" data-tab="roles">角色与权限</div>
    </div>
    <div id="panel"></div>`;

  const panel = view.querySelector("#panel");

  async function ensureRoles() {
    if (!state.roles.length) {
      try { state.roles = await api.get("/api/roles"); } catch { state.roles = []; }
    }
    return state.roles;
  }

  async function ensureGroups() {
    if (!state.groups.length) {
      try { state.groups = await api.get("/api/asset-groups"); } catch { state.groups = []; }
    }
    return state.groups;
  }

  // ------------------------------------------------------------------
  // 用户
  // ------------------------------------------------------------------

  function usersPanel() {
    panel.innerHTML = `
      <div class="toolbar">
        <input class="input" style="max-width:240px" id="u-search" placeholder="搜索用户名 / 姓名 / 邮箱" />
        <button class="btn" id="u-refresh">刷新</button>
        <div class="spacer"></div>
        ${canManage ? `<button class="btn btn-primary" id="u-new">+ 新建用户</button>` : ""}
      </div>
      <div class="card"><div id="u-list">${loading()}</div></div>`;

    async function load() {
      const box = panel.querySelector("#u-list");
      if (!box) return; // 已切换到角色页：延迟触发的搜索不应再操作旧 DOM
      box.innerHTML = loading();
      const search = panel.querySelector("#u-search").value.trim();
      try {
        await ensureRoles();
        state.users = await api.get(`/api/users?limit=200${search ? `&search=${encodeURIComponent(search)}` : ""}`);
        if (!state.users.length) { box.innerHTML = empty("暂无用户"); return; }
        box.innerHTML = `<table class="table"><thead><tr>
            <th>#</th><th>用户名</th><th>姓名 / 邮箱</th><th>角色</th><th>状态</th>
            <th>最近登录</th><th class="right">操作</th>
          </tr></thead><tbody>${state.users.map((u) => `
            <tr>
              <td class="mono-sm">${u.id}</td>
              <td><b>${esc(u.username)}</b></td>
              <td class="mono-sm">${esc(u.full_name || "—")}<div class="sub">${esc(u.email || "")}</div></td>
              <td>${(u.roles || []).map((r) => `<span class="badge info">${esc(r.name)}</span>`).join(" ") || `<span class="faint">无角色</span>`}</td>
              <td>${u.is_active ? `<span class="badge ok">启用</span>` : `<span class="badge">停用</span>`}</td>
              <td class="mono-sm">${fmtTime(u.last_login_at)}</td>
              <td><div class="actions">
                ${canManage ? `<button class="btn btn-sm" data-act="roles" data-id="${u.id}">角色</button>
                <button class="btn btn-sm" data-act="edit" data-id="${u.id}">编辑</button>
                <button class="btn btn-sm btn-danger" data-act="del" data-id="${u.id}">删除</button>` : ""}
              </div></td>
            </tr>`).join("")}</tbody></table>`;
      } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
    }

    function openCreate() {
      const { el, close } = openModal({
        title: "新建用户",
        body: `
          ${field("用户名", "username", { required: true, hint: "3~64 字符，创建后不可修改" })}
          ${field("初始密码", "password", { type: "password", required: true, hint: "至少 8 位，且包含大小写/数字/符号中的 3 类，禁止常见弱口令" })}
          ${field("姓名", "full_name")}
          ${field("邮箱", "email", { type: "email" })}`,
        footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>创建</button>`
      });
      el.querySelector("[data-cancel]").onclick = close;
      const saveBtn = el.querySelector("[data-save]");
      saveBtn.onclick = withBusy(saveBtn, async () => {
        const body = {
          username: formValue(el, "username"),
          password: el.querySelector('[name="password"]').value,
          full_name: formValue(el, "full_name") || null,
          email: formValue(el, "email") || null
        };
        if (!body.username || !body.password) { toast("用户名与密码必填", "warn"); return; }
        try { await api.post("/api/users", body); toast("用户已创建"); close(); load(); }
        catch (err) { toast(err.message, "error"); }
      });
    }

    function openEdit(user) {
      const { el, close } = openModal({
        title: `编辑用户 · ${user.username}`,
        body: `
          ${field("姓名", "full_name", { value: user.full_name || "" })}
          ${field("邮箱", "email", { type: "email", value: user.email || "" })}
          <label class="check" style="margin-top:8px">
            <input type="checkbox" name="is_active" ${user.is_active ? "checked" : ""} /> 账号启用
          </label>`,
        footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>保存</button>`
      });
      el.querySelector("[data-cancel]").onclick = close;
      el.querySelector("[data-save]").onclick = async () => {
        const body = {
          full_name: formValue(el, "full_name") || null,
          email: formValue(el, "email") || null,
          is_active: formChecked(el, "is_active")
        };
        try { await api.patch(`/api/users/${user.id}`, body); toast("已保存"); close(); load(); }
        catch (err) { toast(err.message, "error"); }
      };
    }

    async function openRoles(user) {
      await ensureRoles();
      const assigned = new Set((user.roles || []).map((r) => r.id));
      const rows = state.roles.map((r) => `
        <label class="check" style="padding:6px 0">
          <input type="checkbox" name="role" value="${r.id}" ${assigned.has(r.id) ? "checked" : ""} />
          <span><b>${esc(r.name)}</b>${r.is_system ? ` <span class="badge">系统</span>` : ""}
            <span class="faint">${esc(r.description || "")}</span></span>
        </label>`).join("") || `<p class="muted">暂无可用角色</p>`;

      const { el, close } = openModal({
        title: `分配角色 · ${user.username}`,
        body: `<div style="max-height:320px;overflow:auto">${rows}</div>
          <p class="hint">super_admin 拥有全部操作权限；变更保存后立即生效。</p>`,
        footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>保存</button>`
      });
      el.querySelector("[data-cancel]").onclick = close;
      el.querySelector("[data-save]").onclick = async () => {
        const next = new Set([...el.querySelectorAll('[name="role"]:checked')].map((c) => Number(c.value)));
        const add = [...next].filter((id) => !assigned.has(id));
        const remove = [...assigned].filter((id) => !next.has(id));
        try {
          for (const roleId of add) await api.post(`/api/users/${user.id}/roles`, { role_id: roleId });
          for (const roleId of remove) await api.del(`/api/users/${user.id}/roles/${roleId}`);
          toast("角色已更新"); close(); load();
        } catch (err) { toast(err.message, "error"); }
      };
    }

    panel.querySelector("#u-search").addEventListener("input", () => { clearTimeout(panel._t); panel._t = setTimeout(load, 280); });
    panel.querySelector("#u-refresh").addEventListener("click", load);
    const newBtn = panel.querySelector("#u-new");
    if (newBtn) newBtn.addEventListener("click", openCreate);

    panel.querySelector("#u-list").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-act]");
      if (!btn) return;
      const user = state.users.find((u) => u.id === Number(btn.dataset.id));
      if (!user) return;
      if (btn.dataset.act === "edit") openEdit(user);
      if (btn.dataset.act === "roles") openRoles(user);
      if (btn.dataset.act === "del") {
        if (!(await confirmDialog({ message: `删除用户「${user.username}」？该操作为软删除。`, danger: true, confirmText: "删除" }))) return;
        try { await api.del(`/api/users/${user.id}`); toast("已删除"); load(); }
        catch (err) { toast(err.message, "error"); }
      }
    });

    load();
  }

  // ------------------------------------------------------------------
  // 角色与权限
  // ------------------------------------------------------------------

  function rolesPanel() {
    panel.innerHTML = `
      <div class="toolbar">
        <button class="btn" id="r-refresh">刷新</button>
        <div class="spacer"></div>
        ${canManage ? `<button class="btn btn-primary" id="r-new">+ 新建角色</button>` : ""}
      </div>
      <div class="card"><div id="r-list">${loading()}</div></div>`;

    async function load() {
      const box = panel.querySelector("#r-list");
      if (!box) return;
      box.innerHTML = loading();
      try {
        state.roles = await api.get("/api/roles");
        if (!state.roles.length) { box.innerHTML = empty("暂无角色"); return; }
        box.innerHTML = `<table class="table"><thead><tr>
            <th>#</th><th>角色名</th><th>描述</th><th>类型</th><th class="right">操作</th>
          </tr></thead><tbody>${state.roles.map((r) => `
            <tr>
              <td class="mono-sm">${r.id}</td>
              <td><b>${esc(r.name)}</b></td>
              <td class="faint">${esc(r.description || "—")}</td>
              <td>${r.is_system ? `<span class="badge">系统</span>` : `<span class="badge info">自定义</span>`}</td>
              <td><div class="actions">
                ${canManage ? `<button class="btn btn-sm" data-act="perms" data-id="${r.id}">权限</button>
                <button class="btn btn-sm" data-act="edit" data-id="${r.id}">编辑</button>
                ${r.is_system ? "" : `<button class="btn btn-sm btn-danger" data-act="del" data-id="${r.id}">删除</button>`}` : ""}
              </div></td>
            </tr>`).join("")}</tbody></table>`;
      } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
    }

    function openCreate() {
      const { el, close } = openModal({
        title: "新建角色",
        body: `${field("角色名", "name", { required: true, hint: "2~64 字符，建议英文小写 + 下划线" })}
          ${field("描述", "description")}`,
        footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>创建</button>`
      });
      el.querySelector("[data-cancel]").onclick = close;
      el.querySelector("[data-save]").onclick = async () => {
        const name = formValue(el, "name");
        if (!name) { toast("请填写角色名", "warn"); return; }
        try {
          await api.post("/api/roles", { name, description: formValue(el, "description") || null });
          toast("角色已创建"); close(); load();
        } catch (err) { toast(err.message, "error"); }
      };
    }

    function openEdit(role) {
      const { el, close } = openModal({
        title: `编辑角色 · ${role.name}`,
        body: `${field("描述", "description", { value: role.description || "" })}`,
        footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>保存</button>`
      });
      el.querySelector("[data-cancel]").onclick = close;
      el.querySelector("[data-save]").onclick = async () => {
        try {
          await api.patch(`/api/roles/${role.id}`, { description: formValue(el, "description") || null });
          toast("已保存"); close(); load();
        } catch (err) { toast(err.message, "error"); }
      };
    }

    async function openPermissions(role) {
      const groups = await ensureGroups();
      const { el, close } = openModal({
        title: `权限 · ${role.name}`,
        wide: true,
        body: `<div id="p-body">${loading()}</div>`,
        footer: `<button class="btn" data-cancel>关闭</button>`
      });
      el.querySelector("[data-cancel]").onclick = close;

      const groupOptions = [
        `<option value="">全部资产组</option>`,
        ...groups.map((g) => `<option value="${g.id}">${esc(g.name)}</option>`)
      ].join("");

      async function refresh() {
        const body = el.querySelector("#p-body");
        try {
          const perms = await api.get(`/api/roles/${role.id}/permissions`);
          const groupName = (id) => (id === null || id === undefined)
            ? "全部资产组"
            : (groups.find((g) => g.id === id)?.name || `#${id}`);
          body.innerHTML = `
            <div class="toolbar">
              <select class="select" style="max-width:200px" id="p-op">
                ${OPERATIONS.map(([v, l]) => `<option value="${v}">${esc(l)} · ${v}</option>`).join("")}
              </select>
              <select class="select" style="max-width:200px" id="p-group">${groupOptions}</select>
              <button class="btn btn-primary" id="p-grant">授予</button>
            </div>
            ${perms.length ? `<table class="table"><thead><tr>
                <th>操作</th><th>资产组</th><th class="right">操作</th></tr></thead>
              <tbody>${perms.map((p) => `
                <tr>
                  <td><b>${esc(OP_LABEL[p.operation_type] || p.operation_type)}</b>
                    <div class="sub mono-sm">${esc(p.operation_type)}</div></td>
                  <td>${esc(groupName(p.asset_group_id))}</td>
                  <td class="right"><button class="btn btn-sm btn-danger"
                    data-revoke="${esc(p.operation_type)}" data-group="${p.asset_group_id ?? ""}">撤销</button></td>
                </tr>`).join("")}</tbody></table>`
              : empty("该角色尚未授予任何权限")}`;

          body.querySelector("#p-grant").onclick = async () => {
            const op = body.querySelector("#p-op").value;
            const g = body.querySelector("#p-group").value;
            try {
              await api.post(`/api/roles/${role.id}/permissions`, {
                role_id: role.id,
                operation_type: op,
                asset_group_id: g ? Number(g) : null
              });
              toast("已授予"); refresh();
            } catch (err) { toast(err.message, "error"); }
          };

          body.querySelectorAll("[data-revoke]").forEach((btn) => {
            btn.onclick = async () => {
              if (!(await confirmDialog({ message: "撤销该权限？", danger: true, confirmText: "撤销" }))) return;
              const g = btn.dataset.group;
              const q = `operation_type=${encodeURIComponent(btn.dataset.revoke)}${g ? `&asset_group_id=${g}` : ""}`;
              try { await api.del(`/api/roles/${role.id}/permissions?${q}`); toast("已撤销"); refresh(); }
              catch (err) { toast(err.message, "error"); }
            };
          });
        } catch (err) { body.innerHTML = empty(`加载失败：${err.message}`); }
      }

      refresh();
    }

    panel.querySelector("#r-refresh").addEventListener("click", load);
    const newBtn = panel.querySelector("#r-new");
    if (newBtn) newBtn.addEventListener("click", openCreate);

    panel.querySelector("#r-list").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-act]");
      if (!btn) return;
      const role = state.roles.find((r) => r.id === Number(btn.dataset.id));
      if (!role) return;
      if (btn.dataset.act === "perms") openPermissions(role);
      if (btn.dataset.act === "edit") openEdit(role);
      if (btn.dataset.act === "del") {
        if (!(await confirmDialog({ message: `删除角色「${role.name}」？`, danger: true, confirmText: "删除" }))) return;
        try { await api.del(`/api/roles/${role.id}`); toast("已删除"); load(); }
        catch (err) { toast(err.message, "error"); }
      }
    });

    load();
  }

  function switchTab(tab) {
    state.tab = tab;
    clearTimeout(panel._t); // 取消旧标签页尚未执行的搜索防抖
    view.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tab));
    if (tab === "users") usersPanel();
    else rolesPanel();
  }

  view.querySelectorAll(".tab").forEach((t) => {
    t.addEventListener("click", () => switchTab(t.dataset.tab));
  });

  usersPanel();
}
