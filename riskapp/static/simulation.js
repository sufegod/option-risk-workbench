"use strict";

// 模拟板块按需载入。预览、冻结输入和回归分开，普通预览不会写入历史任务。
const sim = (() => {
  let enabled = false, catalog = null, state = null, editing = false, batchBusy = false, batchVisible = false;
  let custom = null;
  const severity = { standard: "标准", light: "轻度", medium: "中度", strong: "重度" };
  const status = { normal: "正常", notice: "提示", breach: "超限", unavailable: "不可评估" };
  const signed = (v, d = 2) => Number.isFinite(v) ? (v > 0 ? "+" : "") + fmt(v || 0, d) : "缺失";
  const shock = (v) => Number.isFinite(v) ? signed(v * 100, 4) : "缺失";
  const money = (v) => Number.isFinite(v) ? signed(v) + " 元" : "缺失";
  const direction = (p) => p.side === "P" ? "认沽" : "认购";
  const post = (url, data) => api("/api/simulation/" + url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data)
  });

  function label(item) {
    return [item.scenario, item.scenario_name, item.strength !== "standard" && severity[item.strength],
      item.portfolio, item.portfolio_name, item.custom && "临时副本"].filter(Boolean).join(" · ");
  }
  function config(quantities) {
    return { scenario: $("sim-scenario").value, strength: $("sim-strength").value, portfolio: $("sim-portfolio").value, quantities };
  }
  function showStrength() {
    const item = catalog.scenarios.find((x) => x.id === $("sim-scenario").value);
    selectChoices("sim-strength", item.strengths.map((s) => [s, severity[s]]), "strong");
    $("sim-strength").disabled = item.strengths.length === 1;
  }
  function updateButtons() {
    const busy = submitting || state?.loading;
    $("sim-batch").disabled = !catalog || batchBusy;
    $("sim-batch").textContent = batchBusy ? "回归中…" : "批量回归";
    for (const id of ["sim-edit", "sim-apply", "sim-cancel", "sim-reset"]) $(id).disabled = !!busy;
    $("sim-edit").hidden = editing;
    $("sim-apply").hidden = $("sim-cancel").hidden = $("edit-help").hidden = !editing;
    $("sim-reset").disabled ||= !editing && !snapshot?.simulation?.custom;
    for (const id of ["sim-scenario", "sim-portfolio"]) $(id).disabled = submitting || editing || !catalog;
    $("sim-strength").disabled = submitting || editing || $("sim-strength").options.length < 2;
    $("sim-guide").textContent = editing ? "请先在持仓明细中应用调整或取消编辑。" :
      "单次分析调用模型，批量回归仅使用本地标准用例。";
  }
  async function load() {
    const ticket = ++snapshotRequest;
    snapshot = state = null;
    editing = false;
    setSubmitState();
    selectChoices("expiry", []);
    $("sim-retry").hidden = $("snapshot-link").hidden = $("retry-snapshot").hidden = true;
    $("source-badge").textContent = "模拟数据";
    $("source-badge").classList.add("simulated");
    $("chart-caption").textContent = "正在读取模拟行情…";
    $("iv-chart").setAttribute("aria-label", "等待模拟行情");
    $("sim-holdings").hidden = $("sim-surface").hidden = true;
    message("sim-error", "");
    message("chart-message", "正在读取模拟行情…");
    drawChart();
    showSnapshotDifference();
    try {
      if (!catalog) {
        const list = await api("/api/simulation/catalog");
        if (!enabled || ticket !== snapshotRequest) return;
        if (!list.scenarios?.length || !list.portfolios?.length) throw new Error("模拟场景或持仓清单为空。");
        catalog = list;
        selectChoices("sim-scenario", list.scenarios.map((x) => [x.id, "【模拟】" + x.id + " " + x.name]), "S02");
        selectChoices("sim-portfolio", list.portfolios.map((x) => [x.id, "【模拟持仓】" + x.id + " " + x.name]), "P02");
        showStrength();
        updateButtons();
      }
      const choice = config(custom);
      const scenario = catalog.scenarios.find((x) => x.id === choice.scenario);
      const portfolio = catalog.portfolios.find((x) => x.id === choice.portfolio);
      $("sim-description").textContent = scenario.description;
      $("sim-preset").textContent = choice.portfolio + " · " + portfolio.name;
      const [result, standard] = await Promise.all([post("preview", choice),
        custom ? post("preview", config(null)) : null]);
      if (!enabled || ticket !== snapshotRequest) return;
      const doc = result.snapshot;
      if (doc?.source !== "simulated" || !doc.rows?.length || !result.portfolio?.positions?.length ||
          ["scenario", "strength", "portfolio"].some((k) => doc.simulation?.[k] !== choice[k]))
        throw new Error("模拟预览与选择不匹配。");
      const expiries = [...new Set(doc.rows.map((r) => r.expiry))].sort();
      const days = (d) => Math.round((Date.parse(d) - Date.parse(doc.as_of)) / 86400000);
      const peak = (d) => Math.max(...doc.rows.filter((r) => r.expiry === d).map((r) => Math.abs(r.iv_shock)));
      const nearest = [...expiries].sort((a, b) => peak(b) - peak(a) || Math.abs(days(a) - 30) - Math.abs(days(b) - 30))[0];
      selectChoices("expiry", expiries.map((d) => [d, days(d) + " 天 · " + d]), nearest);
      state = {choice, portfolio: result.portfolio, preset: standard?.portfolio || result.portfolio, description: portfolio.description};
      snapshot = doc;
      $("sim-holdings").hidden = $("sim-surface").hidden = false;
      drawMatrix(expiries, days);
      refreshHoldings();
      drawChart();
    } catch (e) {
      if (ticket !== snapshotRequest) return;
      state = snapshot = null;
      $("sim-retry").hidden = false;
      $("sim-holdings").hidden = $("sim-surface").hidden = true;
      $("chart-caption").textContent = "模拟数据暂不可用";
      message("sim-error", "无法加载模拟数据，请确认新版服务已启动。" + e.message);
      message("chart-message", "等待重新读取");
    } finally { if (ticket === snapshotRequest) setSubmitState(); }
  }
  function switchPage(useSim, initial = false) {
    if (enabled === useSim && !initial) return;
    enabled = useSim;
    custom = null;
    ++snapshotRequest;
    state = snapshot = null;
    editing = false;
    $("workspace-title").textContent = enabled ? "模拟预警测试" : "期权风险分析";
    $("settings-title").textContent = enabled ? "模拟测试设置" : "分析设置";
    $("chart-heading").textContent = enabled ? "模拟与正常 IV 对比" : "隐含波动率曲线";
    $("run-label").textContent = enabled ? "运行模拟分析" : "运行分析";
    for (const id of ["market-link", "sim-link"]) {
      if ((id === "sim-link") === enabled) $(id).setAttribute("aria-current", "page");
      else $(id).removeAttribute("aria-current");
    }
    $("workspace").classList.toggle("simulating", enabled);
    $("market-controls").hidden = enabled;
    for (const input of $("market-controls").querySelectorAll("select")) input.disabled = enabled || !input.options.length;
    for (const id of ["sim-controls", "sim-guide", "sim-batch", "sim-key"]) $(id).hidden = !enabled;
    $("sim-regression").hidden = !enabled || !batchVisible;
    $("sim-holdings").hidden = $("sim-surface").hidden = true;
    message("form-message", "");
    message("edit-error", "");
    if (enabled) load();
    else if (samples.length) selectSample();
    else if (!initial) loadSamples().catch((e) => message("form-message", e.message));
  }
  function drawMatrix(expiries, days) {
    const strikes = [...new Set(snapshot.rows.map((r) => r.strike))].sort((a, b) => a - b);
    const head = node("div", null, "matrix-row matrix-head");
    head.append(node("span", "期限"), ...strikes.map((x) => node("span", x.toFixed(2))));
    const grid = $("sim-grid");
    grid.style.setProperty("--strikes", strikes.length);
    grid.replaceChildren(head);
    const max = Math.max(...snapshot.rows.map((p) => Math.abs(p.iv_shock)), .000001);
    for (const d of expiries) {
      const row = node("button", null, "matrix-row");
      row.type = "button";
      row.dataset.expiry = d;
      row.append(node("b", days(d) + " 天"));
      const description = [days(d) + " 天"];
      for (const k of strikes) {
        const points = snapshot.rows.filter((p) => p.expiry === d && p.strike === k);
        const peak = points.sort((a, b) => Math.abs(b.iv_shock) - Math.abs(a.iv_shock))[0]?.iv_shock;
        const cell = node("span", peak === 0 ? "·" : fmt(peak * 100, 3));
        cell.title = k + " 元 · " + points.map((p) => direction(p) + " " + shock(p.iv_shock)).join(" / ");
        if (peak) cell.style.background = "rgba(238, 177, 77, " + (.10 + .38 * Math.abs(peak) / max) + ")";
        description.push(cell.title);
        row.append(cell);
      }
      row.setAttribute("aria-label", description.join("，"));
      row.addEventListener("click", () => { $("expiry").value = d; drawChart(); });
      grid.append(row);
    }
  }
  function compareChart(ctx, relevant, x, y) {
    for (const btn of $("sim-grid").querySelectorAll("button")) btn.setAttribute("aria-pressed", String(btn.dataset.expiry === $("expiry").value));
    const changed = relevant.filter((r) => Math.abs(r.iv_shock) > 1e-9);
    const summary = changed.length ? "当前期限 " + changed.length + " 份合约受冲击" : "当前期限无 IV 变化";
    $("chart-caption").textContent = snapshot.as_of + " · " + snapshot.simulation.scenario_name + " · " + summary;
    ctx.save();
    for (const [side, color] of [["C", "#a8e7c0"], ["P", "#f2bf6c"]]) {
      const rows = relevant.filter((r) => r.side === side && Number.isFinite(r.base_iv) && Number.isFinite(r.iv))
        .sort((a, b) => a.strike - b.strike);
      if (!rows.some((r) => r.iv_shock)) continue;
      ctx.beginPath();
      for (const r of rows) ctx.lineTo(x(r.strike), y(r.iv));
      for (const r of rows.slice().reverse()) ctx.lineTo(x(r.strike), y(r.base_iv));
      ctx.closePath();
      ctx.fillStyle = color + "2a";
      ctx.fill();
      ctx.beginPath();
      for (const r of rows) ctx.lineTo(x(r.strike), y(r.base_iv));
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.8;
      ctx.setLineDash([5, 5]);
      ctx.stroke();
    }
    ctx.restore();
    return summary;
  }
  function metric(name, value, style) {
    const cell = node("div");
    cell.append(node("span", name), node("strong", value, style));
    return cell;
  }
  function summary(p, simulation, preset) {
    const box = node("div", null, "sim-stats");
    box.dataset.status = p.status;
    const decision = metric("模拟风控提示", status[p.status] || "不可评估", "sim-status");
    const stats = node("div", null, "sim-numbers");
    const pnl = p.scenario_pnl;
    stats.append(decision, metric("一阶情景损益（元）", signed(pnl), pnl < 0 ? "sim-loss" : ""),
      metric("预算使用率", percent(p.usage)), metric("组合 Gamma", fmt(p.gamma, 2)), metric("组合 Vega", fmt(p.vega, 2)));
    const meter = node("div", null, "budget-bar");
    const fill = node("span");
    fill.style.width = Math.min(100, Math.max(0, 100 * (p.usage || 0))) + "%";
    meter.style.setProperty("--notice", percent(p.notice_at));
    meter.append(fill);
    const policy = node("div", null, "sim-policy");
    policy.append(node("span", "教学预算 " + fmt(p.budget) + " 元 · " + percent(p.notice_at) + " 提示，100% 超限"),
      node("span", (p.reasons || []).join(" ")));
    box.append(stats, meter, policy);
    if (simulation.degraded || p.degraded) {
      const detail = (simulation.scenario === "S09" ? "市场 Gamma 数据不完整，综合等级留空。"
        : "部分指标缺失，仅列出可算项。") + (p.limitation || "");
      box.append(node("p", "【降级数据】" + detail, "notice"));
    }
    if (simulation.custom && preset) {
      box.append(node("p", "相对预设组合，损益变化 " + money(Number.isFinite(pnl) && Number.isFinite(preset.scenario_pnl) ?
        pnl - preset.scenario_pnl : null) + " · 风控提示由“" + status[preset.status] + "”变为“" + status[p.status] + "”。", "custom-diff"));
    }
    return box;
  }
  function table(title, headings, rows) {
    const wrap = node("div", null, "table-wrap sim-table");
    wrap.tabIndex = 0;
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-label", title + "，可左右滚动");
    const t = node("table");
    t.setAttribute("aria-label", title);
    const tr = t.createTHead().insertRow();
    for (const h of headings) tr.append(node("th", h));
    const body = t.createTBody();
    for (const {cells, style} of rows) {
      const row = body.insertRow();
      row.className = style || "";
      for (const cell of cells) {
        const td = row.insertCell();
        if (cell instanceof Node) td.append(cell);
        else td.textContent = cell;
      }
    }
    wrap.append(t);
    return wrap;
  }
  function legs(p, edit = false) {
    const amounts = p.positions.map((v) => {
      const side = direction(v) + " " + fmt(v.strike) + " 元";
      const col = node("span", v.contract_id);
      col.append(node("small", v.expiry + " · " + v.days + " 天"));
      const qty = node("span", v.quantity === 0 ? "已移除" : (v.quantity > 0 ? "买入 " : "卖出 ") + fmt(Math.abs(v.quantity)));
      if (edit) {
        const input = node("input");
        input.type = "number"; input.min = -10000; input.max = 10000; input.step = 1;
        input.required = true; input.value = v.quantity;
        input.setAttribute("aria-label", v.contract_id + " 持仓张数");
        qty.replaceChildren(input);
      }
      const iv = node("span", percent(v.iv));
      iv.append(node("small", "基准 " + percent(v.base_iv)));
      const effect = node("span", signed(v.scenario_pnl), v.scenario_pnl < 0 ? "sim-loss" : "");
      if (p.main_contributors?.includes(v.contract_id)) effect.append(node("small", "主要贡献"));
      return {cells: [col, side, qty, fmt(v.multiplier), iv, shock(v.iv_shock), fmt(v.gamma, 2), fmt(v.vega, 2), effect],
        style: v.quantity && v.iv_shock ? "affected" : ""};
    });
    return table("模拟持仓逐笔明细", ["模拟合约与到期日", "类型与行权价", edit ? "张数（带符号）" : "持仓（张）",
      "乘数", "模拟 IV", "变化（百分点）", "Gamma 敞口", "Vega 敞口", "损益（元）"], amounts);
  }
  function buckets(p) {
    const block = node("details", null, "sim-buckets");
    block.append(node("summary", "按期限与行权价查看风险贡献"));
    const rows = (p.buckets || []).map((b) => ({
      cells: [b.bucket, b.count, fmt(b.gamma, 2), percent(b.gamma_share), fmt(b.vega, 2), percent(b.vega_share), signed(b.scenario_pnl)]
    }));
    block.append(table("模拟持仓分区贡献", ["期限与行权价区域", "持仓笔数", "净 Gamma", "绝对 Gamma 占比", "净 Vega", "绝对 Vega 占比", "损益（元）"], rows),
      node("p", "各区域占比按持仓腿的绝对敏感度汇总。市场截面按标准合约等权统计，两种口径分别展示。", "hint"));
    return block;
  }
  function refreshHoldings() {
    const {portfolio, preset, description} = state, simulation = snapshot.simulation;
    $("sim-preview").replaceChildren(node("p", description, "muted"), summary(portfolio, simulation, preset));
    $("sim-lines").replaceChildren(legs(portfolio, editing), buckets(portfolio));
    $("sim-custom").hidden = !simulation.custom;
    $("source-badge").textContent = simulation.degraded ? "模拟 · 降级数据" : "模拟数据";
    message("edit-error", "");
    showSnapshotDifference();
    setSubmitState();
  }
  function editMode(value) {
    editing = value;
    refreshHoldings();
    if (editing) $("sim-lines").querySelector("input").focus();
  }
  async function apply(reset) {
    if (state?.loading) return;
    const inputs = [...$("sim-lines").querySelectorAll("input")];
    let values = null;
    if (!reset) {
      if (inputs.some((el) => !el.reportValidity())) return;
      values = inputs.map((el) => Number(el.value));
      if (values.every((x) => !x)) { message("edit-error", "请至少保留一笔非零持仓。"); return; }
      if (values.every((x, i) => state.preset.positions[i].quantity === x)) values = null;
    }
    const draft = state;
    draft.loading = true;
    inputs.forEach((input) => input.disabled = true);
    setSubmitState();
    message("edit-error", "");
    const choice = config(values);
    try {
      const result = await post("preview", choice);
      if (state !== draft) return;
      snapshot = result.snapshot;
      draft.portfolio = result.portfolio;
      draft.choice = choice;
      custom = values;
      editing = false;
      refreshHoldings();
    } catch (e) {
      if (state === draft) message("edit-error", e.message);
    } finally {
      inputs.forEach((input) => input.disabled = false);
      draft.loading = false;
      if (state === draft) setSubmitState();
    }
  }
  function checks(rows) {
    const level = (r) => r.level == null ? "留空" : r.level + " 级";
    const checks = rows.map((row) => {
      const item = node("span", row.id + " · " + row.scenario + " " + row.scenario_name +
        (row.strength === "standard" ? "" : " · " + severity[row.strength]));
      item.append(node("small", row.portfolio + " · " + row.portfolio_name));
      if (row.degraded) item.append(node("small", "【降级数据】", "sim-loss"));
      const compare = (r) => node("span", level(r) + " / " + status[r.status]);
      const expected = compare(row.expected), actual = compare(row.actual);
      const triggers = (r) => "触发 " + (r.triggers?.map((v) => features[v] || v).join("、") || "无");
      expected.append(node("small", triggers(row.expected)));
      actual.append(node("small", triggers(row.actual)));
      const ok = node("span", row.passed ? "通过" : "未通过", row.passed ? "tag" : "tag sim-loss");
      if (!row.passed) ok.title = row.errors.join("、");
      const outcome = node("div");
      outcome.append(ok);
      if (row.errors.length) outcome.append(node("small", row.errors.join("、")));
      const pnl = node("span", money(row.actual.scenario_pnl));
      if ("scenario_pnl" in row.expected) pnl.append(node("small", "预期 " + money(row.expected.scenario_pnl)));
      return {cells: [item, expected, actual, pnl, outcome], style: row.passed ? "" : "affected"};
    });
    return table("模拟用例对照", ["模拟场景与持仓", "预期市场 / 持仓", "实际市场 / 持仓", "情景损益", "验证"], checks);
  }
  function renderResult(risk) {
    const item = risk?.simulation, p = risk?.portfolio;
    const root = $("sim-impact");
    root.hidden = !item;
    root.replaceChildren();
    if (!item) return;
    root.append(node("h3", "模拟持仓影响评估 · " + label(item)), summary(p, item));
    const detail = node("details", null, "sim-buckets");
    detail.append(node("summary", "查看本次任务的模拟持仓明细"), legs(p));
    root.append(detail, buckets(p));
    if (item.check) root.append(node("h3", "标准用例验证"), checks([item.check]));
    else root.append(node("p", item.custom ? "临时试算不计入标准回归。" : "该搭配未纳入标准回归，按实际模拟结果展示。", "hint"));
  }
  async function regression() {
    if (batchBusy) return;
    batchBusy = batchVisible = true;
    $("sim-close").disabled = true;
    $("sim-regression").hidden = false;
    $("sim-batch-rows").replaceChildren();
    updateButtons();
    message("sim-progress", "正在本地核验所有标准用例，当前临时调整不计入回归。");
    $("sim-regression").scrollIntoView({block: "start"});
    try {
      const suite = await post("regression", {});
      const stats = node("div", null, "sim-numbers batch-stats");
      stats.append(metric("标准用例", suite.total), metric("通过", suite.passed), metric("未通过", suite.failed, suite.failed ? "sim-loss" : ""),
        metric("误报", suite.false_positives), metric("漏报", suite.false_negatives));
      const filters = node("div", null, "sim-filters");
      const scenario = node("select"), portfolio = node("select"), failedOnly = node("input");
      failedOnly.type = "checkbox";
      const label = node("label");
      label.append(failedOnly, node("span", "仅看未通过"));
      const count = node("span", null, "hint"), results = node("div");
      for (const [select, list, title] of [[scenario, catalog.scenarios, "场景"], [portfolio, catalog.portfolios, "持仓"]]) {
        select.setAttribute("aria-label", "按模拟" + title + "筛选");
        select.append(new Option("全部" + title, ""), ...list.map((x) => new Option(x.id + " " + x.name, x.id)));
      }
      function filter() {
        const shown = suite.rows.filter((r) => (!scenario.value || scenario.value === r.scenario)
          && (!portfolio.value || portfolio.value === r.portfolio) && (!failedOnly.checked || !r.passed));
        count.textContent = "显示 " + shown.length + " / " + suite.total + " 组";
        results.replaceChildren(shown.length ? checks(shown) : node("p", "没有符合筛选条件的用例。", "muted"));
      }
      filters.append(scenario, portfolio, label, count);
      filters.addEventListener("change", filter);
      $("sim-batch-rows").append(stats, filters, results);
      filter();
      message("sim-progress", [suite.suite, "通过率 " + percent(suite.passed / suite.total),
        "按冻结预设比对，误报及漏报按市场和持仓分别计数。"].join(" · "));
    } catch (e) { message("sim-progress", "回归未完成。" + e.message); }
    finally {
      batchBusy = false;
      $("sim-close").disabled = false;
      updateButtons();
    }
  }
  async function freeze() {
    const current = state;
    const doc = await post("snapshot", current.choice);
    if (current !== state || !enabled) throw new Error("已离开本次模拟预览，请重新提交。");
    if (!doc.data_id) throw new Error("未能保存模拟任务快照。");
    snapshot.data_id = doc.data_id;
    return doc.data_id;
  }
  function init() {
    $("sim-scenario").addEventListener("change", () => { showStrength(); load(); });
    $("sim-strength").addEventListener("change", load);
    $("sim-portfolio").addEventListener("change", () => { custom = null; load(); });
    $("sim-edit").addEventListener("click", () => editMode(true));
    $("sim-cancel").addEventListener("click", () => editMode(false));
    $("sim-apply").addEventListener("click", () => apply(false));
    $("sim-reset").addEventListener("click", () => apply(true));
    $("sim-retry").addEventListener("click", load);
    $("sim-batch").addEventListener("click", regression);
    $("sim-close").addEventListener("click", () => {
      batchVisible = false; $("sim-regression").hidden = true; $("sim-batch").focus();
    });
    window.addEventListener("hashchange", () => {
      if (location.hash === "#simulation") switchPage(true);
      else if (location.hash === "#workspace" || !location.hash) switchPage(false);
    });
    switchPage(location.hash === "#simulation", true);
  }
  return { init, get enabled() { return enabled; }, get ready() { return state && !editing && !state.loading; },
    freeze, compareChart, renderResult, updateButtons, label };
})();
