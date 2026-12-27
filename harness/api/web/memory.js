"use strict";

(() => {
  const path = "/ui/memory/documents";
  const dialog = $("memory-documents");
  const close = $("memory-document-close");
  const files = $("memory-document-name");
  const versions = $("memory-document-version");
  const editor = $("memory-document-content");
  const rendered = $("memory-document-rendered");
  const preview = $("memory-document-preview");
  const count = $("memory-document-count");
  const status = $("memory-document-status");
  const save = $("memory-document-save");
  const reset = $("memory-document-reset");
  const refresh = $("memory-document-refresh");
  const titles = {
    "SOUL.md": "人格与行为", "IDENTITY.md": "助手身份", "AGENTS.md": "协作规范",
    "USER.md": "用户画像", "MEMORY.md": "长期记忆", "TOOLS.md": "工具经验",
  };
  const sources = {
    template: "模板", edit: "手动编辑", external: "本地修改", dream: "自动整理",
    restore: "还原", reset: "恢复默认", forget: "遗忘",
  };
  let current = null;
  let previous = null;
  let busy = false;

  function dirty() {
    return current && !previous && editor.value !== current.content;
  }

  function canDiscard() {
    return !dirty() || window.confirm("放弃对 " + current.name + " 尚未保存的更改？");
  }

  function updateControls() {
    const size = new Blob([editor.value]).size;
    count.textContent = current ? (dirty() ? "未保存 · " : "") + (size / 1024).toFixed(1) + " / 64 KiB" : "";
    count.classList.toggle("oversize", size > 65536);
    files.disabled = busy || !files.options.length;
    versions.disabled = preview.disabled = busy || !current;
    refresh.disabled = close.disabled = busy;
    editor.readOnly = busy || !current || Boolean(previous);
    reset.disabled = busy || !current;
    reset.hidden = Boolean(previous);
    save.textContent = previous ? "还原此版本" : "保存文档";
    save.disabled = busy || !current || (!previous && (!dirty() || size > 65536));
  }

  function setPreview(active) {
    editor.hidden = active;
    rendered.hidden = !active;
    preview.setAttribute("aria-pressed", String(active));
    preview.textContent = active ? "查看源码" : "预览";
    if (active) renderMarkdown(rendered, editor.value);
    else rendered.replaceChildren();
  }

  function showDocument(doc) {
    // Match the textarea's newline normalization for files edited outside the app.
    current = { ...doc, content: doc.content.replace(/\r\n?/g, "\n") };
    files.value = doc.name;
    const shared = ["SOUL.md", "IDENTITY.md", "AGENTS.md"].includes(doc.name);
    const onDemand = doc.name === "TOOLS.md" || doc.name.startsWith("memory/");
    $("memory-document-hint").textContent = shared
      ? "启用记忆后，网页和飞书都会加载这份文档。仅由你维护，请勿写入私人信息。"
      : "开启记忆和个人跨会话记忆后，网页任务" + (onDemand ? "按需" : "限量") +
        "加载。自动整理会保留手动修改。飞书用户的个人文档单独保存。";
    versions.replaceChildren(...doc.versions.map(({ version, updated_at, source }) => {
      const date = new Date(updated_at).toLocaleString("zh-CN", { dateStyle: "short", timeStyle: "short" });
      const prefix = version === doc.version ? "当前 " : "";
      return new Option(prefix + "v" + version + " · " + (sources[source] || source) + " · " + date, version);
    }));
    showVersion(doc);
  }

  function showVersion(doc) {
    previous = doc.version === current.version ? null : doc.version;
    versions.value = doc.version;
    editor.value = doc.content;
    editor.scrollTop = 0;
    setPreview(false);
  }

  async function runAction(action, message = "") {
    if (busy) return;
    busy = true;
    updateControls();
    status.classList.remove("error");
    status.textContent = "请稍候…";
    try {
      await action();
      status.textContent = previous ? "正在查看历史版本，内容只读。" : message;
    } catch (error) {
      if (current) {
        files.value = current.name;
        versions.value = previous || current.version;
      }
      status.classList.add("error");
      if (error.status === 409) status.textContent = "文档已在其他位置更新。请先复制要保留的修改，再重新加载。";
      else if (error.status === 422 && /credentials/i.test(error.message)) {
        status.textContent = "文档中可能包含密码或密钥，请移除后重试。";
      } else status.textContent = error.message;
    } finally {
      busy = false;
      updateControls();
    }
  }

  function reload() {
    if (!canDiscard()) return;
    void runAction(async () => {
      const names = await api(path);
      const documents = element("optgroup");
      documents.label = "常用文档";
      const daily = element("optgroup");
      daily.label = "每日日记";
      for (const name of names) {
        if (name.startsWith("memory/")) daily.append(new Option(name, name));
        else documents.append(new Option(name + " · " + titles[name], name));
      }
      files.replaceChildren(documents);
      if (daily.children.length) files.append(daily);
      const name = names.includes(current?.name) ? current.name : names[0];
      showDocument(await api(path + "/" + name));
    });
  }

  function write(body, message) {
    void runAction(async () => {
      showDocument(await api(path + "/" + current.name, {
        method: "PUT", body: { expected_version: current.version, ...body },
      }));
    }, message);
  }

  $("open-memory-documents").addEventListener("click", () => {
    dialog.showModal();
    reload();
  });
  close.addEventListener("click", () => {
    if (canDiscard()) dialog.close();
  });
  dialog.addEventListener("cancel", (event) => {
    if (busy || !canDiscard()) event.preventDefault();
  });
  dialog.addEventListener("close", () => {
    current = previous = null;
    files.replaceChildren();
    versions.replaceChildren();
    $("memory-document-hint").textContent = editor.value = "";
    setPreview(false);
  });
  files.addEventListener("change", () => {
    if (!canDiscard()) { files.value = current.name; return; }
    void runAction(async () => showDocument(await api(path + "/" + files.value)));
  });
  versions.addEventListener("change", () => {
    if (!canDiscard()) { versions.value = current.version; return; }
    const version = Number(versions.value);
    void runAction(async () => showVersion(version === current.version ? current :
      await api(path + "/" + current.name + "?version=" + version)));
  });
  refresh.addEventListener("click", reload);
  editor.addEventListener("input", () => {
    status.textContent = "";
    updateControls();
  });
  preview.addEventListener("click", () => setPreview(rendered.hidden));
  reset.addEventListener("click", () => {
    if (window.confirm("将 " + current.name + " 恢复为默认模板？当前内容和未保存的修改会被替换。")) {
      write({ reset: true }, "已恢复默认模板。");
    }
  });
  save.addEventListener("click", () => {
    if (!previous) write({ content: editor.value }, "文档已保存。");
    else if (window.confirm("用第 " + previous + " 版替换 " + current.name + " 的当前内容？")) {
      write({ restore_version: previous }, "文档已还原。");
    }
  });
})();
