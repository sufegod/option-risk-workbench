"use strict";

const $ = (id) => document.getElementById(id);
const providers = { deepseek: "DeepSeek", kimi: "Kimi", gpt: "GPT" };
const modes = { comprehensive: "综合预警", surface: "波动率曲面", portfolio: "模拟持仓", report: "报告", auto: "自动选择" };
const tools = { market__get_iv_surface: "读取曲面", risk__assess_market: "评估风险", case__search_cases: "检索案例", report__save_report: "归档报告" };
const features = { iv_deviation: "IV 历史偏离", rr25_change: "RR25 偏斜变化", term_spread: "期限结构", curvature: "局部曲率", concentration: "Gamma／Vega 截面集中度" };
const directions = { above: "高于历史中位数", below: "低于历史中位数", call_wing: "认购翼", put_wing: "认沽翼", inverted: "近端倒挂", upward_term: "远期升水", flat: "期限平坦", slope_rise: "利差上升", slope_fall: "利差下降", bump: "局部凸起", dip: "局部下凹", high: "区域集中", atm: "平值" };
const caseLabels = { matched: "已匹配", no_match: "无匹配", unavailable: "服务不可用", unevaluable: "无正式等级", no_alert: "无预警", not_requested: "未请求", failed: "检索失败", denied: "调用拒绝", attempted: "检索中" };
const statuses = { queued: "已排队", running: "运行中", completed: "已完成", partial: "部分完成", failed: "失败", ok: "成功", skipped: "跳过", loaded: "已加载", accepted: "已校验", rejected: "已拒绝", denied: "已拒绝", started: "开始" };
const eventTypes = { task: "任务", step: "执行步骤", skill: "加载技能", plan: "规划", retry: "重试", case: "历史案例", tool: "网关调用", auth: "网关鉴权" };
const fmt = (v, digits = 3) => Number.isFinite(v) ? v.toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "缺失";
const percent = (v) => Number.isFinite(v) ? fmt(v * 100, 2) + "%" : "缺失";
const kind = (source) => ({ simulated: "模拟样本", real: "真实市场" }[source] || "来源未记录");
const snapURL = (id) => "/api/snapshots/" + encodeURIComponent(id);
let samples = [], snapshot = null, active = null, submitting = false;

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
  select.replaceChildren(...rows.map(([value, label, disabled]) => {
    const opt = new Option(label, value);
    opt.disabled = Boolean(disabled);
    return opt;
  }));
  const usable = rows.filter((r) => !r[2]);
  const picked = usable.find(([value]) => value === preferred) || usable[0];
  if (picked) select.value = picked[0];
}
function setSubmitState() {
  const configured = $("provider").selectedOptions[0] && !$("provider").selectedOptions[0].disabled;
  $("start-task").disabled = submitting || !configured || !$("sample").value;
}
async function loadSamples() {
  samples = await api("/api/samples");
  const preferred = samples.find((s) => s.scenario === "left") || samples[0];
  const dates = [...new Set(samples.map((s) => s.as_of))].sort().reverse();
  selectChoices("trade-date", dates.map((d) => [d, d]), preferred?.as_of);
  await selectDate(preferred?.data_id);
}
async function selectDate(preferred) {
  const dated = samples.filter((s) => s.as_of === $("trade-date").value);
  selectChoices("sample", dated.map((s) => [s.data_id, kind(s.source) + " · " + (s.label || s.as_of)]), preferred);
  await selectSample();
}
async function loadModels() {
  const rows = await api("/api/models");
  selectChoices("provider", rows.map((m) => [m.provider, (providers[m.provider] || m.provider) + (m.configured ? "" : "（未配置）"), !m.configured]), "deepseek");
  $("provider").title = rows.map((m) => (providers[m.provider] || m.provider) + " · " + m.model).join("\n");
  setSubmitState();
}
async function selectSample() {
  const id = $("sample").value;
  const sample = samples.find((s) => s.data_id === id);
  snapshot = null;
  $("expiry").replaceChildren();
  $("source-badge").textContent = sample ? kind(sample.source) : "无快照";
  $("source-badge").classList.toggle("simulated", sample?.source === "simulated");
  $("snapshot-link").hidden = !id;
  if (id) $("snapshot-link").href = snapURL(id);
  $("chart-caption").textContent = sample ? sample.as_of + " · " + (sample.label || kind(sample.source)) : "暂无数据";
  drawChart();
  message("chart-message", id ? "正在读取快照" : "暂无可选快照");
  setSubmitState();
  if (!id) return;
  try {
    const doc = await api(snapURL(id));
    if ($("sample").value !== id) return;
    snapshot = doc;
    const expires = [...new Set(doc.rows.map((r) => r.expiry).filter(Boolean))].sort();
    const daysFromAsOf = (d) => (Date.parse(d) - Date.parse(doc.as_of)) / 86400000;
    const nearest = [...expires].sort((a, b) => Math.abs(daysFromAsOf(a) - 30) - Math.abs(daysFromAsOf(b) - 30))[0];
    selectChoices("expiry", expires.map((d) => [d, d]), nearest);
    $("chart-caption").textContent = [doc.as_of, sample.label || kind(doc.source), doc.rows.length + " 条合约"].join(" · ");
    drawChart();
  } catch (err) {
    if ($("sample").value === id) message("chart-message", err.message);
  }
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
  if (!valid.length) { message("chart-message", "该到期日没有可绘制的 IV 观测值。"); return; }
  message("chart-message", "");
  const strikes = [...new Set(relevant.map((r) => r.strike))].sort((a, b) => a - b);
  const loX = strikes[0], hiX = strikes.at(-1), rawMin = Math.min(...valid.map((r) => r.iv)), rawMax = Math.max(...valid.map((r) => r.iv));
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
  canvas.setAttribute("aria-label", snapshot.as_of + "，到期日 " + $("expiry").value + "；横轴行权价（元），纵轴隐含波动率，" + percent(rawMin) + " 至 " + percent(rawMax));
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
  $("skills").replaceChildren(...[...new Set(rows.filter((e) => e.event_type === "skill").map((e) => e.summary))].map((s) => node("span", (modes[s] || s) + " Skill")));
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
  const extras = { iv_deviation: [loc.tenor_days && loc.tenor_days + "D", directions[loc.node] || loc.node],
    rr25_change: [loc.tenor_days && loc.tenor_days + "D"], term_spread: [f.shape && directions[f.shape], loc.short_days && loc.short_days + "D / " + loc.long_days + "D"],
    curvature: [loc.expiry, loc.strike && "K " + fmt(loc.strike)], concentration: [loc.greek, loc.region] };
  return [...new Set([directions[f.direction] || f.direction, ...(extras[name] || [])].filter(Boolean))].join(" · ") || "—";
}
function renderResult(task) {
  const result = task.result || {}, risk = result.risk, report = result.report;
  $("result-data").hidden = !risk;
  $("archived").hidden = !task.report_path;
  $("risk-level").dataset.grade = risk?.alert_level ?? "unknown";
  $("risk-level").textContent = risk ? (risk.alert_level == null ? "不可评估" : risk.alert_level + " 级") : "待分析";
  const inputs = task.inputs || {};
  $("result-meta").textContent = [inputs.as_of, inputs.source && kind(inputs.source), modes[result.mode || inputs.mode], result.model || task.model, result.error].filter(Boolean).join(" · ") || "等待量化结果。";
  if (!risk) return;
  const triggered = risk.triggers || [];
  $("triggers").textContent = "触发项 · " + (triggered.map((k) => features[k] || k).join("、") || (risk.alert_level == null ? "正式等级留空" : "无"));
  message("quality", risk.quality_flags?.length ? "质量标记 · " + risk.quality_flags.join("、") : "");
  $("features").replaceChildren(...Object.entries(features).map(([k, label]) => {
    const f = risk.features?.[k] || {};
    const value = k === "concentration" ? percent(f.value) : fmt(f.value, 5);
    const row = node("tr");
    for (const [text, css] of [[label], [value, "number"], [percent(f.percentile), "number"], [f.level == null ? "缺失" : f.level + " 级"], [featureLocation(k, f)]]) row.append(node("td", text, css));
    return row;
  }));
  const portfolio = risk.portfolio || {};
  const exposure = [["模拟持仓", (portfolio.positions || []).map((p) => p.contract_id + " × " + p.quantity + " 张").join("；") || "未提供"],
    ["组合 Gamma", fmt(portfolio.gamma)], ["组合 Vega", fmt(portfolio.vega)], ["情景损益", Number.isFinite(portfolio.scenario_pnl) ? fmt(portfolio.scenario_pnl, 2) + " 元" : "缺失"]];
  $("portfolio").replaceChildren(...exposure.flatMap(([k, v]) => [node("dt", k), node("dd", v)]));
  const c = result.case || {};
  $("case-status").textContent = caseLabels[c.status] || c.status || "未提供";
  $("cases").replaceChildren(node("p", c.reason || "", "muted"), ...(c.matches || []).map((m) => node("p", [m.as_of, features[m.indicator] || m.indicator, directions[m.direction] || m.direction, "分位距离 " + fmt(m.distance)].join(" · "), "case-entry")));
  if (task.report_path) {
    const base = "/api/tasks/" + encodeURIComponent(task.trace_id) + "/report.";
    $("report-json").href = base + "json"; $("report-md").href = base + "md";
    const narrative = report?.narrative || "报告已归档。";
    const oldSourceMismatch = report?.source === "real" && /模拟(?:证据|市场数据|市场快照)/.test(narrative);
    const term = risk.features?.term_spread;
    let explanation = narrative;
    if (oldSourceMismatch) {
      explanation = "归档勘误：这份早期报告的模型文字误标了市场来源。输入快照为 AKShare 真实市场数据。正式等级和触发依据见上表。下载文件保留原始记录。";
    } else if (term?.ranking_basis === "change" && term.change_percentile === 1 && narrative.includes("第1.0百分位")) {
      explanation = "归档勘误：这份早期报告混淆了期限利差水平和日变化的历史分位。水平分位为 " + percent(term.inversion_percentile)
        + "，日变化分位为 " + percent(term.change_percentile) + "。分级依据为日变化。下载文件保留原始记录。";
    }
    $("narrative").textContent = explanation;
    $("result-snapshot").href = snapURL(result.data_id || inputs.data_id);
  }
}
function renderTask(task) {
  $("trace-id").textContent = task.trace_id;
  $("task-status").dataset.status = task.status;
  $("task-status").textContent = statuses[task.status] || task.status;
  $("task-metrics").textContent = [task.elapsed_ms != null ? fmt(task.elapsed_ms / 1000, 2) + " 秒" : "", task.tokens != null ? fmt(task.tokens) + " tokens" : ""].filter(Boolean).join(" · ");
  renderPlan(task.plan);
  renderResult(task);
}
async function readTask(view) {
  const task = await api(view.base);
  if (active === view && (!view.updated || !task.updated_at || task.updated_at >= view.updated)) {
    view.updated = task.updated_at;
    renderTask(task);
  }
  return task;
}
async function openTask(id) {
  active?.stream?.close();
  clearTimeout(active?.timer);
  const view = { id, base: "/api/tasks/" + encodeURIComponent(id), events: new Map() };
  active = view;
  renderTask({ trace_id: id, status: "running" });
  renderEvents(view.events);
  async function follow() {
    if (active !== view) return;
    try {
      const [task, events] = await Promise.all([readTask(view), api(view.base + "/timeline")]);
      if (active !== view) return;
      for (const row of events) view.events.set(row.event_id, row);
      renderEvents(view.events);
      if (!["running", "queued"].includes(task.status)) { await loadHistory(); return; }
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
      else { $("task-status").textContent = "读取失败"; $("task-metrics").textContent = err.message; }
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
      btn.append(node("strong", (statuses[t.status] || t.status) + " · " + (providers[t.model] || t.model || "模型未记录")),
        node("small", (t.created_at ? new Date(t.created_at).toLocaleString("zh-CN", { hour12: false }) + " · " : "") + t.trace_id));
      btn.addEventListener("click", () => { openTask(t.trace_id); $("execution").scrollIntoView(); });
      return btn;
    }) : [node("p", "暂无历史任务。", "empty")]));
  } catch (err) { $("history").replaceChildren(node("p", err.message, "notice")); }
}
async function loadTools(refresh = false) {
  $("refresh-tools").disabled = true;
  try {
    if (refresh) await api("/api/gateway/refresh", { method: "POST" });
    const list = await api("/api/gateway/tools");
    $("gateway-message").textContent = list.length + " 项可用工具";
    $("tools").replaceChildren(...list.map((tool) => {
      const row = node("div", null, "list-row");
      row.append(node("strong", tools[tool.name] || tool.name), node("small", tool.name));
      return row;
    }));
  } catch (err) { $("tools").replaceChildren(); $("gateway-message").textContent = err.message; }
  finally { $("refresh-tools").disabled = false; }
}
async function submit(event) {
  event.preventDefault();
  if (submitting) return;
  message("form-message", "正在创建任务…"); submitting = true; setSubmitState();
  try {
    const payload = { data_id: $("sample").value, provider: $("provider").value, goal: $("goal").value.trim(), mode: $("mode").value };
    if (!payload.goal) throw new Error("请填写分析目标。");
    const task = await api("/api/tasks", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    message("form-message", "任务已提交，可在执行记录中查看进度。");
    openTask(task.trace_id);
    $("execution").scrollIntoView({ block: "start" });
  } catch (err) { message("form-message", err.message); }
  finally { submitting = false; setSubmitState(); }
}
$("trade-date").addEventListener("change", () => selectDate());
$("sample").addEventListener("change", selectSample);
$("expiry").addEventListener("change", drawChart);
$("provider").addEventListener("change", setSubmitState);
$("task-form").addEventListener("submit", submit);
$("refresh-tools").addEventListener("click", () => loadTools(true));
$("refresh-history").addEventListener("click", loadHistory);
if (window.ResizeObserver) new ResizeObserver(drawChart).observe($("iv-chart").parentElement);
else window.addEventListener("resize", drawChart);
Promise.all([loadSamples(), loadModels()]).catch((e) => message("form-message", e.message));
loadHistory(); loadTools();
