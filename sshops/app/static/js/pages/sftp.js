// 文件管理：SFTP 浏览 / 上传 / 下载 / 新建目录 / 删除 / 重命名
import { api } from "../api.js";
import { confirmDialog, empty, esc, fmtBytes, fmtTime, loading, openModal, toast } from "../ui.js";

export default async function render(view, ctx) {
  const state = { assets: [], assetId: null, path: "/", entries: [] };

  view.innerHTML = `
    <div class="warn-banner">文件操作仅支持 SSH 资产；所有操作按资产权限校验并写入审计日志。下载上限 20MB，上传上限 10MB。</div>
    <div class="toolbar">
      <select class="select" style="max-width:260px" id="asset"><option value="">选择资产…</option></select>
      <button class="btn" id="up" disabled>↑ 上级</button>
      <button class="btn" id="refresh" disabled>刷新</button>
      <div class="spacer"></div>
      <button class="btn" id="mkdir" disabled>+ 新建目录</button>
      <label class="btn" id="upload-label" style="display:none">
        上传文件<input type="file" id="upload" style="display:none" />
      </label>
    </div>
    <div class="card">
      <div class="card-head">
        <div class="path mono-sm" id="path">/</div>
        <span class="hint" id="count"></span>
      </div>
      <div id="list">${empty("请选择资产")}</div>
    </div>`;

  try {
    state.assets = await api.get("/api/assets?limit=200");
    view.querySelector("#asset").innerHTML = `<option value="">选择资产…</option>` +
      state.assets.map((a) => `<option value="${a.id}">${esc(a.name)} · ${esc(a.hostname || a.ip || "")}</option>`).join("");
  } catch (err) { toast(err.message, "error"); }

  function setEnabled(on) {
    ["up", "refresh", "mkdir"].forEach((id) => { view.querySelector(`#${id}`).disabled = !on; });
    view.querySelector("#upload-label").style.display = on ? "" : "none";
  }

  async function loadDir(path) {
    if (!state.assetId) return;
    const box = view.querySelector("#list");
    box.innerHTML = loading();
    try {
      const items = await api.get(`/api/sftp/${state.assetId}/list?path=${encodeURIComponent(path)}`);
      state.entries = items;
      state.path = path;
      view.querySelector("#path").textContent = path;
      view.querySelector("#count").textContent = `${items.length} 项`;
      box.innerHTML = items.length ? `
        <table class="table"><thead><tr>
          <th>名称</th><th>大小</th><th>修改时间</th><th class="right">操作</th></tr></thead>
          <tbody>${items.map((f, i) => `
            <tr class="file-row ${f.is_dir ? "dir" : ""}" data-i="${i}">
              <td><span class="name">${f.is_dir ? "▸ 📁" : "📄"} ${esc(f.name)}</span></td>
              <td class="mono-sm">${f.is_dir ? "—" : fmtBytes(f.size)}</td>
              <td class="mono-sm">${f.mtime ? fmtTime(f.mtime * 1000) : "—"}</td>
              <td><div class="actions">
                ${f.is_dir ? "" : `<button class="btn btn-sm" data-dl="${i}">下载</button>`}
                <button class="btn btn-sm" data-rn="${i}">重命名</button>
                <button class="btn btn-sm btn-danger" data-del="${i}">删除</button>
              </div></td>
            </tr>`).join("")}</tbody></table>`
        : empty("目录为空");
    } catch (err) {
      box.innerHTML = empty(`读取失败：${err.message}`);
    }
  }

  view.querySelector("#asset").addEventListener("change", async (e) => {
    state.assetId = e.target.value ? Number(e.target.value) : null;
    setEnabled(Boolean(state.assetId));
    if (state.assetId) await loadDir("/");
    else view.querySelector("#list").innerHTML = empty("请选择资产");
  });

  view.querySelector("#up").addEventListener("click", () => {
    if (state.path === "/") return;
    const parts = state.path.split("/").filter(Boolean);
    parts.pop();
    loadDir("/" + parts.join("/"));
  });
  view.querySelector("#refresh").addEventListener("click", () => loadDir(state.path));

  view.querySelector("#mkdir").addEventListener("click", () => {
    const { el, close } = openModal({
      title: "新建目录",
      body: `<div class="field"><label>目录名</label><input class="input" name="name" placeholder="logs" /></div>`,
      footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-ok>创建</button>`
    });
    el.querySelector("[data-cancel]").onclick = close;
    el.querySelector("[data-ok]").onclick = async () => {
      const name = el.querySelector('[name="name"]').value.trim();
      if (!name) return;
      try {
        await api.post(`/api/sftp/${state.assetId}/mkdir`, { path: join(state.path, name) });
        toast("目录已创建"); close(); loadDir(state.path);
      } catch (err) { toast(err.message, "error"); }
    };
  });

  view.querySelector("#upload").addEventListener("change", async (e) => {
    const input = e.target;
    const file = input.files?.[0];
    if (!file) return;
    if (file.size > 10 * 1024 * 1024) { toast("文件超过 10MB 上限", "warn"); input.value = ""; return; }
    if (input.dataset.busy) return;
    input.dataset.busy = "1";
    input.disabled = true;
    try {
      await api.upload(`/api/sftp/${state.assetId}/upload?path=${encodeURIComponent(join(state.path, file.name))}`, file);
      toast(`已上传 ${file.name}`);
      loadDir(state.path);
    } catch (err) { toast(err.message, "error"); }
    finally {
      input.dataset.busy = "";
      input.disabled = false;
      input.value = "";
    }
  });

  view.querySelector("#list").addEventListener("click", async (e) => {
    const tr = e.target.closest(".file-row");
    const entry = tr ? state.entries[Number(tr.dataset.i)] : null;
    if (!entry) return;

    if (e.target.closest("[data-dl]")) {
      try {
        const res = await api.download(`/api/sftp/${state.assetId}/download?path=${encodeURIComponent(entry.path)}`);
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url; a.download = entry.name; a.click();
        // 立即 revoke 在部分浏览器会中断下载，延迟回收更稳妥
        setTimeout(() => URL.revokeObjectURL(url), 10_000);
        toast("下载已开始");
      } catch (err) { toast(err.message, "error"); }
      return;
    }

    if (e.target.closest("[data-rn]")) {
      const { el, close } = openModal({
        title: `重命名 · ${entry.name}`,
        body: `<div class="field"><label>新名称</label><input class="input" name="name" value="${esc(entry.name)}" /></div>`,
        footer: `<button class="btn" data-cancel>取消</button><button class="btn btn-primary" data-ok>确定</button>`
      });
      el.querySelector("[data-cancel]").onclick = close;
      el.querySelector("[data-ok]").onclick = async () => {
        const name = el.querySelector('[name="name"]').value.trim();
        if (!name || name === entry.name) { close(); return; }
        try {
          await api.post(`/api/sftp/${state.assetId}/rename`, { from: entry.path, to: join(state.path, name) });
          toast("已重命名"); close(); loadDir(state.path);
        } catch (err) { toast(err.message, "error"); }
      };
      return;
    }

    if (e.target.closest("[data-del]")) {
      if (!(await confirmDialog({ message: `确认删除「${entry.name}」？目录会被递归删除。`, danger: true, confirmText: "删除" }))) return;
      try { await api.post(`/api/sftp/${state.assetId}/delete`, { path: entry.path }); toast("已删除"); loadDir(state.path); }
      catch (err) { toast(err.message, "error"); }
      return;
    }

    if (entry.is_dir) loadDir(entry.path);
  });

  function join(base, name) {
    return `${base === "/" ? "" : base}/${name}`.replace(/\/+/g, "/");
  }
}
