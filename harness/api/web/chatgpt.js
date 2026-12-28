"use strict";

// The browser only sees a short-lived local login ticket and public profile fields.
const chatgptPanel = (() => {
  const base = "/ui/chatgpt";
  let pending = null;
  let focusId = null;
  let busy = false;

  function status(message = "", error = false) {
    const line = $("plan-status");
    line.hidden = !message;
    line.textContent = message;
    line.classList.toggle("plan-error", error);
  }

  function button(label, action, css = "", container = "plan-actions") {
    const node = element("button", label, css);
    node.type = "button";
    node.addEventListener("click", action);
    $(container).append(node);
    return node;
  }

  function choice(label, id, options, value) {
    const field = element("label", label);
    const select = element("select");
    select.id = id;
    for (const [name, key] of options) select.add(new Option(name, key));
    if (options.some(([, key]) => key === value)) select.value = value;
    field.append(select);
    $("plan-choices").append(field);
    return select;
  }

  function account(id) {
    return base + "/accounts/" + encodeURIComponent(id);
  }

  function showFeishu(plan, profile) {
    const panel = $("plan-feishu");
    const {app_id, open_ids, binding} = plan.feishu;
    const linked = binding?.id === profile.id;
    if (!linked && (!profile.granted || !open_ids.length || !profile.models.length || profile.limited)) return;
    panel.hidden = false;
    const heading = element("summary", linked ? "本人飞书私聊 · 已绑定" : "本人飞书私聊");
    const info = linked
      ? "默认套餐模型 " + binding.model + "。在飞书发送 /model chatgpt 切换，/model default 切回 API。"
      : "仅绑定自己的 Open ID。绑定后，在飞书私聊发送 /model chatgpt 才会使用套餐。";
    panel.append(heading, element("p", info));
    const row = element("div", undefined, "plan-binding");
    const select = element("select");
    select.id = "plan-feishu-owner";
    select.setAttribute("aria-label", "本人飞书 Open ID");
    if (open_ids.length > 1) select.add(new Option("选择本人的 Open ID", ""));
    for (const id of open_ids) select.add(new Option(id, id));
    if (linked) select.value = binding.open_id;
    const bind = element("button", linked ? "更新绑定" : "绑定本人飞书");
    bind.type = "button";
    bind.onclick = () => {
      const model = $("plan-model")?.value;
      if (!select.value || !model) return status("请选择本人 Open ID 和套餐模型。", true);
      const replace = binding ? "这将替换之前的绑定。" : "";
      if (!confirm("确认 " + select.value + " 是你本人的飞书账号，并允许此私聊使用 " +
          profile.label + " 的 ChatGPT 套餐？" + replace)) return;
      void action(profile.id, "bind", model, {app_id, open_id: select.value});
    };
    row.append(select);
    if (profile.granted && !profile.limited && profile.models.length) row.append(bind);
    if (linked) {
      const remove = element("button", "解除绑定");
      remove.type = "button";
      remove.onclick = () => action(profile.id, "unbind");
      row.append(remove);
    }
    panel.append(row);
  }

  function open() {
    $("plan-account-settings").open = false;
    $("plan-feishu").open = false;
    render();
    $("plan-card").showModal();
    $("plan-card").querySelector(".provider-body").scrollTop = 0;
  }

  function render() {
    const plan = modelConfig.chatgpt;
    if (!plan) return;
    const { profiles, selected } = plan;
    $("plan-actions").replaceChildren();
    $("plan-choices").replaceChildren();
    $("plan-account-actions").replaceChildren();
    $("plan-account-settings").hidden = true;
    $("plan-feishu").replaceChildren();
    $("plan-feishu").hidden = true;
    status();
    if (pending) {
      button("取消登录", cancel);
      status("请在浏览器中完成 ChatGPT 授权。");
      if (pending.url) {
        const link = element("a", "打开登录页 ↗", "plan-link");
        link.href = pending.url;
        link.target = "_blank";
        link.rel = "noreferrer";
        $("plan-actions").append(link);
      }
      return;
    }
    if (!profiles.length) {
      button("Continue with ChatGPT", () => signIn(null), "plan-signin");
      return;
    }
    const profile = profiles.find(p => p.id === (focusId || selected?.id)) || profiles[0];
    const picker = choice("账号", "plan-account", profiles.map(p => [
      p.label + (!p.connected ? " · 已退出" : !p.granted ? " · 未授权" :
        selected?.id === p.id && plan.ready ? " · 使用中" : ""), p.id,
    ]), profile.id);
    picker.onchange = () => {
      focusId = picker.value;
      const next = profiles.find(p => p.id === focusId);
      if (next.granted && !next.limited) void action(next.id, "models");
      else render();
    };
    if (profile.limited) {
      status("ChatGPT 套餐或应用已达限额。请先在「管理用量」中检查，再手动恢复请求。", true);
      button("恢复请求", () => action(profile.id, "retry"));
    } else if (profile.granted) {
      const model = choice("模型", "plan-model", profile.models.map(m => [m.display_name, m.slug]),
        selected?.id === profile.id ? selected.model : null);
      if (profile.models.length) {
        const activate = button("启用套餐", () => action(profile.id, "activate", model.value), "primary");
        model.onchange = () => {
          const active = selected?.id === profile.id && selected.model === model.value;
          activate.disabled = active;
          activate.textContent = active ? "已启用" : "启用套餐";
          status();
        };
        model.onchange();
        button("测试（消耗额度）", () => action(profile.id, "test", model.value));
      } else {
        model.disabled = true;
        status("暂无可用模型，请刷新列表。");
      }
      button("刷新模型", () => action(profile.id, "models", model.value));
    } else {
      status(profile.connected ? "账号已登录，请重新授权使用套餐。" : "请重新登录或手动启用 API 供应商。");
    }
    $("plan-account-settings").hidden = false;
    if (!profile.granted) button("Continue with ChatGPT", () => signIn(profile.id), "plan-signin");
    button("添加账号", () => signIn(null), "", "plan-account-actions");
    if (profile.granted) button("重新授权", () => signIn(profile.id), "", "plan-account-actions");
    if (profile.connected) button("退出登录", () => action(profile.id, "logout"), "danger", "plan-account-actions");
    if (plan.feishu) showFeishu(plan, profile);
  }

  async function action(id, operation, model, extra = {}) {
    if (busy || pending) return;
    busy = true;
    focusId = id;
    const operations = {
      bind: ["/feishu", "PUT", "正在绑定…", "已绑定。发送 /model list 查看飞书可用模型。"],
      unbind: ["/feishu", "DELETE", "正在解除绑定…", "已解除绑定。原套餐会话可发送 /model default 切回 API。"],
      retry: ["/retry", "POST", "正在恢复…", "已允许重试。下次请求将由 OpenAI 核验可用额度。"],
      models: ["/models", "POST", "正在获取可用模型…", "已更新可用模型。"],
      activate: ["/activate", "PUT", "正在启用…", "已启用。本机网页和命令行的新任务将使用 ChatGPT 套餐。"],
      test: ["/test", "POST", "正在测试…", "模型已成功回复。"],
      logout: ["", "DELETE", "正在退出…", "已退出登录，保留账号标识以便下次连接。"],
    };
    const [suffix, method, loading, success] = operations[operation];
    $("plan-card").querySelectorAll(".provider-body button,select").forEach(node => { node.disabled = true; });
    status(loading);
    let error, result;
    try {
      const body = model && operation !== "models" ? {model, ...extra} : undefined;
      result = await api(account(id) + suffix, {method, body, timeout: 65000});
    } catch (e) {
      error = e;
    }
    try {
      await loadModel();
      showProviderList();
      const picker = $("plan-model");
      if (["test", "bind", "models"].includes(operation) && picker && [...picker.options].some(o => o.value === model)) {
        picker.value = model;
        picker.onchange?.();
      }
      if (error) status(error.message, true);
      else if (result.revoked === false) status("已在本机退出。请前往 ChatGPT 设置确认撤销授权。", true);
      else status(success);
    } catch (e) {
      render();
      status(e.message, true);
    } finally {
      busy = false;
    }
  }

  function cancel() {
    const login = pending;
    pending = null;
    focusId = null;
    if (!login) return;
    if (login.id) void api(base + "/login/" + login.id, {method: "DELETE"}).catch(() => {});
    if (login.popup && !login.popup.closed) login.popup.close();
    if ($("plan-card").open) render();
  }

  async function signIn(profile) {
    if (busy || pending) return;
    const popup = window.open("about:blank", "_blank");
    if (popup) popup.opener = null;
    const login = pending = {popup};
    render();
    try {
      const result = await api(base + "/login", {method: "POST", body: {profile}});
      if (pending !== login) {
        await api(base + "/login/" + result.id, {method: "DELETE"});
        return;
      }
      Object.assign(login, result);
      render();
      if (popup && !popup.closed) popup.location.replace(login.url);
      while (pending === login) {
        await new Promise(resolve => setTimeout(resolve, 1000));
        if (pending !== login) return;
        const state = await api(base + "/login/" + login.id);
        if (pending !== login) return;
        if (state.status === "waiting") continue;
        if (state.status !== "complete") throw new Error(state.error || "登录已中止。");
        pending = null;
        focusId = state.profile;
        if (popup && !popup.closed) popup.close();
        if (state.welcome && $("plan-card").open) $("plan-welcome").showModal();
        if (state.granted) await action(state.profile, "models");
        else {
          await loadModel();
          showProviderList();
        }
        return;
      }
    } catch (error) {
      if (pending && pending !== login) return;
      cancel();
      render();
      status(error.message, true);
    }
  }

  return {open, render, cancel};
})();
