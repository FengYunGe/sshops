// 凭证管理：列表 / 新建（密码或私钥）/ 更新密钥 / 删除
import { api } from "../api.js";
import { confirmDialog, empty, esc, field, fmtTime, formValue, loading, openModal, toast, withBusy } from "../ui.js";

export default async function render(view, ctx) {
  const canManage = ctx.can("credential_manage");
  const state = { search: "", items: [] };

  view.innerHTML = `
    <div class="warn-banner">凭证使用 AES-256-GCM 加密存储；列表与详情永远不返回明文。更新密钥会使旧密文立即失效。</div>
    <div class="toolbar">
      <input class="input" style="max-width:260px" id="f-search" placeholder="搜索凭证名称 / 用户名" />
      <div class="spacer"></div>
      ${canManage ? `<button class="btn btn-primary" id="btn-new">+ 新建凭证</button>` : ""}
    </div>
    <div class="card"><div id="list">${loading()}</div></div>`;

  async function load() {
    const box = view.querySelector("#list");
    box.innerHTML = loading();
    try {
      const list = await api.get(`/api/credentials?limit=200${state.search ? `&search=${encodeURIComponent(state.search)}` : ""}`);
      state.items = list;
      if (!list.length) { box.innerHTML = empty("还没有凭证"); return; }
      box.innerHTML = `<table class="table"><thead><tr>
          <th>名称</th><th>类型</th><th>用户名</th><th>描述</th><th>创建时间</th><th class="right">操作</th>
        </tr></thead><tbody>${list.map((c) => `
          <tr>
            <td><b>${esc(c.name)}</b></td>
            <td>${c.type === "ssh_private_key" ? `<span class="badge info">SSH 私钥</span>` : `<span class="badge">SSH 密码</span>`}</td>
            <td class="mono-sm">${esc(c.username)}</td>
            <td class="muted">${esc(c.description || "—")}</td>
            <td class="mono-sm">${fmtTime(c.created_at)}</td>
            <td><div class="actions">
              ${canManage ? `<button class="btn btn-sm" data-act="rotate" data-id="${c.id}">更新密钥</button>
              <button class="btn btn-sm btn-danger" data-act="del" data-id="${c.id}">删除</button>` : ""}
            </div></td>
          </tr>`).join("")}</tbody></table>`;
    } catch (err) { box.innerHTML = empty(`加载失败：${err.message}`); }
  }

  function createForm() {
    return `
      ${field("名称", "name", { required: true, placeholder: "如：生产 Linux 通用账号" })}
      ${field("类型", "type", { options: [
        { value: "ssh_password", label: "SSH 用户名 + 密码" },
        { value: "ssh_private_key", label: "SSH 用户名 + 私钥" }
      ] })}
      ${field("用户名", "username", { required: true })}
      <div id="secret-password">${field("密码", "password", { type: "password", required: true })}</div>
      <div id="secret-key" style="display:none">
        <div class="field"><label>私钥内容（PEM / OpenSSH）</label>
          <textarea class="textarea" name="private_key" placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"></textarea></div>
        ${field("私钥口令（可选）", "passphrase", { type: "password" })}
      </div>
      ${field("描述", "description")}
      <p class="faint" style="font-size:12px">提交后立即使用主密钥加密；服务端不会记录明文。</p>`;
  }

  function openCreate() {
    const { el, close } = openModal({
      title: "新建凭证",
      body: createForm(),
      wide: true,
      footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>创建</button>`
    });
    el.querySelector('[name="type"]').addEventListener("change", (e) => {
      const key = e.target.value === "ssh_private_key";
      el.querySelector("#secret-password").style.display = key ? "none" : "";
      el.querySelector("#secret-key").style.display = key ? "" : "none";
    });
    el.querySelector("[data-cancel]").onclick = close;
    const saveBtn = el.querySelector("[data-save]");
    saveBtn.onclick = withBusy(saveBtn, async () => {
      const type = formValue(el, "type");
      const body = {
        name: formValue(el, "name"),
        type,
        username: formValue(el, "username"),
        description: formValue(el, "description") || null
      };
      if (type === "ssh_password") body.password = formValue(el, "password");
      else {
        body.private_key = el.querySelector('[name="private_key"]').value.trim();
        const pp = formValue(el, "passphrase");
        if (pp) body.passphrase = pp;
      }
      try {
        await api.post("/api/credentials", body);
        toast("凭证已加密保存"); close(); load();
      } catch (err) { toast(err.message, "error"); }
    });
  }

  function openRotate(cred) {
    const isKey = cred.type === "ssh_private_key";
    const { el, close } = openModal({
      title: `更新密钥 · ${cred.name}`,
      body: isKey
        ? `<div class="field"><label>新私钥内容</label><textarea class="textarea" name="secret"></textarea></div>
           ${field("私钥口令（可选）", "passphrase", { type: "password" })}`
        : `${field("新密码", "secret", { type: "password", required: true })}`,
      footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-save>更新</button>`
    });
    el.querySelector("[data-cancel]").onclick = close;
    el.querySelector("[data-save]").onclick = async () => {
      const secret = el.querySelector('[name="secret"]').value;
      if (!secret) { toast("请输入新密钥内容", "warn"); return; }
      const body = isKey ? { private_key: secret } : { password: secret };
      const pp = formValue(el, "passphrase");
      if (pp) body.passphrase = pp;
      try {
        await api.patch(`/api/credentials/${cred.id}`, body);
        toast("密钥已重新加密"); close();
      } catch (err) { toast(err.message, "error"); }
    };
  }

  view.querySelector("#f-search").addEventListener("input", (e) => {
    state.search = e.target.value.trim();
    clearTimeout(view._t); view._t = setTimeout(load, 280);
  });
  if (canManage) view.querySelector("#btn-new").addEventListener("click", openCreate);

  view.querySelector("#list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    const cred = state.items.find((c) => c.id === Number(btn.dataset.id));
    if (!cred) return;
    if (btn.dataset.act === "rotate") openRotate(cred);
    if (btn.dataset.act === "del") {
      if (!(await confirmDialog({ message: `删除凭证「${cred.name}」？仍被资产引用时会被拒绝。`, danger: true, confirmText: "删除" }))) return;
      try { await api.del(`/api/credentials/${cred.id}`); toast("已删除"); load(); }
      catch (err) { toast(err.message, "error"); }
    }
  });

  await load();
  view._cleanup = () => clearTimeout(view._t);
}
