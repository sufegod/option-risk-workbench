"use strict";

// 复用工作台请求与选择器。管理窗口只在打开或用户操作时请求服务。
async function managementRequest(path, body, method = "POST") {
  try {
    return await api("/api/" + path, {
      method, cache: "no-store",
      headers: { "X-Workbench-Action": "manage", "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body)
    });
  } catch (err) {
    if (err.message === "Not Found") throw new Error("当前后端尚未加载管理功能，请使用新版工作台。");
    throw err;
  }
}

function feedback(id, text, error = false) {
  $(id).dataset.tone = error ? "error" : "normal";
  message(id, text);
}

function setupModelManagement() {
  const dialog = $("model-admin"), form = $("model-connection"), selection = $("model-selection");
  const keyInput = $("model-key"), source = $("model-source"), endpoint = $("model-endpoint");
  const chosen = new Set();
  const capabilityNames = {
    text:"文本生成", json_mode:"JSON 输出", planning:"工具规划", report:"报告解读",
    thinking:"深度思考", reasoning_control:"调节档位", vision:"图片理解", tools:"原生工具", streaming:"流式响应"
  };
  const flags = {supported:"支持", unsupported:"不支持", verified:"实测通过", unknown:"待确认"};
  const tests = {passed:"通过", failed:"失败", pending:"待测试"};
  const receipts = {verified:"已确认生效", accepted:"参数已接受，实际档位未确认",
    unsupported:"指定档位不可用", mismatch:"回执档位不一致", default:"使用服务端默认", untested:"待确认"};
  let registry = [], session = null, requestNumber = 0, busy = false;
  const levels = model => model.efforts.map(e => efforts[e] || e).join(" / ");

  function recognize() {
    const key = keyInput.value.trim();
    // 规则来自本机，所有输入事件仅在当前页面匹配。通用前缀不预选任何一个服务。
    const matches = registry.flatMap(p => p.prefixes.filter(s => key.startsWith(s))
      .map(s => [s.length, p.kind]));
    const max = Math.max(0, ...matches.map(([n]) => n));
    const ids = key.startsWith("sk-ant-") ? [] : matches.filter(([n]) => n === max).map(([,id]) => id);
    source.value = ids.length === 1 ? ids[0] : "";
    $("source-field").hidden = !key || ids.length === 1;
    $("change-source").hidden = !key || !$("source-field").hidden;
    updateSource();
  }

  function updateSource() {
    const key = keyInput.value.trim(), provider = registry.find(p => p.kind === source.value);
    const custom = provider?.kind === "custom";
    $("model-endpoint-field").hidden = $("connection-name-field").hidden = !custom;
    endpoint.required = custom;
    let domain = "";
    try {
      const url = new URL(custom ? endpoint.value.trim() : provider?.endpoint);
      if (url.protocol === "https:" && !url.username && !url.password &&
          !url.search && !url.hash && (key.length < 8 || !url.host.includes(key.toLowerCase()))) domain = url.host;
    } catch {}
    const manual = $("manual-connection").open && $("manual-model").value.trim();
    $("discover-models").disabled = busy || !key || !provider || !domain;
    $("discover-models").textContent = manual ? "解析指定型号" : "解析模型";
    $("connection-hint").textContent = !key ? "在本地识别密钥来源，同步后加密保存在本机。" :
      key.startsWith("sk-ant-") && !provider ? "尚未接入 Claude 原生协议。请核实密钥来源。" :
      !provider ? "请确认来源。若通过第三方平台接入，请选择其他兼容服务。" :
      !domain ? "请填写有效的公网 HTTPS 基地址。" :
      provider.name + " · " + (manual ? "测试时" : "解析和测试时") + "密钥仅发送至 " + domain;
  }

  function details(model, provider) {
    const box = node("details", null, "model-details");
    const summary = node("summary", model.name);
    summary.title = model.id + " · 展开详情";
    if (model.checks?.state === "stale") summary.append(" · 需重新测试");
    const body = node("div", null, "model-spec");
    body.append(node("code", model.id));
    body.append(node("p", [provider.name, provider.domain, provider.protocol === "openai-chat-v1" ?
      "OpenAI 兼容协议" : provider.protocol].filter(Boolean).join(" · ")));
    const preferred = model.preferred_effort || model.default_effort;
    body.append(node("p", "推理档位　" + levels(model) + (preferred === "default"
      ? "　默认由服务端决定" : "　默认选用 " + efforts[preferred])));
    if (model.context_length || model.max_output_tokens) {
      const length = n => n ? n.toLocaleString() + " tokens" : "待确认";
      body.append(node("p", "上下文 " + length(model.context_length) +
        "　最大输出 " + length(model.max_output_tokens)));
    }
    const grid = node("dl");
    for (const [key,name] of Object.entries(capabilityNames)) {
      const cap = model.capabilities?.[key] || {};
      const value = node("dd", flags[cap.status || model[key]] || "待确认");
      value.dataset.state = cap.status || "unknown";
      grid.append(node("dt",name),value,node("dd",cap.source === "待确认" ? "" : cap.source || "","hint"));
    }
    body.append(grid);
    if (model.checks?.planning) {
      body.append(node("p", "工具规划 " + tests[model.checks.planning] + "　报告解读 " + tests[model.checks.report]));
      body.append(node("p", "测试档位 " + (efforts[model.checks.effort] || "默认") + " · " +
        (receipts[model.effort_status] || "待确认")));
      if (model.checks.actual_model) body.append(node("p", "回执型号 " + model.checks.actual_model));
    }
    if (model.state === "unbound") body.append(node("p","请在本账户绑定密钥并完成测试。"));
    else if (model.checks?.state === "stale" || model.state === "stale") {
      body.append(node("p","密钥、服务或型号已发生变化，请重新测试后同步。"));
    }
    body.append(node("small", model.tested_at ?
      "最近通过测试 " + new Date(model.tested_at).toLocaleString("zh-CN") : "暂无双项通过记录"));
    box.append(summary, body);
    return box;
  }

  const panes = {accounts:"connection-setup", preferences:"admin-preferences", transfer:"admin-transfer"};
  const sourceLabels = {managed:"本机托管", legacy:"历史配置", import:"导入配置"};
  const modelStates = {legacy:"历史配置", stale:"待复测", unbound:"待绑定", disabled:"已停用", ready:"可用"};
  let overview = null, pendingImport = null, pendingAction = null;

  function showPane(name) {
    for (const [key,id] of Object.entries(panes)) {
      $(id).hidden = key !== name;
      $("admin-tab-" + key).setAttribute("aria-pressed", String(key === name));
    }
    $("admin-tabs").hidden = !overview?.managed || !name;
    $("use-synced").hidden = true;
    feedback("model-feedback", "");
    dialog.scrollTop = 0;
  }

  function notify(text, error = false) {
    feedback("model-feedback", text, error);
    dialog.scrollTop = 0;
  }

  function command(action, label, call) {
    const button = node("button", label, "manage-link");
    button.type = "button";
    button.dataset.action = action;
    button.addEventListener("click", call);
    return button;
  }

  function confirmAction(title, subject, note, label, callback, field = "", danger = false) {
    const input = $("action-input");
    const key = field === "key";
    $("action-title").textContent = title;
    $("action-subject").textContent = subject;
    $("action-note").textContent = note;
    $("action-label").textContent = key ? "新 API Key" : "账户名称";
    $("action-field").hidden = !field;
    $("action-manual").hidden = !key;
    $("action-model-id").value = "";
    input.value = "";
    input.type = key ? "password" : "text";
    input.autocomplete = key ? "new-password" : "off";
    input.maxLength = key ? 4096 : 48;
    input.required = !!field;
    input.value = field === "name" ? subject : "";
    input.setCustomValidity("");
    $("action-confirm").textContent = label;
    $("action-confirm").classList.toggle("danger", danger);
    pendingAction = callback;
    $("model-action").showModal();
    if (field) {
      input.focus();
      input.select();
    } else $("action-cancel").focus();
  }

  function accountControls(account) {
    const {name, provider, enabled, bound, domain} = account;
    const controls = node("div", null, "account-controls");
    controls.hidden = true;
    const action = enabled ? "停用" : "启用";
    const replace = bound ? "更换密钥" : "绑定密钥";
    const sourceLabel = sourceLabels[account.source] || "本机账户";
    controls.append(node("small", sourceLabel + " · " + (bound ? "已绑定密钥" : "尚未绑定可用密钥") +
      (!enabled ? "，请先启用账户再操作密钥" : "")));
    controls.append(
      command("rename", "改名", () =>
        confirmAction("修改账户名称", name, "仅更新显示名称，已归档的任务与报告保持原样。", "保存",
          value => manage({action:"rename", provider, name:value}, "已更新账户名称。"), "name")),
      command("replace_key", replace, () =>
        confirmAction(replace, name + " · " + domain,
          "请核对域名。新密钥只发送到该账户绑定的服务。所选型号测试通过并同步后生效，其余型号需重新测试。",
          "解析型号", (key, id) =>
            discover({provider, api_key:key, replace_key:true, ...(id && {model_id:id})}), "key")),
      command("enable_account", action + "账户", () =>
        confirmAction(action + "账户", name, enabled ?
          "该账户下的所有型号将从分析设置中隐藏。保留密钥与型号，之后可以重新启用。" :
          "该账户下已启用且满足验证要求的型号将重新出现在分析设置中。",
          "确认" + action, () => manage({action:"enable_account", provider, enabled:!enabled}, "已" + action + "账户。"))),
      command("delete_account", "删除账户", () =>
        confirmAction("删除账户", name,
          "将从本机移除该账户、绑定的密钥和全部 " + account.models.length +
          " 款型号，历史任务与报告保留。此操作不能撤销。", "确认删除",
          () => manage({action:"delete_account",provider}, "已删除账户。"), "", true))
    );
    controls.querySelector('[data-action="replace_key"]').disabled = !enabled;
    return controls;
  }

  function modelControls(account, item, fixed) {
    const {provider} = account, model = item.id;
    const controls = node("div", null, "model-controls");
    const available = item.state === "ready" || item.state === "legacy";
    if (available) {
      const effort = node("select", null, "preferred-effort");
      effort.setAttribute("aria-label", item.name + " 默认推理档位");
      for (const id of item.efforts) effort.add(new Option(efforts[id] || id, id));
      effort.value = item.preferred_effort || item.default_effort;
      const label = node("label","默认档位");
      label.append(effort);
      const save = command("set_effort","保存档位", () =>
        manage({action:"set_effort", provider, model, effort:effort.value}, "已保存该型号的默认档位。"));
      const setDefault = command("set_default", fixed ? "已设为默认" : "设为默认", () =>
        manage({action:"set_default", provider, model, effort:effort.value}, "已设为默认模型，并启用固定启动偏好。"));
      const updated = () => {
        const same = effort.value === (item.preferred_effort || item.default_effort);
        save.disabled = same;
        setDefault.disabled = fixed && same && overview.preferences.mode === "fixed";
        setDefault.textContent = setDefault.disabled ? "已设为默认" : "设为默认";
      };
      effort.addEventListener("change", updated);
      updated();
      controls.append(label, save, setDefault);
    }
    if (account.bound && account.enabled && item.enabled) {
      controls.append(command("retest", "重新测试", () =>
        discover({provider, model_id:model}, model)));
    }
    const action = item.enabled ? "停用" : "启用";
    const subject = account.name + " · " + item.name;
    controls.append(
      command("enable_model", action, () =>
        confirmAction(action + "型号", subject, item.enabled ?
          "分析设置将隐藏此型号，保留测试记录。之后可以重新启用。" :
          "启用后，只有账户可用且满足验证要求的型号才会出现在分析设置中。",
          "确认" + action, () => manage({action:"enable_model", provider, model, enabled:!item.enabled},
            "已" + action + "型号。"))),
      command("remove_model", "移除", () =>
        confirmAction("移除型号", subject, "将从当前账户中移除此型号及对应的测试记录。历史任务与报告保留。",
          "确认移除", () => manage({action:"remove_model", provider, model}, "已移除型号。"), "", true))
    );
    return controls;
  }

  function installedModels() {
    const list = $("installed-models"), managed = overview?.managed;
    const catalog = managed ? overview.accounts : modelOptions;
    const expanded = new Map([...list.children].map(row => [row.dataset.provider, {
      menu: row.querySelector(".account-manage")?.getAttribute("aria-expanded") === "true",
      models: [...row.querySelectorAll("details[open]")].map(box => box.dataset.model)
    }]));
    list.replaceChildren();
    $("account-count").textContent = catalog.length ? catalog.length + " 个账户 · " +
      catalog.reduce((n,a) => n + a.models.length, 0) + " 款模型" : "";
    if (!catalog.length) list.append(node("p", "尚未接入模型。", "hint"));
    for (const account of catalog) {
      const id = account.provider;
      const row = node("div", null, "installed-provider");
      row.dataset.provider = id;
      const header = node("div", null, "account-heading");
      const title = node("div", null, "installed-name");
      title.append(node("strong", account.name), node("small", account.domain));
      header.append(title);
      const state = expanded.get(id);
      const names = node("div", null, "installed-list");
      if (!managed || (account.enabled && account.bound)) {
        const add = command("discover", "选择接入型号", () => {
          const manual = $("manual-connection").open && $("manual-model").value.trim();
          discover({provider:id, ...(manual && {model_id:manual})});
        });
        add.setAttribute("aria-label", account.name + " 选择接入型号");
        header.append(add);
      }
      row.append(header);
      if (managed) {
        if (!account.enabled || !account.bound) {
          title.append(node("small", !account.enabled ? "账户已停用" : "待绑定密钥", "account-warning"));
        }
        const controls = accountControls(account);
        const expand = command("account", "管理账户", () => {
          controls.hidden = !controls.hidden;
          expand.setAttribute("aria-expanded", String(!controls.hidden));
        });
        expand.classList.add("account-manage");
        controls.hidden = !(state?.menu || !account.bound);
        expand.setAttribute("aria-expanded", String(!controls.hidden));
        header.append(expand);
        row.append(controls);
      }
      for (const model of account.models) {
        const box = details(model, account);
        box.dataset.model = model.id;
        box.open = state?.models.includes(model.id) || false;
        if (managed) {
          const summary = box.querySelector("summary");
          const fixed = overview.preferences.fixed?.provider === id && overview.preferences.fixed?.model === model.id;
          const title = node("span", model.name, "model-name");
          summary.replaceChildren(title);
          if (fixed) summary.append(node("small", "默认", "default-tag"));
          const effort = model.preferred_effort || model.default_effort;
          summary.append(node("small", efforts[effort] || effort, "model-level"));
          const status = node("small", modelStates[model.state] || "待确认", "model-status");
          status.dataset.state = model.state;
          summary.append(status);
          const spec = box.querySelector(".model-spec");
          if (model.state === "legacy") spec.append(node("small", "历史配置，未完成新版双项验证。"));
          spec.prepend(modelControls(account, model, fixed));
        }
        names.append(box);
      }
      row.append(names);
      list.append(row);
    }
  }

  function renderPreferences() {
    if (!overview?.managed) return;
    const {mode, fixed, last} = overview.preferences;
    $("preference-mode").value = mode;
    const values = $("preference-values");
    values.replaceChildren();
    for (const [label, choice] of [["指定默认",fixed], ["上次使用",last]]) {
      const account = overview.accounts.find(a => a.provider === choice?.provider);
      const model = account?.models.find(m => m.id === choice?.model);
      const text = !choice ? "尚未设置" : !model ? "该型号已移除" :
        [account.name, model.name, efforts[choice.reasoning_effort],
          ["ready","legacy"].includes(model.state) ? "" : modelStates[model.state]].filter(Boolean).join(" · ");
      values.append(node("dt", label), node("dd", text));
    }
    if (overview.warning) values.append(node("dt","提示"), node("dd",overview.warning,"account-warning"));
  }

  function resetImport() {
    pendingImport = null;
    $("import-review").hidden = true;
    $("preview-import").disabled = !$("model-import-file").files.length;
    $("import-accounts").replaceChildren();
  }

  // 只有修改所选型号的默认档位或指定新的默认模型时才主动更新当前选择。
  function refresh(directory, choice = workbenchChoice()) {
    overview = directory.overview;
    applyModelCatalog(directory.catalog, choice, overview.warning);
    installedModels();
    renderPreferences();
    $("admin-tabs").hidden = !overview.managed || !!session;
  }

  async function change(request, prompt, done) {
    if (busy) return;
    $("model-admin-close").disabled = true;
    $("use-synced").hidden = true;
    setBusy(true);
    feedback("model-feedback", prompt);
    try {
      const result = await request();
      await done(result);
    } catch (err) {
      notify(err.message, true);
    } finally {
      $("model-admin-close").disabled = false;
      setBusy(false);
    }
  }

  function manage(body, success) {
    const choice = workbenchChoice();
    return change(() => managementRequest("model-admin/manage", {revision:overview.revision, ...body}),
      "正在保存设置…", async next => {
        let prefer = choice;
        if (body.action === "set_default") prefer = next.preferences.fixed;
        if (body.action === "set_effort" && choice?.provider === body.provider && choice.model === body.model) {
          prefer = {...choice, reasoning_effort:body.effort};
        }
        refresh({overview:next, catalog:await api("/api/models", {cache:"no-store"})}, prefer);
        notify(success + (next.warning || ""));
      });
  }

  function exportSettings() {
    return change(() => managementRequest("model-admin/export", undefined, "GET"), "正在导出…", data => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type:"application/json"}));
      const a = node("a");
      a.href = url;
      a.download = "模型配置_" + new Date().toISOString().slice(0,10) + ".json";
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      notify("已生成脱敏配置，不包含密钥或测试回执。");
    });
  }

  function previewImport() {
    const file = $("model-import-file").files[0];
    if (!file) return;
    resetImport();
    const revision = overview.revision;
    return change(async () => {
      let config;
      try { config = JSON.parse((await file.text()).replace(/^\uFEFF/, "")); }
      catch { throw new Error("无法读取 JSON，请选择本工作台导出的模型配置。"); }
      const next = await managementRequest("model-admin/import", {revision, config, confirm:false});
      pendingImport = {revision, config};
      return next;
    }, "正在检查文件…", data => {
      for (const account of data.accounts) {
        const row = node("div", null, "import-row");
        row.append(node("strong",account.name), node("small",account.domain),node("code", account.models.join(" · ")));
        $("import-accounts").append(row);
      }
      $("import-review").hidden = !data.accounts.length;
      notify("待导入 " + data.accounts.length + " 个账户，请核对预览。");
    });
  }

  function confirmImport() {
    if (!pendingImport) return;
    return change(() => managementRequest("model-admin/import", {...pendingImport, confirm:true}),
      "正在导入…", async next => {
        $("model-import-file").value = "";
        resetImport();
        refresh({overview:next, catalog:await api("/api/models", {cache:"no-store"})});
        showPane("accounts");
        notify("已导入。请检查新增账户，在“管理账户”中绑定密钥并测试需要的型号。");
      });
  }

  function discard(id) {
    if (id) managementRequest("model-admin/discard", {session_id:id}).catch(() => {});
  }

  function returnToSetup() {
    requestNumber++;
    discard(session?.session_id);
    session = null;
    chosen.clear();
    form.reset();
    $("manual-connection").open = false;
    $("model-filter").value = "";
    $("confirm-updates").checked = false;
    $("discovered-models").replaceChildren();
    $("model-import-file").value = "";
    resetImport();
    selection.hidden = true;
    showPane("accounts");
    installedModels();
    renderPreferences();
    recognize();
    setBusy(false);
  }

  function updateActions() {
    const selected = session?.models.filter(row => chosen.has(row.id)) || [];
    const pending = selected.filter(row => row.status !== "passed");
    const updates = selected.filter(row => row.installed);
    $("selection-count").textContent = "已选 " + selected.length + " 个" + (pending.length ?
      " · 预计最多 " + (pending.length * 2) + " 次生成请求" : selected.length ? " · 可同步" : "");
    $("test-cost").textContent = pending.length ?
      "工具规划与报告解读各一次，仅发送模拟数据，可能产生费用。每次输出上限 " +
      (session?.kind === "kimi" && pending.some(m=>m.id.startsWith("kimi-k3")) ? "16,000" : "2,048") +
      " tokens。" : selected.length ? "同步无需再次调用模型。" : "勾选后会显示预计请求次数。";
    $("test-models").disabled = busy || !pending.length;
    $("test-models").textContent = pending.some(m => m.retry_default) ? "用默认档位重试" : "测试所选模型";
    const confirm = !!session?.replaceKey || !!updates.length;
    $("confirm-updates-field").hidden = !confirm;
    $("confirm-updates-hint").textContent = session?.replaceKey ?
      "确认使用新密钥。未勾选的原有型号将暂停使用，直到重新测试通过。" :
      "确认更新已选现有型号的能力、档位和测试记录";
    $("sync-models").disabled = busy || !selected.length || pending.length > 0 ||
      (confirm && !$("confirm-updates").checked);
  }

  function setBusy(value) {
    busy = value;
    for (const id of ["admin-tabs", ...Object.values(panes)]) $(id).inert = busy;
    for (const el of selection.querySelectorAll("#back-connection, input[type=checkbox]")) el.disabled = busy;
    updateSource();
    updateActions();
  }

  async function discover(payload, retest) {
    if (busy) return;
    const manual = payload.model_id;
    const ticket = ++requestNumber;
    setBusy(true);
    $("use-synced").hidden = true;
    notify(manual ? "正在解析指定型号…" : "正在读取模型目录…");
    try {
      const result = await managementRequest("model-admin/discover", payload);
      if (ticket !== requestNumber) {
        discard(result.session_id);
        return;
      }
      session = {...result, replaceKey:!!payload.replace_key};
      if (retest && session.models.some(row => row.id === retest)) chosen.add(retest);
      keyInput.value = "";
      $("discovery-summary").textContent = [result.name, result.domain, result.models.length + " 个型号",
        manual ? "手动指定，尚未验证" : "获取目录用时 " + result.latency_ms + " ms"].filter(Boolean).join(" · ");
      showPane(null);
      selection.hidden = false;
      $("model-filter").hidden = result.models.length < 6;
      renderRows();
      feedback("model-feedback", retest ? "已选中要复测的型号。请核对后开始测试。" :
        session.replaceKey ? "请选择仍需使用的型号。只有两项测试都通过并确认同步后，新密钥才会生效。" :
        "勾选后测试，点击型号查看能力来源。只有两项均通过才可同步。");
    } catch (err) {
      if (ticket === requestNumber) {
        notify(err.message, true);
        if (!payload.replace_key && err.message.includes("模型 ID")) $("manual-connection").open = true;
      }
    } finally {
      if (ticket === requestNumber) {
        setBusy(false);
        if (session) $("back-connection").focus();
      }
    }
  }

  function capabilityRow(model) {
    const row = node("div", null, "capability-grid");
    const label = node("div", null, "model-pick"), box = node("input"), caption = node("div");
    box.type = "checkbox";
    box.value = model.id;
    box.setAttribute("aria-label", "选择 " + model.name);
    box.checked = chosen.has(model.id);
    box.disabled = busy;
    box.addEventListener("change", () => {
      if (box.checked) chosen.add(model.id);
      else chosen.delete(model.id);
      $("confirm-updates").checked = false;
      updateActions();
    });
    caption.append(details(model, session));
    if (model.name !== model.id) caption.append(node("code", model.id));
    if (model.installed) caption.append(node("small","已接入"));
    label.append(box, caption);
    const thinking = node("div");
    thinking.append(node("span", "推理档位", "mobile-label"), levels(model),
      node("small", model.default_effort === "default" ? "默认不传档位" : "默认 " + efforts[model.default_effort]));
    const summary = node("div");
    const caps = Object.entries(capabilityNames).filter(([k]) =>
      ["supported","verified"].includes(model.capabilities?.[k]?.status)).map(([,name]) => name);
    summary.append(node("span","能力","mobile-label"), caps.slice(0,3).join("、") || "待确认");
    if (caps.length > 3) summary.append(node("small","共 " + caps.length + " 项"));
    const result = node("div", null, "probe-result");
    const status = {untested:"未测试", testing:"测试中…", passed:"双项通过", failed:"未通过"};
    result.dataset.state = model.status;
    const elapsed = Number.isFinite(model.latency_ms) ? " · " + model.latency_ms + " ms" : "";
    result.append(node("span", "兼容性测试", "mobile-label"), status[model.status] + elapsed);
    if (model.status === "failed") result.append(node("small", model.message));
    if (model.status === "passed") result.append(node("small", receipts[model.effort_status]));
    row.append(label, thinking, summary, result);
    return row;
  }

  function renderRows() {
    if (!session) return;
    const filter = $("model-filter").value.trim().toLowerCase();
    const list = $("discovered-models");
    const rows = session.models.filter(m => (m.name + " " + m.id).toLowerCase().includes(filter));
    list.replaceChildren(...rows.map(capabilityRow));
    if (!rows.length) list.append(node("p", "没有匹配的型号。", "hint"));
  }

  async function testSelected() {
    const current = session;
    const pending = current.models.filter(m => chosen.has(m.id) && m.status !== "passed");
    setBusy(true);
    for (const [index, model] of pending.entries()) {
      model.status = "testing";
      feedback("model-feedback", "正在测试 " + (index + 1) + " / " + pending.length + " · " + model.name);
      renderRows();
      try {
        const payload = {session_id:current.session_id, model:model.id};
        if (model.retry_default) payload.use_default = true;
        const result = await managementRequest("model-admin/probe", payload);
        Object.assign(model, result);
      } catch (err) {
        Object.assign(model, {status:"failed", message:err.message, latency_ms:null});
      }
      if (session !== current) return;
    }
    setBusy(false);
    renderRows();
    const failed = pending.some(model => model.status === "failed");
    feedback("model-feedback", failed ? "部分型号未通过。可重试，或取消勾选失败项后同步。"
      : "所选型号已通过工具规划和模拟报告解读测试。", failed);
  }

  function syncSelected() {
    const ids = session.models.filter(m => chosen.has(m.id)).map(m => m.id);
    const payload = {session_id:session.session_id, models:ids};
    if ($("confirm-updates").checked) payload.confirm_updates = true;
    return change(() => managementRequest("model-admin/sync", payload), "正在同步至工作台…", async result => {
      const replacing = session.replaceKey;
      session = null;
      returnToSetup();
      const next = await managementRequest("model-admin/overview", undefined, "GET");
      const current = workbenchChoice();
      const selected = result.catalog.find(account => account.provider === result.provider);
      const preferred = selected?.models.find(item => result.added.includes(item.id));
      const choice = preferred && !replacing ? {provider:selected.provider, model:preferred.id} : current;
      refresh({overview:next, catalog:result.catalog}, choice);
      const now = !replacing && preferred ? "本次选择 " + result.name + " · " + preferred.name + "。" : "";
      notify((replacing ? "已更新密钥。" : "") + "已新增 " + result.added.length + " 个，更新 " +
        (result.updated?.length || 0) + " 个。" + now + (next.warning || ""));
      $("use-synced").hidden = !modelOptions.length;
    });
  }

  $("open-model-admin").addEventListener("click", async () => {
    await initialCatalog;
    returnToSetup();
    dialog.showModal();
    const ticket = requestNumber;
    setBusy(true);
    try {
      const [rules, current] = await Promise.all([
        managementRequest("model-admin/providers", undefined, "GET"), loadModelDirectory()
      ]);
      if (ticket !== requestNumber || !dialog.open) return;
      registry = rules;
      // 任务可能使某个型号失效，打开时以最新目录为准并保留当前有效选择。
      refresh(current);
      selectChoices("model-source", [["","请选择来源"], ...registry.map(p => [p.kind,p.name])], "");
      recognize();
      setBusy(false);
      if (matchMedia("(pointer:fine)").matches) keyInput.focus();
    } catch (err) {
      if (ticket === requestNumber) notify(err.message, true);
    }
  });

  $("action-input").addEventListener("input", () => $("action-input").setCustomValidity(""));
  $("action-form").addEventListener("submit", event => {
    event.preventDefault();
    const input = $("action-input");
    const value = input.value.trim();
    if (input.required && !value) {
      input.setCustomValidity("请先填写内容。");
      input.reportValidity();
      return;
    }
    const action = pendingAction;
    pendingAction = null;
    input.value = "";
    $("model-action").close();
    action?.(value, $("action-model-id").value.trim());
  });
  $("action-cancel").addEventListener("click", () => $("model-action").close());
  $("model-action").addEventListener("close", () => {
    $("action-input").value = "";
    $("action-model-id").value = "";
    pendingAction = null;
  });
  for (const name of Object.keys(panes)) {
    $("admin-tab-" + name).addEventListener("click", () => {
      if (name !== "accounts") {
        form.reset();
        $("manual-connection").open = false;
        recognize();
      }
      if (name !== "transfer") {
        $("model-import-file").value = "";
        resetImport();
      }
      showPane(name);
    });
  }
  $("save-preference").addEventListener("click", () =>
    manage({action:"set_mode", mode:$("preference-mode").value}, "已保存启动偏好，下次打开工作台时生效。"));
  $("export-models").addEventListener("click", exportSettings);
  $("model-import-file").addEventListener("change", resetImport);
  $("preview-import").addEventListener("click", previewImport);
  $("confirm-import").addEventListener("click", confirmImport);
  keyInput.addEventListener("input", recognize);
  $("change-source").addEventListener("click", () => {
    $("change-source").hidden = true;
    $("source-field").hidden = false;
    source.value = "";
    source.focus();
    updateSource();
  });
  source.addEventListener("change", updateSource);
  endpoint.addEventListener("input", updateSource);
  $("manual-connection").addEventListener("toggle", updateSource);
  $("manual-model").addEventListener("input", updateSource);
  $("confirm-updates").addEventListener("change", updateActions);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if ($("discover-models").disabled) return;
    const payload = {provider:source.value, api_key:keyInput.value.trim()};
    const manual = $("manual-connection").open && $("manual-model").value.trim();
    if (manual) payload.model_id = manual;
    if (payload.provider === "custom") {
      payload.endpoint = endpoint.value.trim();
      payload.name = $("connection-name").value.trim();
    }
    discover(payload);
  });
  $("back-connection").addEventListener("click", returnToSetup);
  $("model-filter").addEventListener("input", renderRows);
  $("test-models").addEventListener("click", testSelected);
  $("sync-models").addEventListener("click", syncSelected);
  $("use-synced").addEventListener("click", () => {
    dialog.close();
    $("settings").open = true;
    $("model").focus();
  });
  $("model-admin-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", (event) => {
    if ($("model-admin-close").disabled) event.preventDefault();
  });
  dialog.addEventListener("close", returnToSetup);
}

function setupGatewayManagement() {
  const dialog = $("gateway-admin");
  const form = $("gateway-config");
  const labels = { market: "市场行情", risk: "风险评估", case: "历史案例", report: "报告归档" };
  const states = { online: "在线", disabled: "已停用", unavailable: "离线" };
  let snapshot = null;
  let busy = false;

  function serviceRow(service) {
    const row = node("div", null, "service-grid service-row");
    const identity = node("div"), info = node("div"), status = node("div");
    identity.append(node("strong", labels[service.name] || service.name), node("code", service.url));
    const live = node("span", states[service.status], "connection-state");
    live.dataset.state = service.status;
    status.append(live, node("small", service.enabled ? "已启用" : "未启用"));
    for (const tool of service.tools) {
      const permission = tool.allowed ? "白名单内" : "白名单外";
      info.append(node("code", tool.name), node("small", permission + (tool.available ? " · 可用" : " · 不可用")));
    }
    const label = node("label"), input = node("input");
    input.type = "number";
    input.required = true;
    input.step = "any";
    input.min = "0";
    input.max = "120";
    input.name = service.name;
    input.defaultValue = String(service.timeout);
    input.setAttribute("aria-label", labels[service.name] + "超时秒数");
    label.append(node("span", "超时（秒）", "timeout-title"), input);
    row.append(identity, status, info, label);
    return row;
  }

  function updateForm() {
    const inputs = [...form.querySelectorAll("input")];
    const changed = inputs.some((input) => input.valueAsNumber !== Number(input.defaultValue));
    for (const input of inputs) {
      input.disabled = busy;
      input.setCustomValidity(input.valueAsNumber > 0 ? "" : "超时必须大于 0 秒。");
    }
    $("save-gateway").disabled = busy || !changed || !form.checkValidity();
    $("reset-gateway").disabled = busy || !changed;
    $("check-gateway").disabled = busy || changed;
    $("check-gateway").title = changed ? "请先保存或撤销修改" : "";
  }

  function showStatus(data) {
    snapshot = data;
    const rows = data.services.flatMap((service) => service.tools);
    const available = rows.filter((tool) => tool.available).length;
    $("gateway-state").textContent = "网关已连接 · " + available + " / " + rows.length + " 项工具可用";
    $("gateway-state").dataset.state = "online";
    $("gateway-url").textContent = data.url;
    $("checked-at").textContent = "上次检查 " + new Date(data.checked_at).toLocaleString("zh-CN", { hour12: false });
    $("gateway-services").replaceChildren(...data.services.map(serviceRow));
    form.hidden = false;
  }

  async function run(operation) {
    if (busy) return;
    const saving = operation === "config", checking = operation === "check";
    const body = saving ? {
      revision: snapshot.revision,
      timeouts: Object.fromEntries([...form.querySelectorAll("input")].map((el) => [el.name, el.valueAsNumber]))
    } : undefined;
    busy = true;
    updateForm();
    $("gateway-admin-close").disabled = saving;
    $("check-gateway").textContent = checking ? "检查中…" : "检查连接";
    feedback("gateway-feedback", saving ? "正在保存配置…" : "");
    try {
      const data = await managementRequest("gateway/" + operation, body, saving ? "PUT" : checking ? "POST" : "GET");
      showStatus(data);
      if (checking) loadDirectory("tools");
      if (saving) feedback("gateway-feedback", "超时配置已保存并生效。");
    } catch (err) {
      if (!snapshot) {
        $("gateway-state").textContent = "网关状态不可用";
        $("gateway-state").dataset.state = "unavailable";
      }
      feedback("gateway-feedback", err.message + (snapshot && checking ? " 当前显示上次检查结果。" : ""), true);
    } finally {
      busy = false;
      $("gateway-admin-close").disabled = false;
      $("check-gateway").textContent = "检查连接";
      updateForm();
    }
  }

  $("open-gateway-admin").addEventListener("click", () => {
    dialog.showModal();
    if (busy) return;
    snapshot = null;
    form.hidden = true;
    $("gateway-services").replaceChildren();
    $("gateway-state").textContent = "读取网关状态…";
    $("gateway-state").dataset.state = "";
    $("gateway-url").textContent = $("checked-at").textContent = "";
    run("status");
  });
  $("gateway-admin-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", (event) => {
    if ($("gateway-admin-close").disabled) event.preventDefault();
  });
  $("check-gateway").addEventListener("click", () => run("check"));
  form.addEventListener("input", () => {
    updateForm();
    const invalid = !form.checkValidity();
    feedback("gateway-feedback", invalid ? "各服务超时须大于 0 秒且不超过 120 秒。" : "", invalid);
  });
  form.addEventListener("reset", () => {
    feedback("gateway-feedback", "");
    queueMicrotask(updateForm);
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!$("save-gateway").disabled) run("config");
  });
}

setupModelManagement();
setupGatewayManagement();
