"use strict";

const $ = (id) => document.getElementById(id);
const providers = { deepseek: "DeepSeek", kimi: "Kimi", gpt: "GPT" };
const modes = { comprehensive: "综合预警", surface: "波动率曲面", greeks: "Greeks 截面集中度", portfolio: "持仓与情景", case_review: "历史案例回溯", report: "报告", auto: "自动选择" };
const efforts = { none: "关闭思考", minimal: "Minimal", low: "Low", medium: "Medium", high: "High", xhigh: "XHigh", max: "Max", default: "默认" };
const tools = { market__get_iv_surface: "获取波动率曲面", risk__assess_market: "执行市场风险评估", case__search_cases: "检索历史风险案例", report__save_report: "生成并归档风险报告" };
const features = { iv_deviation: "IV 历史偏离", rr25_change: "RR25 偏斜变化", term_spread: "期限结构", curvature: "局部曲率", concentration: "Gamma／Vega 截面集中度" };
const directions = { above: "高于历史中位数", below: "低于历史中位数", call_wing: "认购翼", put_wing: "认沽翼", inverted: "近端倒挂", upward_term: "远期升水", flat: "期限平坦", slope_rise: "利差上升", slope_fall: "利差下降", bump: "局部凸起", dip: "局部凹陷", high: "区域集中", atm: "平值" };
const caseLabels = { matched: "已匹配", no_match: "未匹配到相似事件", unavailable: "服务不可用", unevaluable: "暂无法确定综合等级", no_alert: "无预警", not_requested: "未请求", failed: "检索失败", denied: "调用拒绝", attempted: "检索中" };
const statuses = { queued: "已排队", running: "运行中", completed: "已完成", partial: "部分完成", failed: "失败", ok: "成功", skipped: "跳过", loaded: "已加载", accepted: "已校验", rejected: "已拒绝", denied: "已拒绝", started: "开始", fallback: "使用本地解读" };
const eventTypes = { task: "任务", step: "执行步骤", skill: "加载技能", plan: "规划", retry: "重试", case: "历史案例", tool: "网关调用", auth: "网关鉴权", intent: "意图识别", narrative: "报告解读", focus: "重点分析" };
const fmt = (v, digits = 3) => Number.isFinite(v) ? v.toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "缺失";
const percent = (v) => Number.isFinite(v) ? fmt(v * 100, 2) + "%" : "缺失";
const kind = (source) => ({ simulated: "模拟样本", real: "真实市场" }[source] || "来源未记录");
const snapURL = (id) => "/api/snapshots/" + encodeURIComponent(id);
let samples = [], dates = [], modelOptions = [], snapshot = null, active = null, submitting = false;


function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}
function message(id, value) {
  $(id).textContent = value || "";
  $(id).hidden = !value;
}
async function api(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) {
    let detail = null;
    try { detail = (await response.json()).detail; } catch {}
    throw new Error(typeof detail === "string" ? detail : "请求失败（HTTP " + response.status + "）");
  }
  return response.json();
}
function selectChoices(id, rows, preferred) {
  const select = $(id);
  select.replaceChildren(...rows.map(([value, label]) => new Option(label, value)));
  if (rows.some(([value]) => value === preferred)) select.value = preferred;
  select.disabled = !rows.length;
}

function selectedModel() {
  return modelOptions.find((p) => p.provider === $("provider").value)?.models.find((m) => m.id === $("model").value);
}
function selectedEffort() {
  return $("effort").querySelector("input:checked")?.value;
}
function workbenchChoice() {
  if ($("provider").value === "local") return {provider:"local"};
  const model = selectedModel();
  return model ? {provider: $("provider").value, model: model.id, reasoning_effort: selectedEffort()} : null;
}
function setSubmitState() {
  const model = selectedModel();
  const local = $("provider").value === "local";
  const valid = local || (model && (!model.efforts.length || model.efforts.includes(selectedEffort())));
  $("start-task").disabled = submitting || !valid || !desk.ready || !!active?.running;
  $("run-label").textContent = desk.previewing ? "本地试算中…" : submitting ? "提交中…" : active?.running ? "分析中…" : "运行分析";
  $("selected-model").textContent = local ? "仅本地试算 · 不生成报告" : model ? [providers[$("provider").value], model.name, efforts[selectedEffort()]].filter(Boolean).join(" · ") :
    modelOptions.length ? "请选择模型" : "暂无可用模型";
  desk.lockControls();
}
async function loadSamples() {
  samples = (await api("/api/samples")).filter((s) => s.source === "real");
  if (!samples.length) throw new Error("没有可用的真实交易日。");
  const preferred = samples[0];
  dates = [...new Set(samples.map((s) => s.as_of))].sort();
  const years = [...new Set(dates.map((d) => d.slice(0, 4)))].reverse();
  selectChoices("trade-year", years.map((y) => [y, y + " 年"]), preferred?.as_of.slice(0, 4));
  desk.setRange(dates[0], dates.at(-1));
  selectDate(preferred);
}
function selectDate(preferred) {
  const year = $("trade-year").value;
  const month = preferred?.as_of.slice(5, 7) || $("trade-month").value;
  const day = preferred?.as_of.slice(8) || $("trade-day").value;
  const inYear = dates.filter(d => d.startsWith(year + "-"));
  // 只保留仍然有效的值，休市日不替用户选取另一个日期。
  function update(id, values, prior, unit) {
    const rows = values.map(v => [v, v + " " + unit]);
    if (!values.includes(prior)) rows.unshift(["", "选" + unit]);
    selectChoices(id, rows, prior);
    $(id).disabled = !values.length;
  }
  update("trade-month", [...new Set(inYear.map(d => d.slice(5, 7)))], month, "月");
  update("trade-day", inYear.filter(d => d.slice(5, 7) === $("trade-month").value).map(d => d.slice(8)), day, "日");
  const selected = [year, $("trade-month").value, $("trade-day").value].join("-");
  desk.selectSample(samples.find(s => s.as_of === selected));
}
async function loadModelDirectory() {
  const [catalog, overview] = await Promise.all([
    api("/api/models", {cache: "no-store"}),
    api("/api/model-admin/overview", {cache: "no-store", headers: {"X-Workbench-Action": "manage"}})
  ]);
  return {catalog, overview};
}
function applyModelCatalog(catalog, choice, warning = "") {
  modelOptions = catalog.filter((p) => p.configured && p.models?.length);
  for (const p of modelOptions) providers[p.provider] = p.name || providers[p.provider] || p.provider;
  const selected = modelOptions.find(p => p.provider === choice?.provider);
  const model = selected?.models.find(m => m.id === choice.model);
  // 账户或型号失效时保留空选项，避免浏览器自动选中第一个收费账户。
  const options = modelOptions.map(p => [p.provider, providers[p.provider]]);
  const local = choice?.provider === "local" || !options.length;
  if (!model && !local) options.unshift(["", "请选择账户"]);
  options.push(["local", "仅本地试算（不调用模型）"]);
  selectChoices("provider", options, local ? "local" : model ? selected.provider : "");
  selectProvider(model?.id, choice?.reasoning_effort);
  if (!warning && !model && !local) warning = "请在分析设置中选择账户与模型。";
  if (!warning && !modelOptions.length) warning = "暂无可用模型。点击“运行分析”可在本地试算，也可在“模型管理”中接入模型。";
  if (model && choice.reasoning_effort && !model.efforts.includes(choice.reasoning_effort)) {
    warning = "此前档位已不可用，请在分析设置中核对当前型号的推理档位。";
  }
  message("model-message", warning);
}
function selectProvider(modelId, effort) {
  const provider = modelOptions.find((p) => p.provider === $("provider").value);
  selectChoices("model", (provider?.models || []).map((m) => [m.id, m.name]), modelId || provider?.model);
  selectModel(effort);
}
function selectModel(previous) {
  const model = selectedModel(), levels = model?.efforts || [];
  const current = levels.includes(previous) ? previous : model?.default_effort;
  $("model").title = model?.id || "";
  const local = $("provider").value === "local";
  $("goal").disabled = local;
  if (model || local) message("model-message", "");
  $("effort-group").hidden = !levels.length;
  $("effort").replaceChildren(...levels.map((level) => {
    const label = node("label"), radio = node("input");
    radio.type = "radio";
    radio.name = "reasoning_effort";
    radio.value = level;
    radio.checked = level === current;
    label.append(radio, node("span", efforts[level] || level));
    return label;
  }));
  setSubmitState();
}
function drawChart() {
  const canvas = $("iv-chart"), ctx = canvas.getContext("2d");
  const { width, height } = canvas.getBoundingClientRect();
  if (!ctx || !width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(ratio * width);
  canvas.height = Math.round(ratio * height);
  ctx.scale(ratio, ratio);
  if (!snapshot) return;
  // 同行权价优先标准合约，避免调整合约与标准合约混画。
  const relevant = snapshot.rows.filter((r) => r.expiry === $("expiry").value && r.strike > 0 && ["C", "P"].includes(r.side))
    .sort((a, b) => Number(a.version !== "M") - Number(b.version !== "M") || String(a.contract_id).localeCompare(String(b.contract_id)));
  const series = { C: new Map(), P: new Map() };
  for (const r of relevant) if (!series[r.side].has(r.strike)) series[r.side].set(r.strike, r.iv);
  const valid = relevant.filter((r) => Number.isFinite(r.iv) && r.iv > 0);
  if (!valid.length) {
    canvas.setAttribute("aria-label", "该到期日无有效 IV 观测值");
    message("chart-message", "该到期日没有可绘制的 IV 观测值。"); return;
  }
  message("chart-message", "");
  const strikes = [...new Set(relevant.map((r) => r.strike))].sort((a, b) => a - b);
  const values = valid.flatMap((r) => desk.overlay && Number.isFinite(r.base_iv) ? [r.iv, r.base_iv] : [r.iv]);
  const loX = strikes[0], hiX = strikes.at(-1), rawMin = Math.min(...values), rawMax = Math.max(...values);
  const pad = Math.max(.002, (rawMax - rawMin) * .12);
  const loY = Math.max(0, rawMin - pad), hiY = rawMax + pad;
  const left = 48, right = width - 18, top = 15, bottom = height - 26;
  const x = (v) => hiX === loX ? (left + right) / 2 : left + (v - loX) / (hiX - loX) * (right - left);
  const y = (v) => bottom - (v - loY) / (hiY - loY) * (bottom - top);
  ctx.lineWidth = 1; ctx.font = "11px Consolas, monospace";
  for (let i = 0; i < 5; i++) {
    const v = loY + (hiY - loY) * i / 4;
    ctx.strokeStyle = "#36575a"; ctx.beginPath(); ctx.moveTo(left, y(v)); ctx.lineTo(right, y(v)); ctx.stroke();
    ctx.fillStyle = "#c5d6cd"; ctx.textAlign = "right"; ctx.fillText(fmt(v * 100, 1) + "%", left - 7, y(v) + 4);
  }
  ctx.textAlign = "center";
  const ticks = new Set([0, .25, .5, .75, 1].map((p) => strikes[Math.round(p * (strikes.length - 1))]));
  for (const strike of ticks) ctx.fillText(fmt(strike), x(strike), height - 9);
  for (const [side, color] of [["C", "#a8e7c0"], ["P", "#f2bf6c"]]) {
    ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineWidth = 2.5;
    ctx.beginPath();
    let connected = false;
    for (const strike of strikes) {
      const iv = series[side].get(strike);
      if (!Number.isFinite(iv) || iv <= 0) { connected = false; continue; }
      if (connected) ctx.lineTo(x(strike), y(iv)); else ctx.moveTo(x(strike), y(iv));
      connected = true;
    }
    ctx.stroke();
    for (const [strike, iv] of series[side]) if (Number.isFinite(iv) && iv > 0) {
      ctx.beginPath(); ctx.arc(x(strike), y(iv), 2.8, 0, Math.PI * 2); ctx.fill();
    }
  }
  const comparison = desk.overlay ? "，模拟数据，" + desk.compareChart(ctx, relevant, x, y) : "";
  canvas.setAttribute("aria-label", snapshot.as_of + "，到期日 " + $("expiry").value + "；横轴行权价（元），纵轴隐含波动率，" + percent(rawMin) + " 至 " + percent(rawMax) + comparison);
}

function renderPlan(plan) {
  const rows = (plan || []).map((s, i) => {
    const row = node("li");
    row.append(node("strong", (i + 1) + ". " + (tools[s.tool] || s.tool)));
    row.append(node("div", s.tool + (s.run_if === "on_alert" ? " · 正式预警时调用" : ""), "evt-detail"));
    return row;
  });
  $("plan").replaceChildren(...(rows.length ? rows : [node("li", "等待模型返回执行计划。", "empty")]));
}
function renderEvents(events) {
  const rows = [...events.values()].sort((a, b) => a.event_id - b.event_id);
  const result = active?.task?.result;
  const loaded = rows.filter((e) => e.event_type === "skill" && e.status === "loaded").map((e) => e.summary);
  const skills = result?.skills || loaded;
  $("skills").replaceChildren(...[...new Set(skills)].map((s) =>
    node("span", [(modes[s] || s) + " Skill", result?.skill_versions?.[s] && "v" + result.skill_versions[s], result?.skill_reasons?.[s]].filter(Boolean).join(" · "))));
  $("events").replaceChildren(...(rows.length ? rows.map((e) => {
    const row = node("li"), head = node("div", null, "evt-head");
    const time = e.created_at ? new Date(e.created_at).toLocaleTimeString("zh-CN", { hour12: false }) : "";
    const title = [eventTypes[e.event_type] || e.event_type, tools[e.tool]].filter(Boolean).join(" · ");
    head.append(node("span", time, "evt-time"), node("strong", title, "evt-name"),
      node("span", statuses[e.status] || e.status, ["failed", "denied", "rejected"].includes(e.status) ? "event-bad" : ""));
    row.append(head);
    const summary = e.event_type === "skill" ? (modes[e.summary] || e.summary) : e.summary;
    const detail = [e.service && e.service + " 服务", e.tool, summary, e.elapsed_ms != null ? e.elapsed_ms + " ms" : ""].filter(Boolean).join(" · ");
    if (detail) row.append(node("div", detail, "evt-detail"));
    return row;
  }) : [node("li", "等待工具调用。", "empty")]));
}
function featureLocation(name, f) {
  const loc = f.location || {};
  const labels = { atm: "平值", put25: "25Δ 认沽", call25: "25Δ 认购", vega: "Vega", gamma: "Gamma" };
  const extras = { iv_deviation: [loc.tenor_days && loc.tenor_days + "D", labels[loc.node] || loc.node],
    rr25_change: [loc.tenor_days && loc.tenor_days + "D"], term_spread: [f.shape && directions[f.shape], loc.short_days && loc.short_days + "D / " + loc.long_days + "D"],
    curvature: [loc.expiry, loc.strike && "K " + fmt(loc.strike)], concentration: [labels[loc.greek] || loc.greek, loc.region] };
  return [...new Set([directions[f.direction] || f.direction, ...(extras[name] || [])].filter(Boolean))].join(" · ") || "—";
}
function qualitySummary(risk, degraded) {
  const notes = [], count = risk?.valid_indicator_count;
  if (Number.isInteger(count) && count < 5) notes.push("【" + count + "/5 项参评】");
  else if ((risk?.alert_level == null && risk?.features) || risk?.quality_flags?.length) notes.push("【市场数据不完整】");
  if (risk?.portfolio?.degraded) notes.push("【持仓数据不完整】");
  if (risk?.scenario?.degraded || risk?.scenario?.quality_flags?.length) notes.push("【情景数据不完整】");
  if (!notes.length && degraded) notes.push(risk?.simulation ? "【情景数据不完整】" : "【数据不完整】");
  return notes.join(" ");
}
function taskInfo(task) {
  const i = task.inputs || {}, r = task.result || {};
  const provider = i.provider || r.provider || task.model;
  const model = i.model || task.result_model || r.model;
  const effort = i.reasoning_effort || r.reasoning_effort;
  const legacy = !i.model && !i.provider;
  const simulation = r.risk?.simulation || i.simulation;
  const book = r.risk?.workbench || i.workbench;
  const independent = simulation?.version === "SIM-DESK-V2";
  const source = simulation ? [independent ? "【模拟市场】" : i.as_of + " · 【模拟测试】", desk.legacyName(simulation),
    qualitySummary(r.risk, simulation.degraded || task.degraded)] :
    [i.as_of, i.source && kind(i.source), legacy && modes[r.mode || i.mode], book && desk.describe(book),
      qualitySummary(r.risk, task.degraded)];
  return {
    source: source.filter(Boolean).join(" · "),
    model: [i.provider_name || providers[provider] || provider, i.model_name || model, efforts[effort] || effort || "档位未记录"].filter(Boolean).join(" · "),
    goal: i.goal?.trim() || (legacy ? "未记录" : "默认综合分析")
  };
}
function keyValues(id, pairs) {
  $(id).replaceChildren(...pairs.filter(([, v]) => v).flatMap(([k, v]) => [node("dt", k), node("dd", v)]));
}
function qualityText(code) {
  if (code === "incomplete_500_day_window") return "尚无完整的 500 个交易日窗口";
  if (code === "scenario_partial_iv") return "部分目标合约缺少 IV，已跳过这些合约";
  if (code === "scenario_partial_greeks") return "部分目标合约缺少 Gamma 和 Vega，已跳过这些合约";
  if (code === "scenario_unavailable") return "没有可施加冲击的有效合约，情景不可评级";
  const match = /^(missing_|insufficient_baseline_)(.+)$/.exec(code);
  if (!match || !features[match[2]]) return code;
  return features[match[2]] + (match[1] === "missing_" ? "数据缺失" : "有效历史观测不足");
}
function renderResult(task) {
  const result = task.result || {}, risk = result.risk, report = result.report;
  const inputs = task.inputs || {}, info = taskInfo(task);
  const snapshotId = inputs.data_id || result.data_id;
  $("report-block").hidden = !risk && !result.error;
  const doc = report?.reading;
  const reading = ["reading-v1", "reading-v2"].includes(doc?.version) && typeof doc.summary==="string" &&
    Array.isArray(doc.sections) && doc.sections.length &&
    doc.sections.every(s=>typeof s?.text==="string" && typeof s?.title==="string") ? doc : null;
  const concise = reading?.version === "reading-v2";
  const generation = {local:"本地解读",mixed:concise ? "部分段落采用本地解读" : "模型与本地联合解读",model:concise ? "模型解读与本地核验" : "模型解读"};
  $("focus").hidden = true;
  $("focus").open = false;
  $("highlights").replaceChildren();
  $("narrative").replaceChildren();
  $("watch-reading").hidden = true;
  $("watch-reading").replaceChildren();
  const limits = $("report-limitations");
  limits.replaceChildren();
  limits.hidden = !reading?.limitations?.text;
  if (!limits.hidden) {
    limits.append(node("strong", reading.limitations.title), node("p", reading.limitations.text));
  }
  $("report-json").hidden = $("report-md").hidden = $("archived").hidden = !risk || !task.report_path;
  for (const id of ["report-json","report-md","result-snapshot"]) $(id).removeAttribute("href");
  $("result-snapshot").hidden = !snapshotId;
  if (snapshotId) $("result-snapshot").href = snapURL(snapshotId);
  $("report-json").removeAttribute("href");
  $("report-md").removeAttribute("href");
  $("risk-level").dataset.grade = risk?.alert_level ?? "unknown";
  $("risk-level").textContent = risk ? (risk.alert_level == null ? "无法定级" : risk.alert_level + " 级") : "待分析";
  $("result-meta").textContent = task.inputs ? [reading?.heading || info.source, info.model, statuses[task.status],
    generation[reading?.generation], task.report_path && "报告已归档"].filter(Boolean).join(" · ") : "等待量化结果。";
  message("result-error", result.error);
  if (!risk) return;
  const highlights = reading?.sections?.filter(s => concise ? ["market", "portfolio"].includes(s.id) : s.id !== "watch") || result.highlights || [];
  const watch = reading?.sections?.find(s => s.id === "watch");
  if (watch?.text.trim()) {
    const content = concise ? node("ul") : node("p", watch.text);
    if (concise) {
      for (const line of watch.text.split(/\r?\n/).map(s => s.trim()).filter(Boolean)) content.append(node("li", line));
    }
    $("watch-reading").append(node("strong", watch.title), content);
    $("watch-reading").hidden = false;
  }
  $("focus").hidden = !highlights.length;
  $("highlights").replaceChildren(...highlights.map((item) => {
    const article = node("article");
    article.append(node("strong", item.title || modes[item.skill]), node("p", item.text));
    return article;
  }));
  if (task.report_path) {
    const base = "/api/tasks/" + encodeURIComponent(task.trace_id) + "/report.";
    $("report-json").href = base + "json"; $("report-md").href = base + "md";
    const narrative = reading?.summary || report?.narrative || "报告已归档。";
    const oldSourceMismatch = report?.source === "real" && /模拟(?:证据|市场数据|市场快照)/.test(narrative);
    const term = risk.features?.term_spread;
    let explanation = narrative;
    if (!reading && oldSourceMismatch && !risk.workbench) {
      explanation = "归档勘误：这份早期报告的模型文字误标了市场来源。输入快照为 AKShare 真实市场数据。请在市场风险分析中核对等级和触发依据。下载文件保留原始记录。";
    } else if (!reading && term?.ranking_basis === "change" && term.change_percentile === 1 && narrative.includes("第1.0百分位")) {
      explanation = "归档勘误：这份早期报告混淆了期限利差水平和日变化的历史分位。水平分位为 " + percent(term.inversion_percentile)
        + "，日变化分位为 " + percent(term.change_percentile) + "。分级依据为日变化。下载文件保留原始记录。";
    }
    $("narrative").textContent = explanation;
  }
}
function renderTask(task) {
  $("trace-id").textContent = task.trace_id;
  $("task-status").dataset.status = task.status;
  $("task-status").textContent = statuses[task.status] || task.status;
  $("task-metrics").textContent = [task.elapsed_ms != null ? fmt(task.elapsed_ms / 1000, 2) + " 秒" : "", task.tokens != null ? fmt(task.tokens) + " tokens" : ""].filter(Boolean).join(" · ");
  const info = taskInfo(task), r = task.result || {};
  const actualModels = [...new Set(r.model_calls?.map((c) => c.actual_model).filter(Boolean))];
  $("task-details").hidden = !task.inputs;
  const requested = task.inputs?.model;
  keyValues("task-details", [["行情快照", info.source], ["模型配置", info.model],
    ["请求型号", task.inputs?.model_name && task.inputs.model_name !== requested ? requested : ""],
    ["接口返回模型", actualModels.join("、") || (r.model_calls?.length && "未提供")], ["分析目标", info.goal],
    ["意图识别", r.intent], ["分析重点", r.highlights?.map((item) => item.title || modes[item.skill]).join("、")]]);
  renderPlan(task.plan);
}
async function readTask(view) {
  const task = await api(view.base);
  if (active === view && (!view.updated || !task.updated_at || task.updated_at >= view.updated)) {
    view.updated = task.updated_at;
    view.task = task;
    renderTask(task);
    renderEvents(view.events);
  }
  return task;
}
async function openTask(id, replay = false, run = null) {
  if (replay && (submitting || active?.running || desk.editing)) return;
  active?.stream?.close();
  clearTimeout(active?.timer);
  const view = { id, base: "/api/tasks/" + encodeURIComponent(id), events: new Map(), replay, run, running:true };
  if (replay) view.previous = active?.replay ? active.previous : active;
  active = view;
  if (replay) desk.beginReplay();
  setSubmitState();
  renderTask({ trace_id: id, status: "running" });
  renderEvents(view.events);
  async function follow() {
    if (active !== view) return;
    try {
      const [task, events] = await Promise.all([readTask(view), api(view.base + "/timeline")]);
      if (active !== view) return;
      for (const row of events) view.events.set(row.event_id, row);
      renderEvents(view.events);
      if (!["running", "queued"].includes(task.status)) {
        message("form-message", "");
        try { await desk.finishTask(task, view); }
        catch (e) {
          if (active === view) message("form-message", "结果读取失败，请从历史任务重新打开。" + e.message);
        }
        if (active !== view) return;
        view.running = false;
        setSubmitState();
        await loadHistory();
        return;
      }
      if (typeof EventSource === "undefined") { view.timer = setTimeout(follow, 1200); return; }
      const stream = new EventSource(view.base + "/events"); view.stream = stream;
      stream.addEventListener("trace", (ev) => {
        if (active !== view) return;
        const row = JSON.parse(ev.data);
        view.events.set(row.event_id, row); renderEvents(view.events);
        if (row.event_type === "plan") readTask(view).catch(() => {});
      });
      stream.addEventListener("done", () => { stream.close(); view.timer = setTimeout(follow, 50); });
      stream.onerror = () => { stream.close(); if (active === view) view.timer = setTimeout(follow, 1200); };
    } catch (err) {
      if (active !== view) return;
      view.retries = (view.retries || 0) + 1;
      if (view.retries <= 5) view.timer = setTimeout(follow, 700);
      else { view.running = false; message("form-message", "任务连接中断，请在历史任务中重新打开。"); setSubmitState(); $("task-status").textContent = "读取失败"; $("task-metrics").textContent = err.message + "。请从历史任务重新打开。"; }
    }
  }
  await follow();
}
async function loadHistory() {
  try {
    const list = await api("/api/tasks");
    $("history").replaceChildren(...(list.length ? list.map((t) => {
      const btn = node("button", null, "list-row");
      btn.type = "button";
      btn.dataset.trace = t.trace_id;
      btn.disabled = !!active?.running || submitting || desk.editing;
      const info = taskInfo(t);
      const context = node("span");
      context.append(node("strong", info.source), node("small", info.model));
      const date = node("span", t.created_at ? new Date(t.created_at).toLocaleString("zh-CN", { hour12: false }) : "");
      date.append(node("small", t.trace_id, "history-trace"));
      const state = node("span", statuses[t.status] || t.status, "tag");
      state.dataset.status = t.status;
      btn.append(context, date, state);
      btn.addEventListener("click", () => { openTask(t.trace_id, true); $("workspace").scrollIntoView(); });
      return btn;
    }) : [node("p", "暂无历史任务。", "empty")]));
  } catch (err) { $("history").replaceChildren(node("p", err.message, "notice")); }
}
const catalogs = {
  skills: {id: "skill-list", message: "skill-message", endpoint: "/api/skills", rows: new Map()},
  tools: {id: "tools", message: "gateway-message", endpoint: "/api/gateway/tools", rows: new Map()}
};
function itemTitle(type, id) {
  const row = catalogs[type].rows.get(id);
  return type === "skills" ? row?.name || modes[id] || id : row?.title || tools[id] || id;
}
function references(type, ids, conditions = {}) {
  if (!ids?.length) return null;
  const links = node("div", null, "references");
  for (const id of ids) {
    const available = catalogs[type].rows.has(id);
    const extra = available ? conditions[id] : "暂不可用";
    const button = node("button", [itemTitle(type, id), extra].filter(Boolean).join(" · "));
    button.title = id;
    button.type = "button";
    button.disabled = !available;
    button.addEventListener("click", () => {
      const item = $(type + "-" + id);
      if (!item) return;
      item.open = true;
      item.querySelector("summary").focus({preventScroll: true});
      item.scrollIntoView({block: "start"});
    });
    links.append(button);
  }
  return links;
}
function directoryEntry(type, id, row) {
  const isSkill = type === "skills";
  const details = node("details"), heading = node("summary"), body = node("div", null, "details");
  details.id = type + "-" + id;
  const code = isSkill && row.version ? id + " · v" + row.version : id;
  heading.append(node("strong", itemTitle(type, id)), node("code", code),
    node("span", (isSkill ? "职责 · " : "") + row.description));
  function block(label, value) {
    if (!value || (Array.isArray(value) && !value.length)) return;
    body.append(node("h3", label));
    if (value instanceof Node) body.append(value);
    else if (Array.isArray(value)) {
      const list = node(label === "执行流程" ? "ol" : "ul");
      list.append(...value.map((item) => node("li", item)));
      body.append(list);
    } else body.append(node("p", value));
  }
  if (isSkill) {
    block("适用场景", row.scenarios);
    block("组合 Skill", references("skills", row.includes));
    block("关联 MCP 工具", references("tools", row.tools, row.conditions));
  } else {
    block("所属服务", row.service);
    // 刷新 Skill 元数据后，正向与反向链接都使用同一份依赖关系。
    const skills = [...catalogs.skills.rows].filter(([, skill]) => skill.tools.includes(id)).map(([skill]) => skill);
    block("关联 Skill", references("skills", catalogs.skills.loaded ? skills : row.skills));
  }
  block("输入信息", row.inputs);
  block(isSkill ? "专业分析内容" : "业务功能", isSkill ? row.focus : row.features);
  block("执行流程", row.steps);
  block("输出内容", row.outputs);
  block("典型提问", row.examples);
  details.append(heading, body);
  return details;
}
function renderDirectories() {
  for (const [type, catalog] of Object.entries(catalogs)) {
    const list = $(catalog.id);
    const open = new Set([...list.querySelectorAll("details[open]")].map((el) => el.id));
    list.replaceChildren(...[...catalog.rows].map(([id, row]) => {
      const details = directoryEntry(type, id, row);
      details.open = open.has(details.id);
      return details;
    }));
  }
}
async function loadDirectory(type, refresh = false) {
  const catalog = catalogs[type];
  const isSkill = type === "skills";
  const button = $("refresh-" + type);
  button.disabled = true;
  message(catalog.message, "正在读取目录…");
  try {
    if (!isSkill && refresh) await api("/api/gateway/refresh", { method: "POST" });
    const rows = await api(catalog.endpoint, { cache: "no-store" });
    catalog.rows = new Map(rows.map((row) => [isSkill ? row.id : row.name, row]));
    catalog.loaded = true;
    message(catalog.message, catalog.rows.size + (isSkill ? " 项专业技能" : " 项可用工具"));
  } catch (err) {
    catalog.rows.clear();
    catalog.loaded = false;
    message(catalog.message, "目录暂不可用 · " + err.message);
  } finally {
    button.disabled = false;
    renderDirectories();
  }
}
function leaveReplay() {
  if (!active?.replay) return;
  active.stream?.close();
  clearTimeout(active.timer);
  active = active.previous;
  renderTask(active?.task || {trace_id:"—", status:"等待任务"});
  renderEvents(active?.events || new Map());
  message("form-message", "");
  desk.restore();
}

async function submit(event) {
  event.preventDefault();
  if ($("start-task").disabled || submitting || !desk.ready) return;
  const run = desk.draft();
  if (run.choice.provider === "local") return desk.preview(run);
  submitting = true;
  message("form-message", "正在创建任务…");
  setSubmitState();
  try {
    const {data_id, ...workbench} = run.request;
    const payload = {data_id, workbench, ...run.choice, goal:run.goal};
    const task = await api("/api/tasks", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    message("form-message", "已提交分析，可展开执行记录查看进度。");
    openTask(task.trace_id, false, run);
  } catch (err) { message("form-message", err.message); }
  finally { submitting = false; setSubmitState(); }
}
$("goal").addEventListener("input", setSubmitState);
$("back-desk").addEventListener("click", leaveReplay);
for (const part of ["year", "month", "day"]) $("trade-" + part).addEventListener("change", () => selectDate());
$("expiry").addEventListener("change", drawChart);
$("provider").addEventListener("change", () => selectProvider());
$("model").addEventListener("change", () => selectModel());
$("effort").addEventListener("change", () => {message("model-message", ""); setSubmitState();});
$("task-form").addEventListener("submit", submit);
for (const type of Object.keys(catalogs)) {
  $("refresh-" + type).addEventListener("click", () => loadDirectory(type, true));
  loadDirectory(type);
}
$("refresh-history").addEventListener("click", loadHistory);
if (window.ResizeObserver) new ResizeObserver(drawChart).observe($("iv-chart").parentElement);
else window.addEventListener("resize", drawChart);
for (const link of document.querySelectorAll("nav a")) {
  link.addEventListener("click", (ev) => {
    ev.preventDefault();
    const target = document.querySelector(link.hash);
    target.open = true;
    target.querySelector("summary").focus({preventScroll: true});
    target.scrollIntoView({block: "start"});
  });
}
desk.init();
const initialCatalog = loadModelDirectory().then(({catalog, overview}) => {
  const baseline = !overview.managed && catalog[0];
  applyModelCatalog(catalog, overview.selection || (baseline && {provider:baseline.provider,model:baseline.model}), overview.warning);
})
  .catch((e) => applyModelCatalog([], null, "读取模型配置失败，仅可本地试算。" + e.message));
initialCatalog.then(loadHistory);
