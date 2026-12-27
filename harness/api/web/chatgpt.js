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

  function button(label, action, css = "") {
    const node = element("button", label, css);
    node.type = "button";
    node.addEventListener("click", action);
    $("plan-actions").append(node);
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

  function render() {
    const plan = modelConfig.chatgpt;
    $("plan-card").hidden = !plan;
    if (!plan) return;
    const { profiles, selected, ready } = plan;
    const badge = $("plan-badge");
    badge.hidden = !selected;
    const active = profiles.find(p => p.id === selected?.id);
    badge.textContent = ready ? "使用中" : active?.limited ? "已达限额" : "需配置";
    $("plan-actions").replaceChildren();
    $("plan-choices").replaceChildren();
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
    if (selected && profile.id !== selected.id && active) badge.textContent = (ready ? "使用中 · " : "已选 · ") + active.label;
    const picker = choice("账号", "plan-account", profiles.map(p => [
      p.label + (!p.connected ? " · 已退出" : !p.granted ? " · 未授权" : ""), p.id,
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
      button("刷新模型", () => action(profile.id, "models"));
    } else {
      status(profile.connected ? "账号已登录，请重新授权使用套餐。" : "请重新登录或手动启用 API 供应商。");
    }
    button(profile.granted ? "重新授权" : "Continue with ChatGPT", () => signIn(profile.id),
      profile.granted ? "" : "plan-signin");
    if (profile.connected) button("退出登录", () => action(profile.id, "logout"));
    button("添加账号", () => signIn(null));
  }

  async function action(id, operation, model) {
    if (busy || pending) return;
    busy = true;
    focusId = id;
    const operations = {
      retry: ["/retry", "POST", "正在恢复…", "已允许重试。下次请求将由 OpenAI 核验可用额度。"],
      models: ["/models", "POST", "正在获取可用模型…", "已更新可用模型。"],
      activate: ["/activate", "PUT", "正在启用…", "已启用。新对话和后续消息将使用 ChatGPT 套餐。"],
      test: ["/test", "POST", "正在测试…", "模型已成功回复。"],
      logout: ["", "DELETE", "正在退出…", "已退出登录，保留账号标识以便下次连接。"],
    };
    const [suffix, method, loading, success] = operations[operation];
    $("plan-card").querySelectorAll("button,select").forEach(node => { node.disabled = true; });
    status(loading);
    let error, result;
    try {
      result = await api(account(id) + suffix, {method, body: model ? {model} : undefined, timeout: 65000});
    } catch (e) {
      error = e;
    }
    try {
      await loadModel();
      showProviderList();
      if (operation === "test" && $("plan-model")) {
        $("plan-model").value = model;
        $("plan-model").onchange?.();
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
    render();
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
        if (state.welcome && $("model-dialog").open) $("plan-welcome").showModal();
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

  return {render, cancel};
})();
