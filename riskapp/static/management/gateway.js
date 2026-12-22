"use strict";

// 管理端保留完整服务视图。工作台的 Skill 和 MCP 目录仍只取业务工具。
(function setupGatewayManagement() {
  const dialog = $("gateway-admin"), form = $("gateway-config");
  const editor = $("gateway-editor"), connection = $("external-form");
  const names = {market:"市场行情", risk:"风险评估", case:"历史案例", report:"报告归档"};
  const states = {online:"在线", disabled:"已停用", unavailable:"离线"};
  const title = s => s.label || names[s.name] || s.name;
  const clock = value => value ? new Date(value).toLocaleString("zh-CN", {hour12:false}) : "尚未检查";
  const running = () => Boolean(submitting || active?.running);
  const rows = new Map();
  let snapshot = null, busy = false, dirty = false;

  function action(text, perform, cls = "manage-link") {
    const el = node("button", text, cls);
    el.type = "button";
    el.addEventListener("click", perform);
    return el;
  }

  function ask(heading, message, verb, yes) {
    const modal = $("gateway-confirm");
    $("gateway-confirm-title").textContent = heading;
    $("gateway-confirm-note").textContent = message;
    $("gateway-confirm-yes").textContent = verb;
    modal.returnValue = "";
    modal.addEventListener("close", () => {
      if (modal.returnValue === "confirm") yes();
    }, {once:true});
    modal.showModal();
  }

  function toolRow(tool, draft = false) {
    const box = node("label", null, "gateway-tool");
    const input = node("input");
    input.type = "checkbox";
    input.value = tool.name;
    input.checked = Boolean(tool.allowed);
    input.setAttribute("aria-label", "允许调用 " + tool.name);
    const description = node("div");
    description.append(node("code", tool.name));
    if (tool.description) description.append(node("p", tool.description));
    const permission = node("span");
    function mark() {
      permission.textContent = input.checked ? "已授权" : "未授权";
      if (input.checked !== Boolean(tool.allowed)) permission.textContent = input.checked ? "待授权" : "待撤权";
    }
    mark();
    input.addEventListener("input", mark);
    box.append(input, description, permission);
    if (!draft) {
      const status = tool.available ? "可用" : ["不可用", tool.reason].filter(Boolean).join(" · ");
      const state = node("div", status, "gateway-availability");
      state.dataset.available = String(tool.available);
        state.append(node("small", tool.scope === "qa" ? "仅报告问答" :
          tool.integrated ? "已接入分析流程" : "暂未接入分析流程"));
      box.append(state);
    }
    return box;
  }

  function editState(service) {
    const {timeout, toggle, tools} = rows.get(service.name);
    const allowed = [...tools.querySelectorAll("input:checked")].map(t => t.value);
    const settings = {enabled:toggle.checked, timeout:timeout.valueAsNumber, allowed};
    if (service.external) Object.assign(settings, {label:service.label, url:service.url, auth:service.auth});
    return settings;
  }

  function payload() {
    return Object.fromEntries(snapshot.services.map(s => [s.name,editState(s)]));
  }

  function serviceRow(s, open) {
    const row = node("section", null, "gw-row");
    row.dataset.service = s.name;
    const header = node("div", null, "gw-summary");
    const identity = action(null, () => {
      detail.hidden = !detail.hidden;
      identity.setAttribute("aria-expanded", String(!detail.hidden));
    }, "gw-expand");
    identity.append(node("strong",title(s)),node("code",s.name));
    const status = node("span", states[s.status] || "未检查", "connection-state");
    status.dataset.state = s.status;
    const count = node("span", s.tools.filter(t => t.allowed).length + " / " + s.tools.filter(t => t.discovered).length, "gw-count");
    count.setAttribute("aria-label", "已授权 / 已发现 " + count.textContent);
    count.title = "已授权 / 已发现，离线时保留授权记录";
    const toggle = node("input"), switchLabel = node("label", null, "gw-toggle");
    toggle.type = "checkbox";
    toggle.setAttribute("role","switch");
    toggle.setAttribute("aria-label",title(s) + "接入网关");
    toggle.checked = s.enabled;
    switchLabel.append(toggle, node("span", "接入"));
    const check = action("检查", () => run("check", s.name));
    check.dataset.check = s.name;
    check.setAttribute("aria-label","检查" + title(s));
    header.append(identity,status,count,switchLabel,check);

    const detail = node("div", null, "gw-detail");
    detail.id = "gw-detail-" + s.name;
    detail.hidden = !open;
    identity.setAttribute("aria-expanded",String(open));
    identity.setAttribute("aria-controls",detail.id);
    const line = node("div", null, "gw-settings");
    const info = node("div"), timeLabel = node("label","超时（秒）"), timeout = node("input");
    Object.assign(timeout,{type:"number",step:"any",min:"0",max:"120",required:true,name:s.name,value:s.timeout});
    timeout.setAttribute("aria-label", title(s) + "超时秒数");
    timeLabel.append(timeout);
    info.append(node("code",s.url),node("small", [s.external && (s.auth === "bearer" ? "独立 Bearer 认证" : "免认证"),
      "最近检查 " + clock(s.checked_at)].filter(Boolean).join(" · ")));
    line.append(info, timeLabel);
    if (s.external) {
      const editButton = action("编辑", () => openEditor(s));
      const removeButton = action("移除", () => remove(s), "manage-link gw-remove");
      line.append(editButton, removeButton);
    }
    detail.append(line);
    if (s.error) detail.append(node("p",s.error,"gw-warning"));
    const tools = node("div",null,"gw-permissions");
    tools.append(...s.tools.map(t => toolRow(t)));
    if (!s.tools.length) tools.append(node("p","暂无工具记录。","hint"));
    detail.append(node("strong","工具权限"),tools);
    rows.set(s.name,{row, toggle, check, timeout, detail, tools});
    row.append(header, detail);
    return row;
  }

  function group(section, services, expanded) {
    const labels = node("div", null, "gw-summary gw-labels");
    labels.setAttribute("aria-hidden","true");
    for (const text of ["服务名称 / 前缀","连接状态","授权 / 发现","网关接入","操作"]) labels.append(node("span",text));
    $(section).replaceChildren(...(services.length ? [labels] : []),
      ...services.map(s => serviceRow(s,expanded.has(s.name))));
  }

  function show(data, focus) {
    const expanded = new Set([...rows].filter(([,r]) => !r.detail.hidden).map(([key]) => key));
    if (focus) expanded.add(focus);
    rows.clear();
    snapshot = data;
    $("gateway-state").textContent = "网关已连接";
    $("gateway-state").dataset.state = "online";
    $("gateway-url").textContent = data.url;
    $("checked-at").textContent = "最近检查 " + clock(data.checked_at);
    const tools = data.services.flatMap(s => s.tools);
    const values = [
      ["已接入服务", data.services.filter(s => s.enabled).length],
      ["在线服务", data.services.filter(s => s.status === "online").length],
      ["已发现工具", tools.filter(t => t.discovered).length],
      ["已授权工具", tools.filter(t => t.allowed).length],
      ["可用工具", tools.filter(t => t.available).length]
    ];
    $("gateway-totals").replaceChildren(...values.map(([label,count]) => {
      const metric = node("div");
      metric.append(node("small",label),node("strong",count));
      return metric;
    }));
    group("gateway-internal", data.services.filter(s => !s.external), expanded);
    group("gateway-external", data.services.filter(s => s.external), expanded);
    form.hidden = $("gateway-actions").hidden = false;
  }

  function impact(changed) {
    const notes = [], missing = [];
    for (const service of snapshot.services) {
      if (service.external) continue;
      const pending = editState(service);
      for (const tool of service.tools) {
        const reason = !pending.enabled ? "已停用" : !pending.allowed.includes(tool.name) ? "未授权" :
          service.enabled && service.status === "unavailable" ? "离线" :
          service.status === "online" && !tool.discovered ? "未发现工具" : "";
        if (!reason) continue;
        if (tool.scope === "qa") notes.push((service.name === "case" ? "问答历史统计" : "问答情景试算") + reason + "。");
        else if (service.name === "case") notes.push("案例检索" + reason + "，预警时仍会评级并生成报告，可主动浏览历史案例。");
        else missing.push(title(service) + reason);
      }
    }
    if (missing.length) notes.unshift(missing.join("、") + "，新综合分析将无法启动。");
    const note = changed ? "保存后对新调用生效。" : "";
    return notes.length ? note + notes.join("") : changed
      ? note + "概览和可用状态显示当前已生效的配置。"
      : "展开服务可管理超时和工具权限。检查连接仅发现工具。";
  }

  function refresh() {
    if (!snapshot) return;
    let invalid = false;
    dirty = false;
    for (const s of snapshot.services) {
      const {row,timeout} = rows.get(s.name), draft = editState(s);
      const changed = draft.enabled !== s.enabled || draft.timeout !== s.timeout ||
        s.tools.some(t => t.allowed !== draft.allowed.includes(t.name));
      row.classList.toggle("gw-changed",changed);
      dirty ||= changed;
      timeout.setCustomValidity(draft.timeout > 0 ? "" : "请填写大于 0 的秒数");
      invalid ||= !(draft.timeout > 0 && draft.timeout <= 120);
    }
    const blocked = busy || running();
    for (const s of snapshot.services) {
      const {row,check} = rows.get(s.name);
      for (const el of row.querySelectorAll("input")) el.disabled = blocked;
      for (const el of row.querySelectorAll(".manage-link")) el.disabled = blocked || dirty;
      check.disabled ||= !s.enabled;
      check.title = !s.enabled ? "恢复接入后可检查" : dirty ? "请先保存或撤销修改" : "重新发现工具";
    }
    $("gateway-add").disabled = $("check-gateway").disabled = blocked || dirty;
    $("gateway-add").title = $("check-gateway").title = dirty ? "请先保存或撤销修改" : "";
    $("reset-gateway").disabled = busy || !dirty;
    $("save-gateway").disabled = blocked || !dirty || invalid;
    $("gateway-impact").textContent = running() ? "分析运行中，结束后可修改网关配置。" : impact(dirty);
    $("gateway-impact").classList.toggle("gw-warning",dirty);
  }

  async function run(operation, name, services) {
    if (busy) return;
    const saving = operation === "config", checking = operation === "check";
    const here = editor.open, output = here ? "external-feedback" : "gateway-feedback";
    const body = saving ? {revision:snapshot.revision,services} : checking ? (name ? {name} : {}) : undefined;
    busy = true;
    refresh();
    $("gateway-admin-close").disabled = saving;
    $("check-gateway").disabled = true;
    if (checking) {
      if (name) rows.get(name).check.textContent = "检查中…";
      else $("check-gateway").textContent = "检查中…";
    }
    feedback(output,saving ? "正在保存配置…" : "");
    if (here) updateEditor();
    try {
      const data = await managementRequest("gateway/" + operation, body, saving ? "PUT" : checking ? "POST" : "GET");
      if (!dialog.open) return;
      if (here) editor.close();
      show(data, name);
      if (checking || saving) {
        loadDirectory("tools");
        const selected = data.services.find(s => s.name === name);
        const offline = (name && selected ? [selected] : data.services).filter(s => s.status === "unavailable");
        const result = offline.length ? "未连接 " + offline.map(title).join("、") + "，请展开查看原因。" :
          checking ? (selected ? title(selected) + "检查完成，发现 " + selected.tools.filter(t => t.discovered).length + " 项工具。" : "已检查全部接入服务。") : "";
        feedback("gateway-feedback",(saving ? "网关配置已保存。" : "") + result, Boolean(offline.length));
        if (name && rows.has(name)) rows.get(name).row.scrollIntoView({block:"nearest"});
      }
    } catch (err) {
      if (!snapshot) {
        $("gateway-state").textContent = "网关状态不可用";
        $("gateway-state").dataset.state = "unavailable";
      }
      feedback(output,err.message + (snapshot && checking ? " 当前显示上次检查结果。" : ""),true);
    } finally {
      busy = false;
      $("gateway-admin-close").disabled = false;
      $("check-gateway").textContent = "全部检查";
      $("check-gateway").disabled = false;
      if (checking && name && rows.has(name)) rows.get(name).check.textContent = "检查";
      refresh();
      if (editor.open) updateEditor();
    }
  }

  function remove(service) {
    ask("移除“" + title(service) + "”",
      "移除后将清除该服务的网关路由、工具授权和专属凭据。外部进程会继续运行，历史任务和执行记录将保留。",
      "确认移除", () => {
        const services = payload();
        delete services[service.name];
        run("config", null, services);
      });
  }

  const prefix = $("external-name"), endpoint = $("external-url"), label = $("external-label");
  const token = $("external-token"), auth = $("external-auth"), timeout = $("external-timeout");
  let original = null, discovered = null, autoName = true;
  function canReuse() {
    return original?.auth === "bearer" && endpoint.value.trim() === original.url;
  }
  function clearDiscovery() {
    discovered = null;
    $("external-discovery").hidden = true;
    $("external-tools").replaceChildren();
  }

  function openEditor(service = null) {
    connection.reset();
    original = service;
    autoName = !service;
    $("external-title").textContent = service ? "编辑外部服务" : "新增外部服务";
    label.value = service?.label || "";
    prefix.value = service?.name || "";
    prefix.readOnly = Boolean(service);
    endpoint.value = service?.url || "";
    auth.value = service?.auth || "none";
    timeout.value = service?.timeout ?? 10;
    token.value = "";
    clearDiscovery();
    feedback("external-feedback","");
    updateEditor();
    editor.showModal();
  }

  function updateEditor() {
    const blocked = busy || running();
    const bearer = auth.value === "bearer";
    $("external-credential").hidden = !bearer;
    token.required = bearer && !canReuse();
    const note = canReuse() ? "留空沿用已保存的凭据。更换地址后须重新填写。" :
      "仅发送至上方本机服务。凭据单独加密保存在本机。";
    $("external-token-note").textContent = note;
    for (const el of connection.querySelectorAll("input,select")) el.disabled = blocked;
    token.disabled ||= !bearer;
    $("external-close").disabled = $("external-cancel").disabled = busy;
    $("external-probe").disabled = blocked;
    $("external-save").disabled = blocked || !discovered;
    const count = $("external-tools").querySelectorAll("input:checked").length;
    $("external-impact").textContent = !discovered ? "请先检查连接，选择需要授权的工具。" :
      "将授权 " + count + " 项工具。" + (original?.enabled === false ? "服务仍将保持停用。" : "保存后对新调用生效。");
  }

  function externalBody() {
    const body = {name:prefix.value.trim(),label:label.value.trim(),url:endpoint.value.trim(),
      auth:auth.value,timeout:timeout.valueAsNumber};
    if (body.auth === "bearer" && token.value) body.token = token.value;
    return body;
  }

  function validate(body) {
    if (!body.label || body.label.length > 48 || /[\x00-\x1f\x7f]/.test(body.label)) return "服务名称须为 1–48 个可显示字符。";
    const address = /^http:\/\/(?:127\.0\.0\.1|localhost):(\d{1,5})(\/[a-z0-9._~/-]*)?$/i.exec(body.url);
    if (!address || Number(address[1]) < 1 || Number(address[1]) > 65535 || body.url.length > 512 ||
        (address[2] || "").split("/").some(segment => segment === "." || segment === ".."))
      return "请使用 http://127.0.0.1:端口/路径 或 http://localhost:端口/路径，不附加参数或凭据。";
    if (!/^ext_[a-z][a-z0-9]{0,23}$/.test(body.name)) return "前缀应为 ext_ 加 1–24 个小写英文字母或数字，首位用字母。";
    if (rows.has(body.name) && body.name !== original?.name) return "该工具前缀已使用，请另填一个。";
    if (!(body.timeout > 0 && body.timeout <= 120)) return "超时须大于 0 秒且不超过 120 秒。";
    if (body.auth === "bearer" && !canReuse() && !body.token) return "请填写该服务的独立 Bearer Token。";
    if (body.token && !/^[!-~]{1,4096}$/.test(body.token)) return "Bearer Token 须为不含空格的可见 ASCII 字符。";
    return "";
  }

  async function discover() {
    if (busy) return;
    clearDiscovery();
    const body = externalBody();
    const error = validate(body);
    if (error) return feedback("external-feedback",error,true);
    busy = true;
    updateEditor();
    feedback("external-feedback","正在检查服务并读取工具目录…");
    try {
      const data = await managementRequest("gateway/probe",body);
      const retained = original?.url === body.url && original.auth === body.auth && !body.token
        ? original.tools.filter(t => t.allowed).map(t => t.name) : [];
      discovered = data.tools;
      const box = $("external-tools");
      box.replaceChildren(...discovered.map(t => toolRow({...t,allowed:retained.includes(t.name)},true)));
      $("external-discovery-title").textContent = "已发现 " + discovered.length + " 项工具";
      $("external-discovery").hidden = false;
      const preserved = new Set([...box.querySelectorAll("input:checked")].map(input => input.value));
      const lost = original?.tools.some(t => t.allowed && !preserved.has(t.name));
      feedback("external-feedback",lost ? "连接或目录发生变化，请重新核对授权。保存后仅保留已勾选的工具。" : "");
      $("external-discovery").scrollIntoView({block:"start"});
    } catch (err) {
      feedback("external-feedback",err.message,true);
    } finally {
      busy = false;
      updateEditor();
    }
  }

  connection.addEventListener("input", event => {
    if (!$("external-tools").contains(event.target)) {
      if (event.target === prefix) autoName = !prefix.value;
      if (event.target === auth && auth.value === "none") token.value = "";
      if (event.target === endpoint) {
        token.value = "";
        if (autoName) {
          const port = endpoint.value.match(/:(\d{1,5})(?:\/|$)/)?.[1];
          prefix.value = port ? "ext_local" + port : "";
        }
      }
      clearDiscovery();
      feedback("external-feedback","");
    }
    updateEditor();
  });
  connection.addEventListener("submit", event => {
    event.preventDefault();
    if (!discovered || busy || running()) return;
    const body = externalBody(), error = validate(body);
    if (error) return feedback("external-feedback",error,true);
    const {name,...config} = body;
    const allowed = [...$("external-tools").querySelectorAll("input:checked")].map(t => t.value);
    const services = payload();
    services[name] = {...config,enabled:original?.enabled ?? true,allowed};
    run("config",name,services);
  });
  $("external-probe").addEventListener("click",discover);
  $("external-close").addEventListener("click", () => editor.close());
  $("external-cancel").addEventListener("click", () => editor.close());
  editor.addEventListener("cancel",event => {if (busy) event.preventDefault();});
  editor.addEventListener("close",() => {
    token.value = "";
    original = null;
    clearDiscovery();
    connection.reset();
  });

  $("open-gateway-admin").addEventListener("click", () => {
    dialog.showModal();
    if (busy) return;
    snapshot = null;
    rows.clear();
    form.hidden = $("gateway-actions").hidden = true;
    $("gateway-state").textContent = "读取网关状态…";
    $("gateway-state").dataset.state = "";
    $("gateway-url").textContent = $("checked-at").textContent = "";
    run("status");
  });
  dialog.addEventListener("task-state", () => {
    refresh();
    if (editor.open) updateEditor();
  });
  function close() {
    if ($("gateway-admin-close").disabled) return;
    if (dirty) ask("放弃未保存的修改？","网关将继续使用已保存的配置。","放弃修改",() => dialog.close());
    else dialog.close();
  }
  $("gateway-admin-close").addEventListener("click",close);
  dialog.addEventListener("cancel",event => {event.preventDefault(); close();});
  $("gateway-add").addEventListener("click",() => openEditor());
  $("check-gateway").addEventListener("click",() => run("check"));
  form.addEventListener("input", () => {
    refresh();
    const invalid = !form.checkValidity();
    feedback("gateway-feedback", invalid ? "各服务超时须大于 0 秒且不超过 120 秒。" : "", invalid);
  });
  form.addEventListener("reset", event => {
    event.preventDefault();
    feedback("gateway-feedback","");
    show(snapshot);
    refresh();
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    if ($("save-gateway").disabled) return;
    run("config",null,payload());
  });
})();
