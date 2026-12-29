"use strict";

(() => {
  const byId = (id) => document.getElementById(id);
  const dialog = byId("tasks-dialog");
  const badge = byId("tasks-badge");
  let activeLogTask = null;
  let pollTimer = null;

  const states = {
    running: "运行中",
    completed: "已完成",
    failed: "失败",
    killed: "已终止",
  };

  function message(value = "") {
    const node = byId("tasks-message");
    if (!node) return;
    node.textContent = value;
    node.hidden = !value;
  }

  function view(name) {
    byId("tasks-list-view").hidden = name !== "list";
    byId("tasks-log-view").hidden = name !== "log";
    if (name !== "log") activeLogTask = null;
    message();
  }

  function button(text, handler) {
    const node = document.createElement("button");
    node.type = "button";
    node.textContent = text;
    node.addEventListener("click", () => void handler());
    return node;
  }

  function elapsed(start, end) {
    if (!start) return "—";
    const s = new Date(start).getTime();
    const e = end ? new Date(end).getTime() : Date.now();
    const sec = Math.max(0, Math.round((e - s) / 1000));
    if (sec < 60) return `${sec}s`;
    if (sec < 3600) return `${Math.floor(sec / 60)}m ${sec % 60}s`;
    return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`;
  }

  function updateBadge(items) {
    if (!badge) return;
    const count = items.filter((item) => item.status === "running").length;
    badge.textContent = String(count);
    badge.hidden = count === 0;
  }

  async function refreshLogs(task) {
    try {
      const data = await api("/v1/tasks/" + encodeURIComponent(task.id) + "/logs?tail=200");
      byId("tasks-log-title").textContent = `${task.id} · ${states[data.task.status] || data.task.status}`;
      byId("tasks-log-output").textContent = data.output || "(暂无日志输出)";
    } catch (error) {
      message(error.message);
    }
  }

  async function openLogs(task) {
    activeLogTask = task;
    view("log");
    await refreshLogs(task);
  }

  async function killTask(task) {
    if (!window.confirm(`终止后台任务 ${task.id}？`)) return;
    try {
      message();
      await api("/v1/tasks/" + encodeURIComponent(task.id) + "/kill", { method: "POST" });
      await refreshList();
      if (activeLogTask && activeLogTask.id === task.id) {
        await refreshLogs(task);
      }
    } catch (error) {
      message(error.message);
    }
  }

  async function refreshList() {
    if (typeof api !== "function") return;
    try {
      const items = await api("/v1/tasks?limit=100");
      updateBadge(items);
      if (!dialog || !dialog.open || byId("tasks-list-view").hidden) return;
      const list = byId("tasks-list");
      list.replaceChildren();
      if (!items.length) {
        list.append(element("p", "当前没有后台任务。"));
        return;
      }
      for (const item of items) {
        const card = element("article", undefined, "task-card");
        const heading = document.createElement("h3");
        const cmd = item.command.length > 96 ? item.command.slice(0, 96) + "…" : item.command;
        heading.textContent = cmd;
        const statusPill = element("span", states[item.status] || item.status,
          "task-pill" + (item.status === "running" ? " running" : ""));
        heading.append(statusPill);
        if (item.is_daemon) heading.append(element("span", "常驻", "task-pill"));
        card.append(heading);
        const meta = [
          `ID: ${item.id}`,
          item.pid ? `PID: ${item.pid}` : null,
          `耗时: ${elapsed(item.created_at, item.ended_at)}`,
          item.exit_code !== null && item.exit_code !== undefined ? `退出码: ${item.exit_code}` : null,
        ].filter(Boolean).join(" · ");
        card.append(element("p", meta));
        const actions = element("div", undefined, "task-card-actions");
        actions.append(button("查看日志", () => openLogs(item)));
        if (item.status === "running") {
          actions.append(button("终止", () => killTask(item)));
        }
        if (item.session_id) {
          actions.append(button("打开对话", () => {
            dialog.close();
            select("session/" + item.session_id);
          }));
        }
        card.append(actions);
        list.append(card);
      }
    } catch (error) {
      if (dialog && dialog.open) message(error.message);
    }
  }

  function startPolling() {
    if (pollTimer !== null) return;
    pollTimer = window.setInterval(() => {
      if (document.hidden) return;
      void refreshList();
      if (dialog && dialog.open && activeLogTask) {
        void refreshLogs(activeLogTask);
      }
    }, 3000);
  }

  const openButton = byId("open-tasks");
  if (!openButton || !dialog) return;
  openButton.addEventListener("click", () => {
    view("list");
    dialog.showModal();
    void refreshList();
  });
  byId("tasks-close").addEventListener("click", () => dialog.close());
  byId("tasks-refresh").addEventListener("click", () => void refreshList());
  byId("tasks-log-back").addEventListener("click", () => {
    view("list");
    void refreshList();
  });
  byId("tasks-log-refresh").addEventListener("click", () => {
    if (activeLogTask) void refreshLogs(activeLogTask);
  });
  dialog.addEventListener("close", () => {
    activeLogTask = null;
  });
  window.addEventListener("load", () => {
    window.setTimeout(() => void refreshList(), 800);
    startPolling();
  });
})();
