"use strict";

(() => {
  const byId = (id) => document.getElementById(id);
  const dialog = byId("schedule-dialog");
  let editing = null;
  let originalTiming = null;
  let originalDelivery = null;

  function message(value = "") {
    byId("schedule-message").textContent = value;
    byId("schedule-message").hidden = !value;
  }
  function view(name) {
    for (const part of ["list", "form", "history"]) byId("schedule-" + part + (part === "form" ? "" : "-view")).hidden = part !== name;
    message();
  }
  function date(value, zone) {
    if (!value) return "—";
    try { return new Intl.DateTimeFormat("zh-CN", { timeZone: zone, dateStyle: "medium", timeStyle: "short" }).format(new Date(value)); }
    catch { return value; }
  }
  function localDate(value, zone) {
    const parts = new Intl.DateTimeFormat("en-CA", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(new Date(value));
    const obj = Object.fromEntries(parts.map((part) => [part.type, part.value]));
    return `${obj.year}-${obj.month}-${obj.day}T${obj.hour}:${obj.minute}`;
  }
  function describe(item) {
    if (item.schedule_type === "cron") {
      const [minute, hour, day, month, weekday] = item.schedule_value.split(" ");
      if (/^\d+$/.test(minute) && /^\d+$/.test(hour) && month === "*") {
        const time = hour.padStart(2, "0") + ":" + minute.padStart(2, "0");
        if (day === "*" && weekday === "*") return "每天 " + time;
        if (day === "*" && weekday === "1-5") return "工作日 " + time;
        if (day === "*" && /^[0-7]$/.test(weekday)) return "每周" + "日一二三四五六日"[Number(weekday)] + " " + time;
        if (/^\d+$/.test(day) && weekday === "*") return "每月 " + day + " 日 " + time;
      }
      return "Cron " + item.schedule_value;
    }
    if (item.schedule_type === "interval") return "每隔 " + item.schedule_value;
    return "执行一次";
  }
  const states = { active: "已启用", paused: "已暂停", completed: "已完成", expired: "已过期", deleted: "已删除" };
  const runStates = { queued: "排队中", running: "运行中", paused: "已暂停", awaiting_approval: "等待审批", completed: "成功", failed: "失败", cancelled: "已取消" };
  const deliveryStates = { pending: "等待发送", retrying: "发送失败，等待重试", blocked: "无法发送", delivered: "已发送" };
  function button(text, handler) {
    const node = document.createElement("button");
    node.type = "button";
    node.textContent = text;
    node.addEventListener("click", () => void handler());
    return node;
  }
  async function operation(item, action) {
    try {
      message();
      const path = "/v1/schedules/" + encodeURIComponent(item.id);
      await api(path + (action === "delete" ? "" : "/" + action), { method: action === "delete" ? "DELETE" : "POST" });
      await refreshList();
    } catch (error) { message(error.message); }
  }
  async function refreshList() {
    try {
      const items = await api("/v1/schedules");
      const list = byId("schedule-list");
      list.replaceChildren();
      if (!items.length) { list.append(element("p", "还没有定时任务。")); return; }
      for (const item of items) {
        const card = element("article", undefined, "schedule-card");
        card.append(element("h3", item.name + " · " + (states[item.status] || item.status)));
        card.append(element("p", describe(item) + " · " + item.timezone));
        card.append(element("p", item.delivery_channel === "feishu" ? "发送到飞书 · " + item.delivery_recipient : "保存到网页对话"));
        card.append(element("p", "下次执行  " + date(item.next_run_at, item.timezone)));
        const last = item.latest_execution;
        card.append(element("p", "上次执行  " + (last ? date(last.triggered_at, item.timezone) + " · " + (runStates[last.run_status] || (last.status === "skipped" ? "已跳过" : last.status)) : "暂无")));
        if (last?.delivery_status) card.append(element("p", "飞书投递  " + (deliveryStates[last.delivery_status] || last.delivery_status) + (last.delivery_error ? " · " + last.delivery_error : "")));
        const actions = element("div", undefined, "schedule-card-actions");
        actions.append(button("立即执行", () => operation(item, "run")), button("查看记录", () => history(item)), button("编辑", () => edit(item)));
        if (item.status === "active") actions.append(button("暂停", () => operation(item, "pause")));
        if (item.status === "paused") actions.append(button("恢复", () => operation(item, "resume")));
        actions.append(button("删除", () => { if (window.confirm("删除这个定时任务？已生成的运行记录会保留。")) return operation(item, "delete"); }));
        card.append(actions);
        list.append(card);
      }
    } catch (error) { message(error.message); }
  }
  async function history(item) {
    view("history");
    byId("schedule-history-title").textContent = item.name + " · 执行记录";
    const list = byId("schedule-history-list");
    list.replaceChildren();
    try {
      const rows = await api("/v1/schedules/" + encodeURIComponent(item.id) + "/history");
      if (!rows.length) list.append(element("p", "暂无执行记录。"));
      for (const row of rows) {
        const card = element("article", undefined, "schedule-card");
        const label = row.trigger_type === "manual" ? "手动执行" : row.trigger_type === "catchup" ? "补执行" : "定时执行";
        card.append(element("h3", date(row.triggered_at, item.timezone) + " · " + label));
        card.append(element("p", row.run_status ? (runStates[row.run_status] || row.run_status) : (row.reason || "已跳过")));
        if (row.delivery_status) card.append(element("p", "飞书投递  " + (deliveryStates[row.delivery_status] || row.delivery_status) + (row.delivery_error ? " · " + row.delivery_error : "")));
        if (row.output) card.append(element("p", row.output.slice(0, 300)));
        if (row.run_id) card.append(button("打开对话", () => { dialog.close(); select("session/" + item.session_id); }));
        list.append(card);
      }
    } catch (error) { message(error.message); }
  }
  function updateKinds() {
    const kind = byId("schedule-kind").value;
    for (const node of document.querySelectorAll("[data-schedule-kinds]")) node.hidden = !node.dataset.scheduleKinds.split(" ").includes(kind);
    byId("schedule-preview").textContent = "";
  }
  function timing() {
    const kind = byId("schedule-kind").value;
    const zone = byId("schedule-zone").value.trim();
    const [hours, minutes] = byId("schedule-time").value.split(":");
    const result = { timezone: zone };
    if (["daily", "weekly", "monthly"].includes(kind)) {
      if (hours === undefined || minutes === undefined) throw new Error("请选择执行时间。");
      const day = kind === "monthly" ? byId("schedule-day").value : "*";
      const weekday = kind === "weekly" ? byId("schedule-weekday").value : "*";
      result.cron = `${Number(minutes)} ${Number(hours)} ${day} * ${weekday}`;
    } else if (kind === "interval") result.every = byId("schedule-duration").value.trim();
    else if (kind === "delay") result.in = byId("schedule-duration").value.trim();
    else if (kind === "once") result.local_at = byId("schedule-at").value;
    else result.cron = byId("schedule-cron").value.trim();
    return result;
  }
  function delivery() {
    const channel = byId("schedule-delivery").value;
    return channel === "feishu" ? { delivery_channel: channel, delivery_recipient: byId("schedule-recipient").value } : { delivery_channel: channel };
  }
  function updateDelivery() {
    const enabled = byId("schedule-delivery").value === "feishu";
    byId("schedule-recipient-field").hidden = !enabled;
    byId("schedule-recipient").required = enabled;
  }
  function fields({ forPreview = false } = {}) {
    const time = timing();
    if (forPreview) return time;
    const result = { name: byId("schedule-name").value.trim(), task: byId("schedule-task").value.trim(),
      approval_mode: byId("schedule-approval").value, worker_id: byId("schedule-worker").value.trim() || null,
      max_runs: byId("schedule-max").value ? Number(byId("schedule-max").value) : null };
    if (!editing || JSON.stringify(time) !== originalTiming) Object.assign(result, time);
    const destination = delivery();
    if (!editing || JSON.stringify(destination) !== originalDelivery) Object.assign(result, destination);
    return result;
  }
  async function edit(item = null) {
    editing = item;
    byId("schedule-form").reset();
    let config = null;
    try { config = await api("/v1/settings/feishu"); } catch { /* Feishu can be configured later. */ }
    const recipients = byId("schedule-recipient");
    recipients.replaceChildren(new Option("请选择接收人", ""));
    for (const id of config?.allowed_open_ids || []) recipients.add(new Option(id, id));
    if (item?.delivery_recipient && !(config?.allowed_open_ids || []).includes(item.delivery_recipient)) {
      recipients.add(new Option(item.delivery_recipient + "（不在允许名单中）", item.delivery_recipient));
    }
    recipients.value = item?.delivery_recipient || (config?.allowed_open_ids?.length === 1 ? config.allowed_open_ids[0] : "");
    byId("schedule-feishu-hint").textContent = !config?.app_id ? "请先在设置中配置飞书和允许的用户。" :
      !config.enabled ? "飞书已停用，结果会在重新启用后发送。" : "接收人来自飞书设置中的允许名单。";
    byId("schedule-form-title").textContent = item ? "编辑定时任务" : "新建定时任务";
    if (item) {
      byId("schedule-name").value = item.name;
      byId("schedule-task").value = item.task;
      byId("schedule-zone").value = item.timezone;
      byId("schedule-approval").value = item.approval_mode;
      byId("schedule-worker").value = item.worker_id || "";
      byId("schedule-max").value = item.max_runs ?? "";
      byId("schedule-delivery").value = item.delivery_channel || "web";
      if (item.schedule_type === "cron") { byId("schedule-kind").value = "cron"; byId("schedule-cron").value = item.schedule_value; }
      else if (item.schedule_type === "interval") { byId("schedule-kind").value = "interval"; byId("schedule-duration").value = item.schedule_value; }
      else { byId("schedule-kind").value = "once"; byId("schedule-at").value = localDate(item.schedule_value, item.timezone); }
    }
    updateKinds();
    updateDelivery();
    originalTiming = item ? JSON.stringify(timing()) : null;
    originalDelivery = item ? JSON.stringify(delivery()) : null;
    view("form");
    byId("schedule-name").focus();
  }
  byId("open-schedules").addEventListener("click", () => { sidebar(false); view("list"); dialog.showModal(); void refreshList(); });
  byId("schedule-close").addEventListener("click", () => dialog.close());
  byId("schedule-new").addEventListener("click", () => void edit());
  byId("schedule-form-back").addEventListener("click", () => { view("list"); void refreshList(); });
  byId("schedule-history-back").addEventListener("click", () => { view("list"); void refreshList(); });
  byId("schedule-kind").addEventListener("change", updateKinds);
  byId("schedule-delivery").addEventListener("change", updateDelivery);
  byId("schedule-preview-button").addEventListener("click", async () => {
    try {
      message();
      const result = await api("/v1/schedules/preview", { method: "POST", body: fields({ forPreview: true }) });
      byId("schedule-preview").textContent = "未来执行时间（" + result.timezone + "）\n" + result.times.map((time) => date(time, result.timezone)).join("\n");
    } catch (error) { message(error.message); }
  });
  byId("schedule-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      message();
      const path = "/v1/schedules" + (editing ? "/" + encodeURIComponent(editing.id) : "");
      await api(path, { method: editing ? "PATCH" : "POST", body: fields() });
      view("list");
      await refreshList();
    } catch (error) { message(error.message); }
  });
})();
