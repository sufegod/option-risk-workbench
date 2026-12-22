"use strict";

// 三个视图共享一种市场来源。历史叠加结果仅在回放原始档案时展示。
const desk = (() => {
  const ids = ["market", "position", "cases"];
  const severity = { standard: "", light: "轻度", medium: "中度", strong: "重度" };
  const signed = (v, d = 2) => Number.isFinite(v) ? (v > 0 ? "+" : "") + fmt(v || 0, d) : "—";
  const yuan = v => Number.isFinite(v) ? (v > 0 ? "+" : "") + (v || 0).toLocaleString("zh-CN", {minimumFractionDigits:2, maximumFractionDigits:2}) : "—";
  const grade = (n) => n == null ? "不可评估" : n + " 级";
  const join = (values) => values.filter(Boolean).join(" · ");
  const labels = (keys) => (keys || []).map((k) => features[k] || k).join("、");
  let catalog = {portfolios: [], scenarios: []};
  let selected = null, current = null, visible = null, custom = null, editing = false, replay = false;
  let initialized = false, dateError = "", activeTab = "market";
  let pendingPreview = null;
  const portfolio = () => catalog.portfolios.find((p) => p.id === $("sim-portfolio").value);
  const scenario = () => catalog.scenarios.find((s) => s.id === $("sim-scenario").value);
  const simulated = () => $("source-simulated").checked;

  function sourceState() {
    const sim = simulated();
    $("market-controls").hidden = $("market-controls").disabled = sim;
    $("simulation-controls").hidden = $("simulation-controls").disabled = !sim;
    dateHint();
  }

  function describe(book) {
    return join([book.portfolio ? "【模拟持仓】" + book.portfolio : "未导入持仓", book.quantities && "自定义张数",
      book.scenario && "【历史叠加】" + book.scenario + (severity[book.strength] || "")]);
  }
  function legacyName(s) {
    return join([s.scenario, s.scenario_name, severity[s.strength], s.portfolio && "【模拟持仓】" + s.portfolio,
      s.portfolio_name, s.custom && "自定义张数"]);
  }
  function choose(tab) {
    activeTab = tab;
    for (const key of ids) {
      $("tab-" + key).setAttribute("aria-pressed", String(tab === key));
      $(key + "-panel").hidden = tab !== key;
    }
    if (tab === "market") drawChart();
    if (tab === "cases" && !searched) search();
  }
  function dateHint() {
    message("date-message", initialized && !dateError && !simulated() && !selected
      ? ($("trade-month").value ? "请重新选择有效交易日" : "请选择交易月和交易日") : "");
    if (initialized) {
      message("preview-error", simulated() ? "" : dateError);
      $("retry-snapshot").hidden = !dateError || simulated();
    }
  }
  function selectSample(sample) {
    selected = sample;
    if (sample) dateError = "";
    initialized = true;
    dateHint();
    setSubmitState();
  }
  function draft() {
    // 每次提交均使用同一份不可变输入，切换来源时不带上另一来源的参数。
    const request = {portfolio: portfolio()?.id || null, quantities: custom,
      ...(simulated() ? {market:"simulated", scenario:scenario()?.id, strength:$("sim-strength").value || "standard"}
                      : {market:"real", data_id:selected?.data_id})};
    const choice = workbenchChoice();
    const goal = choice?.provider === "local" ? "" : $("goal").value.trim();
    return {request, choice, goal, key: JSON.stringify([request, choice, goal])};
  }
  function waiting(busy) {
    $("result").dataset.ready = "false";
    $("result").setAttribute("aria-busy", "false");
    $("desk-state").textContent = busy ? "正在分析已提交的条件" : "选择条件后，点击“运行分析”";
    summary("market", busy ? "分析中…" : "待分析", "运行后查看五项风险指标");
    summary("position", portfolio() ? "待分析" : "未导入持仓", portfolio() ? "【模拟持仓】" + portfolio().id : "可选择模拟组合");
    summary("cases", "可浏览", "查看真实历史预警");
  }
  function lockControls() {
    const tracking = submitting || !!active?.running;
    const busy = tracking || !!pendingPreview;
    $("main-controls").disabled = submitting || editing || !initialized;
    $("retry-snapshot").disabled = busy || editing;
    $("sim-edit").hidden = !portfolio() || editing || replay;
    $("position-edit").hidden = $("sim-edit").hidden ||
      portfolio()?.id !== (visible?.risk.workbench || visible?.risk.simulation)?.portfolio;
    $("sim-edit").disabled = $("position-edit").disabled = busy;
    $("sim-custom").hidden = !custom;
    $("draft-editor").hidden = !editing;
    for (const button of $("records").querySelectorAll("button[data-replay]")) button.disabled = busy || editing || linkState.offline;
    if (!initialized) return;
    if (!visible && !replay) waiting(busy);
    const key = draft().key;
    const changed = current && current.run.key !== key;
    window.reportQA?.stale(!replay && changed);
    let hint = changed ? "分析条件已变更。下方保留上次结果，点击“运行分析”后更新。" : "";
    if (busy) hint = active?.run && active.running && active.run.key !== key
      ? "条件已再次变更。运行中的任务完成后可在任务记录中查看。" : current ? "分析中，下方仍为上次结果。" : "";
    message("draft-message", replay ? "" : hint);
  }
  function setStrength() {
    const option = scenario();
    const levels = option?.strengths || ["standard"];
    selectChoices("sim-strength", levels.map((k) => [k, severity[k] || "标准"]), "strong");
    $("strength-controls").hidden = levels.length <= 1;
    $("sim-scenario").title = option?.description || "";
    $("sim-strength").title = option?.strength_labels?.[$("sim-strength").value] || "";
  }
  function summary(id, title, sub = "") {
    $(id + "-answer").textContent = title;
    $(id + "-sub").textContent = sub;
  }
  function validate(doc, request) {
    const sim = request.market === "simulated";
    const b = sim ? doc.risk?.simulation : doc.risk?.workbench;
    if (!b || doc.snapshot?.source !== request.market || b.portfolio !== request.portfolio || doc.risk.scenario ||
        (sim ? b.scenario !== request.scenario || b.strength !== request.strength || doc.risk.workbench
             : b.base_data_id !== request.data_id || doc.snapshot.as_of !== selected?.as_of || doc.risk.simulation) ||
        JSON.stringify(b.quantities ?? null) !== JSON.stringify(request.quantities) ||
        (request.quantities && JSON.stringify(doc.risk.portfolio.positions.map(l=>l.quantity)) !== JSON.stringify(request.quantities)))
      throw new Error("返回结果与提交的市场或持仓条件不一致。");
  }
  function publish(doc) {
    if (replay) return;
    if (doc.run.key !== draft().key) {
      message("form-message", doc.task ? "运行中已修改条件。本次结果可在任务记录中查看。" : "条件已修改，未展示先前的试算。");
      return;
    }
    if (doc.run.mayReplace && !doc.run.mayReplace()) {
      message("form-message", doc.task ? "当前问答有新内容，已保留原报告。本次分析请到任务记录中查看。" :
        "当前问答有新内容，已保留原报告。");
      return;
    }
    validate(doc, doc.run.request);
    current = doc;
    message("form-message","");
    present(doc);
  }
  function present(doc) {
    metricSheet.close();
    renderResult(doc?.task || {});
    window.reportQA?.present(doc?.task, replay);
    if (doc) show(doc, replay ? "历史回放" : doc.task ? "任务结果" : "本地试算");
    else {
      visible = snapshot = null;
      setSubmitState();
    }
  }
  async function preview(run) {
    pendingPreview = run;
    message("form-message", "正在本地试算…");
    setSubmitState();
    try {
      const data = await api("/api/desk/preview", {
        method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(run.request)
      });
      if (pendingPreview === run) publish({...data, run});
    } catch (err) {
      if (pendingPreview === run) message("form-message", err.message);
    } finally {
      if (pendingPreview === run) {
        pendingPreview = null;
        setSubmitState();
      }
    }
  }
  function beginReplay() {
    // 即使先返回工作台再收到旧响应，也不得改写结果、提示或后续试算的状态。
    pendingPreview = null;
    window.reportQA?.reset();
    replay = true;
    $("replay").hidden = false;
    $("replay-state").textContent = "正在读取任务记录…";
    message("form-message", "");
  }
  function restore() {
    replay = false;
    $("replay").hidden = true;
    present(current);
  }
  async function finishTask(task, view) {
    if (active !== view) return;
    const risk = task.result?.risk;
    if (!risk || !["completed", "partial"].includes(task.status) || (!view.replay && !task.report_path)) {
      const reason = task.result?.error || "任务没有可用的风险结果。";
      if (view.replay) $("replay-state").textContent = "历史回放 · " + reason;
      else message("form-message", reason + (current ? " 下方仍为上次结果。" : ""));
      return;
    }
    // 在同一份冻结快照就绪后一起替换报告、曲线和三个业务面板。
    if (!view.replay && view.run.key !== draft().key) {
      message("form-message", "运行中已修改条件。本次结果可在任务记录中查看。");
      return;
    }
    const raw = view.snapshot || await api(snapURL(task.inputs.data_id));
    if (active !== view) return;
    if (raw.data_id !== task.inputs.data_id || raw.as_of !== task.inputs.as_of || raw.source !== task.inputs.source)
      throw new Error("任务快照与归档输入不一致。");
    const doc = {task, snapshot:raw, risk, case:task.result.case, run:view.run};
    if (view.replay) {
      $("replay-state").textContent = "历史回放 · " + taskInfo(task).source + "（返回工作台后可按上方条件运行）";
      present(doc);
    } else publish(doc);
  }
  function show(doc, state) {
    visible = doc;
    const {risk} = doc, book = risk.workbench, scene = risk.scenario;
    const sim = risk.simulation;
    const raw = doc.snapshot;
    const hasOverlay = !!scene || !!sim;
    const shocks = scene?.shocks || {};
    // 每次从原始行情另建曲线，场景之间不得累加。
    snapshot = {...raw, rows: raw.rows.map((r) => {
      if (!scene) return r;
      const shock = shocks[r.contract_id] || 0;
      return {...r, base_iv:r.iv, iv_shock:shock, iv:Number.isFinite(r.iv) ? r.iv + shock : null};
    })};
    const independent = sim?.version === "SIM-DESK-V2";
    $("desk-state").textContent = join([state, independent ? "【模拟市场】" + legacyName(sim) :
      join([raw.as_of, book && describe(book), sim && "【模拟测试】"]), doc.task && taskInfo(doc.task).model]);
    $("result").dataset.ready = "true";
    $("result").setAttribute("aria-busy","false");
    $("market-title").textContent = scene ? "历史市场风险对照" : independent ? "模拟市场风险" :
      raw.source==="simulated" ? "历史模拟市场" : "当日市场风险";
    $("source-badge").textContent = join([independent ? "【模拟市场】" + sim.scenario_name : kind(raw.source),
      independent && (sim.strength_label || severity[sim.strength]), scene && "【历史叠加】" + scene.name, scene?.strength_label,
      qualitySummary(risk, sim?.degraded)]);
    $("sim-key").hidden = !hasOverlay || !snapshot.rows.some((r)=>r.iv_shock);
    $("sim-key").textContent = sim ? "常态基准" : "交易日基准";
    const exp = [...new Set(snapshot.rows.map((r) => r.expiry).filter(Boolean))].sort();
    const days = d => Math.round((Date.parse(d) - Date.parse(raw.as_of))/86400000);
    const altered = new Set(snapshot.rows.filter(r => r.iv_shock).map(r => r.expiry));
    const preferred = [...exp].sort((a,b) => Number(altered.has(b)) - Number(altered.has(a))
      || Math.abs(days(a)-30) - Math.abs(days(b)-30))[0];
    selectChoices("expiry",exp.map(d => [d,d+" · "+days(d)+" 天"+(altered.has(d)?" *":"")]),preferred);
    $("chart-caption").textContent = raw.as_of + " · " + raw.rows.length + " 份合约";
    $("snapshot-link").href = snapURL(book?.base_data_id || raw.data_id);
    $("snapshot-link").hidden = !raw.data_id && !book?.base_data_id;
    if ($("snapshot-link").hidden) $("snapshot-link").removeAttribute("href");
    market(risk, state);
    positions(risk);
    matches(doc.case, raw.source, risk.features);
    choose(activeTab);
    setSubmitState();
  }

  function measure(key, obj) {
    const change = key === "term_spread" && obj.ranking_basis === "change";
    const value = change ? obj.change : obj.value;
    if (!Number.isFinite(value)) return "—";
    if (key === "concentration") return percent(value);
    if (key === "iv_deviation") return fmt(value, 4) + " Z";
    return (change ? "日变 " : "") + fmt(value*100, 4) + " 个百分点";
  }
  function gradeTag(level) {
    const tag = node("span", grade(level), "grade");
    tag.dataset.grade = level ?? "unknown";
    return tag;
  }
  function market(risk, state) {
    const s = risk.scenario, base = risk.triggers || [], after = s?.triggers || [];
    const extra = after.filter((k) => !base.includes(k));
    summary("market", s ? grade(risk.alert_level) + " → 假设 " + grade(s.alert_level) :
      grade(risk.alert_level) + " " + (["无预警","关注","警告","危险"][risk.alert_level] || ""),
      s ? (s.alert_level == null || risk.alert_level == null ? "分级依据不足" : "历史叠加 · 新增 " + extra.length + " 项主要预警指标")
        : labels(base) || (risk.alert_level == null ? "有效证据不足" :
          risk.valid_indicator_count < 5 ? "有效指标均未触发" : "五项指标均未触发"));
    const head = node("tr");
    const fields = s ? ["风险指标","真实基准","历史叠加后","预警项 / 等级变化"] : ["风险指标","观测值","历史分位","等级","方向与位置"];
    head.append(...fields.map(n => node("th",n)));
    const inspect = (key) => metricSheet.open(risk, state, key, measure, gradeTag);
    const info = node("button", "i", "metric-info");
    info.type = "button";
    info.title = "点击指标名称，查看公式、数值代入与分级依据";
    info.setAttribute("aria-label", info.title);
    info.setAttribute("aria-haspopup", "dialog");
    info.onclick = () => inspect((s ? after : base)[0] || "iv_deviation");
    head.firstElementChild.append(info);
    $("feature-head").replaceChildren(head);
    $("features").replaceChildren(...Object.entries(features).map(([key,label]) => {
      const f = risk.features?.[key] || {}, g = s?.features?.[key] || {};
      const row = node("tr", null, (s ? after : base).includes(key) ? "triggered" : "");
      const name = node("th");
      name.scope = "row";
      const link = node("button", label, "metric-link");
      link.type = "button";
      link.setAttribute("aria-haspopup", "dialog");
      link.setAttribute("aria-controls", "metric-dialog");
      link.onclick = () => inspect(key);
      name.append(link);
      if (key === "term_spread" && f.ranking_basis) name.append(node("small", f.ranking_basis==="change" ? "日变化定级" : "水平定级"));
      row.append(name);
      if (s) {
        for (const metric of [f,g]) {
          const td = node("td");
          td.append(gradeTag(metric.level), node("span", percent(metric.percentile), "rank"),
            node("small", measure(key,metric)), node("small",featureLocation(key,metric)));
          row.append(td);
        }
        const diff = node("td");
        const before = base.includes(key), now = after.includes(key);
        const primary = risk.alert_level == null || s.alert_level == null ? "主因不可比" :
          before ? (now ? "持续" : "退出") : now ? "新增" : "";
        const shift = f.level == null || g.level == null ? "等级不可比" :
          g.level > f.level ? "加剧" : g.level < f.level ? "缓解" : "";
        diff.append(node("span",join([primary,shift]) || "—",now && !before || shift==="加剧" ? "new" : ""));
        row.append(diff);
      } else if (f.level == null && risk.valid_indicator_count != null) {
        row.append(...Array.from({length:4}, () => node("td", "—")));
      } else {
        const rank = node("td", f.percentile == null ? "—" : percent(f.percentile));
        if (f.baseline_count != null) rank.append(node("small", "有效 " + fmt(f.baseline_count) + " 日"));
        const level = node("td");
        level.append(gradeTag(f.level));
        row.append(node("td",measure(key,f)), rank, level, node("td", featureLocation(key,f)));
      }
      return row;
    }));
    const trigger = (r) => labels(r.triggers) || (r.alert_level == null ? "暂无法确定综合等级" : "无");
    $("triggers").textContent = join(["主要预警指标 · " + trigger(risk),s && "历史叠加后 · " + trigger(s)]);
    const issues = (risk.quality_flags || []).filter(code => risk.valid_indicator_count == null ||
      !/^(missing_|insufficient_baseline_|incomplete_500_day_window)/.test(code));
    message("quality", join([issues.map(qualityText).join("、"),
      s?.quality_flags?.length ? "历史叠加 · " + s.quality_flags.map(qualityText).join("、") : ""]));
    const sim = risk.simulation;
    message("scenario-info",sim?.version==="SIM-DESK-V2"
      ? join([sim.description, "使用独立模拟行情及模拟历史基线"])
      : s && [s.description, s.assumption, ...(s.changes || [])].filter(Boolean).join(" "));
    const cal = risk.calibration || {};
    $("calibration").textContent = join([risk.rule_version, cal.iv_window && "IV 基线 " + cal.iv_window + " 日，每节点至少 " + cal.iv_min_observations + " 个有效值",
      cal.window && "历史分位窗口 " + cal.window + " 个交易日，至少 " + cal.min_observations + " 个有效值",
      risk.valid_indicator_count == null ? "本历史版本要求五项均可评级。" : "综合等级取有效指标的最高等级，列出所有并列的主要预警指标。无有效指标时无法定级。",
      "单项 99% 阈值不代表综合 3 级频率。"]);
    const changed = snapshot.rows.filter(r => r.iv_shock);
    $("sim-surface").hidden = !changed.length;
    $("sim-grid").replaceChildren();
    if (changed.length) {
      const byDate = [...new Set(changed.map(r=>r.expiry))].sort();
      const rows = [];
      for (const d of byDate) {
        for (const side of ["P","C"]) {
          const group = changed.filter(r=>r.expiry===d && r.side===side).sort((a,b)=>a.strike-b.strike);
          if (!group.length) continue;
          const button = node("button",d,"subtle");
          button.addEventListener("click", () => { $("expiry").value = d; drawChart(); });
          rows.push({cells:[button, side==="P"?"认沽":"认购", group.length, group.map(r=>fmt(r.strike)).join("、"),
            [...new Set(group.map(r=>signed(r.iv_shock*100,4)))].join(" / ")]});
        }
      }
      $("sim-grid").append(table("模拟 IV 冲击区域",["到期日","类型","合约数","行权价（元）","IV 变化（百分点）"], rows));
    }
  }
  function compareChart(ctx, relevant, x, y) {
    const changed = relevant.filter((r) => Math.abs(r.iv_shock) > 1e-9);
    const summary = changed.length ? "当前期限 " + changed.length + " 份合约受冲击" : "当前期限无 IV 变化";
    $("chart-caption").textContent = join([visible.risk.simulation ? "模拟样本日 " + snapshot.as_of : snapshot.as_of,
      visible.risk.scenario?.id || visible.risk.simulation?.scenario, summary]);
    ctx.save();
    for (const [side, color] of [["C", "#a8e7c0"], ["P", "#f2bf6c"]]) {
      const rows = relevant.filter((r) => r.side === side && Number.isFinite(r.base_iv) && Number.isFinite(r.iv))
        .sort((a, b) => a.strike - b.strike);
      if (!rows.some((r) => r.iv_shock)) continue;
      ctx.setLineDash([]);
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
      for (const [index,cell] of cells.entries()) {
        const td = row.insertCell();
        td.dataset.heading = headings[index];
        if (cell instanceof Node) td.append(cell);
        else td.textContent = cell;
      }
    }
    wrap.append(t);
    return wrap;
  }
  // 展示后端已按合约去重的结果。占比按绝对敞口计算，方向只看带符号净额。
  function shareText(value) {
    if (!Number.isFinite(value)) return "—";
    if (value > 0 && value < .00001) return "<0.001%";
    return (value * 100).toFixed(value > 0 && value < .01 ? 3 : 2) + "%";
  }
  function stacked(value, note) {
    const cell = node("span",value);
    if (note) cell.append(node("small",note));
    return cell;
  }
  function exposureCell(row, greek) {
    return stacked(signed(row[greek]),shareText(row[greek + "_share"]));
  }
  function relation(link) {
    if (link.kind === "regional") return "位于集中度峰值区域";
    return link.key === "curvature" ? "位于曲率异常中心" : "参与节点计算";
  }
  function impactSummary(p, limitStatus) {
    const {overall,primary,complete,label} = p.impact;
    const count = overall.count && !complete ? "已核实 " + overall.count + " 份关联合约" : label;
    const focus = primary === "gamma" ? "Gamma" : "Vega";
    const ratio = overall.count ? "占组合绝对 " + focus + " 的 " + shareText(overall[primary + "_share"]) : "";
    summary("position",limitStatus || count,join(["【模拟持仓】" + p.id, limitStatus && count, ratio,
      p.degraded && "持仓数据不完整"]));
  }
  function impactText(box, p) {
    const {judgment,summary,details,status} = p.impact;
    const conclusion = node("div",null,"impact-text");
    conclusion.append(node("strong",judgment || summary));
    if (judgment && !["no_alert","unknown"].includes(status) && summary !== judgment) conclusion.append(node("p",summary));
    for (const line of details) conclusion.append(node("p",line));
    if (p.degraded) conclusion.append(node("p","请展开持仓明细下方的分析依据核对缺失项。空值不代表风险为零。","notice"));
    box.append(conclusion);
  }
  function impactBreakdown(box, p) {
    const {by_feature,overall,terms,show_terms,complete} = p.impact;
    const panel = node("div",null,"impact-breakdown");
    if (by_feature.length) {
      const section = node("div");
      const cells = (name, row) => [
        name, stacked(row.count + " 份",fmt(row.quantity,0) + " 张"),exposureCell(row,"vega"),exposureCell(row,"gamma")
      ];
      const rows = by_feature.map(f => {
        const kind = relation(f);
        const name = stacked(join([f.name,grade(f.level)]),join([f.count && kind,f.basis]));
        return {cells:f.count ? cells(name,f) : [name,complete ? "未发现关联" : "证据不足","—","—"]};
      });
      if (by_feature.length > 1 && overall.count) rows.push({
        cells:cells(complete ? "合计（去重）" : "已核实（去重）",overall), style:"impact-total"
      });
      section.append(node("h3","异常关联敞口"),
        table("异常关联敞口",["预警指标与依据","合约 / 张数","净 Vega / 绝对 Vega 占比","净 Gamma / 绝对 Gamma 占比"],rows));
      panel.append(section);
    }
    if (show_terms && terms.length) {
      const section = node("div");
      const rows = terms.map(t => ({
        cells:[stacked(t.days + " 天",t.expiry),t.count + " 份",signed(t.vega),signed(t.gamma)]
      }));
      rows.push({cells:["全仓合计",p.active_count + " 份",signed(p.vega),signed(p.gamma)],style:"impact-total"});
      section.append(node("h3",complete ? "全仓分期限敞口" : "已匹配持仓分期限敞口"),
        table("全仓分期限敞口",["实际到期","合约数","净 Vega","净 Gamma"],rows));
      panel.append(section);
    }
    if (panel.childElementCount) box.append(panel);
  }
  function legLinks(leg, impact) {
    if (!leg.quantity) return "—";
    if (!leg.contract_id || impact.status === "unknown") return "证据不足";
    if (!leg.links?.length) return impact.status === "no_alert" ? "无预警" : "未发现关联";
    const links = node("span",null,"leg-links");
    for (const link of leg.links) {
      const kind = relation(link);
      links.append(stacked(join([kind,link.name]),link.basis));
    }
    return links;
  }
  function positions(risk) {
    const p = risk.portfolio || {}, scene = risk.scenario;
    const legs = p.positions || [], preset = !!risk.workbench && !!p.id;
    const scenarioBook = risk.simulation?.version === "SIM-DESK-V2";
    const name = p.name || risk.simulation?.portfolio_name || "历史组合";
    const limit = scenarioBook && p.limit_display;
    // 历史快照只保留了触限标志，不能用四舍五入后的比例重新判定状态。
    const previous = {breach:"触及限额",notice:"接近限额",normal:"未达提示线",unavailable:"无法评估"};
    const state = limit?.status || previous[p.status] || p.status || "历史组合敞口";
    if (p.impact) impactSummary(p,scenarioBook && state);
    else summary("position",legs.length ? state : "未导入持仓",
      legs.length ? join(["模拟持仓",p.id,name]) : "仅分析市场风险");
    $("portfolio-title").textContent = legs.length ? join(["【模拟持仓】" + (p.id || ""),name,
      preset && "已匹配 " + p.mapped_count + " / " + p.active_count + " 条持仓",p.degraded && "【持仓数据不完整】"]) : "模拟持仓";
    const box = $("sim-preview"), lines = $("sim-lines");
    box.replaceChildren(); lines.replaceChildren();
    if (!legs.length) {
      box.append(node("p","未导入持仓。可在上方选择模拟组合，按当前市场匹配合约。","empty"));
      return;
    }
    if (p.impact) impactText(box,p);
    const numbers = node("div",null,"stats");
    const sensitive = scene?.id === "S06";
    const totals = [["净 Delta",signed(p.delta)],["净 Gamma",signed(p.gamma)],["净 Vega",signed(p.vega)],
        [sensitive ? "情景净 Gamma" : "绝对 Gamma 合计", signed(sensitive ? p.scenario_gamma : p.gross_gamma)],
        [sensitive ? "情景净 Vega" : "绝对 Vega 合计", signed(sensitive ? p.scenario_vega : p.gross_vega)]];
    if (scenarioBook) {
      const usage = limit?.usage ?? (Number.isFinite(p.usage) ? fmt(p.usage * 100,5)+"%" : "—");
      totals.splice(3,2,["情景损益估算（元）",yuan(p.scenario_pnl)],["限额占用率",usage]);
    }
    for (const [key,value] of totals) {
      const item = node("div"); item.append(node("span",key),node("strong",value)); numbers.append(item);
    }
    box.append(numbers);
    if (scenarioBook) {
      const impact = node("div",null,"finding");
      impact.dataset.limit = p.status;
      impact.append(node("strong","模拟情景净损失限额 · " + state)," ",
        node("span",join([fmt(p.budget,2) + " 元", "提示线 " + percent(p.notice_at)])));
      const ranked = (p.main_contributors || []).map(id=>legs.find(leg=>leg.contract_id===id)).filter(Boolean);
      if (ranked.length) impact.append(node("p","按情景损益绝对值排序，主要合约为 " +
        ranked.map(leg=>leg.contract_id+"（"+yuan(leg.scenario_pnl)+" 元）").join("、")+"。"));
      impact.append(node("p", p.assumption || "按常态与所选场景的 IV 差估计一阶 Vega 损益。"));
      if (p.limitation) impact.append(node("p",p.limitation,"notice"));
      box.append(impact);
    } else if (p.impact) {
      if (p.limitation) box.append(node("p",p.limitation,"notice"));
    } else if (preset) {
      const finding = node("div",null,"finding");
      const basis = node("details",null,"fold");
      basis.append(node("summary","敞口方向与判断依据"));
      const reasons = node("ul");
      for (const line of p.reasons || []) reasons.append(node("li",line));
      basis.append(reasons);
      finding.append(node("strong",state));
      for (const overlap of p.overlaps || []) finding.append(node("p",overlap.replace(/^真实日(?=[A-Z])/, "真实日 ")));
      if (!p.overlaps?.length) {
        finding.append(node("p",p.degraded
          ? "请展开“合约匹配及分区贡献”核对缺失项。空值表示证据不足，不代表风险为零。"
          : "查看净敏感度及局部冲击，未直接重合仍可能存在风险。"));
      }
      box.append(finding);
      if (p.local_effects?.length) {
        box.append(table("模拟持仓局部影响",["到期日","合约","冲击区域","IV 变化（百分点）","净 Vega","局部判断"],
          p.local_effects.map(e=>({cells:[e.expiry,e.side === "P"?"认沽":"认购",e.bucket,signed(e.iv_shock,4)==="—"?"—":signed(e.iv_shock*100,4),signed(e.net_vega),e.direction]}))));
      }
      box.append(node("p",p.limitation,"notice"), basis);
    } else {
      box.append(node("p",join(["历史模拟持仓",state,"一阶损益（元） " + signed(p.scenario_pnl), p.limitation]),"hint"));
    }
    if (p.impact) {
      impactBreakdown(box,p);
      box.append(node("p","绝对敞口占比按各合约敞口的绝对值之和计算，分母为全仓同一指标的绝对值之和。"
        + (scenarioBook ? "情景损益估算涵盖全部持仓。" : ""),"hint"));
      lines.append(node("h3","模拟持仓明细"));
    }
    const rows = legs.map((v) => {
      const col = node("span",v.contract_id || "未匹配");
      col.append(node("small",join([v.expiry,v.days != null && v.days + " 天"])));
      const side = node("span",join([v.side && (v.side === "P" ? "认沽":"认购"),v.strike && fmt(v.strike)]));
      if (v.target_days) side.append(node("small", "目标 " + v.target_days + " 天 · " + percent(v.target_ratio)));
      const qty = node("span",v.quantity===0?"已移除":signed(v.quantity,0));
      const iv = node("span",percent(scenarioBook ? v.base_iv : v.base_iv ?? v.iv));
      if (v.iv_shock) iv.append(node("small", (scenarioBook ? "情景 " : "叠加后 ") + percent(v.iv)));
      if (preset && !scene && v.previous_day && Number.isFinite(v.previous_iv)) {
        iv.append(node("small",v.previous_day+" · "+percent(v.previous_iv)));
      }
      const cells = [col,side,qty,fmt(v.multiplier),iv,signed(v.delta)];
      if (p.impact) {
        cells.splice(1,0,legLinks(v,p.impact));
        const change = Number.isFinite(v.iv_change) ? signed(v.iv_change*100,4) + " 个百分点" : "—";
        iv.append(node("small",(scenarioBook ? "冲击 " : "日变 ") + change));
        cells.push(exposureCell(v,"gamma"),exposureCell(v,"vega"));
      } else cells.push(signed(v.gamma),signed(v.vega));
      if (sensitive) cells.push(signed(v.scenario_gamma),signed(v.scenario_vega));
      if (!preset) cells.push(yuan(v.scenario_pnl));
      const affected = p.impact ? v.links?.length : v.iv_shock || v.greek_factor>1;
      return {cells, style: v.quantity && affected ? "affected" : ""};
    });
    const heads = ["合约与到期日","类型与行权价","张数","乘数",scenarioBook ? "常态 IV" : "当日 IV","Delta","Gamma","Vega"];
    if (p.impact) {
      heads.splice(6,2,"Gamma / 占比","Vega / 占比");
      heads.splice(1,0,"预警关联");
    }
    if (sensitive) heads.push("情景 Gamma","情景 Vega");
    if (!preset) heads.push("情景损益估算（元）");
    lines.append(table("模拟持仓逐笔明细",heads,rows));
    const detail = node("details",null,"fold");
    detail.append(node("summary",p.impact ? "分析依据与分区贡献" : scenarioBook ? "分区贡献" : "合约匹配及分区贡献"));
    if (!scenarioBook) detail.append(node("p",p.assumption || "按本次任务快照展示。","hint"));
    if (p.impact && preset && p.reasons?.length) {
      const reasons = node("ul");
      for (const line of p.reasons) reasons.append(node("li",line));
      detail.append(reasons);
    }
    if (preset) detail.append(table("按日匹配",["持仓序号","目标行权价","实际行权价","匹配与缺项"],
      legs.map((v,i)=>({cells:[i+1,fmt(v.target_strike),fmt(v.strike),v.note]}))));
    if (p.buckets?.length) detail.append(table("模拟持仓分区贡献",
      ["区域","持仓条数",preset ? "净 Delta" : "情景损益估算（元）","净 Gamma","绝对 Gamma 占比","净 Vega","绝对 Vega 占比"],
      p.buckets.map(b=>({cells:[b.bucket,b.count,preset ? signed(b.delta) : yuan(b.scenario_pnl),
        signed(b.gamma),percent(b.gamma_share),signed(b.vega),percent(b.vega_share)]}))));
    lines.append(detail);
  }
  function edit(value) {
    editing = value;
    message("edit-error","");
    const box = $("draft-legs");
    box.replaceChildren();
    if (editing) {
      const p = portfolio();
      $("draft-title").textContent = "【模拟持仓】" + p.name + " · " +
        (simulated() ? "模板合约" : "目标期限与行权价比例，运行后按交易日匹配");
      p.legs.forEach((leg, i) => {
        const label = node("label");
        const target = simulated() ? fmt(leg.strike) + " 元" : "K/S " + percent(leg.ratio);
        const input = node("input");
        Object.assign(input,{type:"number",min:"-10000",max:"10000",step:"1",required:true,value:(custom || p.quantities)[i]});
        input.setAttribute("aria-label", "第 " + (i+1) + " 条持仓张数");
        label.append(node("span",join([leg.days+" 天",leg.side==="P"?"认沽":"认购",target])), input);
        box.append(label);
      });
    }
    setSubmitState();
    if (editing) box.querySelector("input")?.focus();
    else $("sim-edit").focus();
  }
  function apply() {
    const inputs = [...$("draft-legs").querySelectorAll("input")];
    if (inputs.some((el)=>!el.reportValidity())) return;
    const values = inputs.map((el)=>Number(el.value));
    if (!values.some(Boolean)) {message("edit-error","请至少保留一笔非零持仓。"); return;}
    custom = values.every((v,i)=>v===portfolio()?.quantities[i]) ? null : values;
    edit(false);
  }
  const dir = (id) => directions[id] || id || "—";
  function matches(c={},source,current) {
    const manual = visible.risk.simulation?.version==="SIM-DESK-V2";
    $("browse-note").textContent = (manual ? "真实案例仅作参考。" : "") + "复盘会选中真实交易日并保留当前模拟持仓。点击“运行分析”更新结果。";
    if (manual) {
      summary("cases","仅主动检索","模拟市场不触发自动回溯");
      $("case-status").textContent = "未自动检索";
      $("cases").replaceChildren(node("p","模拟场景不计入真实历史案例。","muted"));
      return;
    }
    const list = c?.matches || [], status = caseLabels[c?.status] || "未检索";
    summary("cases",list.length ? "匹配 " + list.length + " 个事件" : status,
      list.length ? join([source==="simulated"?"模拟历史":"真实历史", "最近代表日 " + [...list].map(m=>m.as_of).sort().at(-1)]) : "可主动浏览真实预警");
    $("case-status").textContent = join([c?.preview && "本地预览",status]);
    const root = $("cases");
    const skipped = {
      disabled: "案例服务已停用，未自动检索。",
      unauthorized: "案例检索工具未授权，未自动检索。",
      unavailable: "案例服务不可用，未取得匹配结果。"
    }[c?.status];
    const note = skipped
      ? (c?.reason || skipped) + " 可在下方主动浏览真实历史案例。"
      : [!list.length && c?.reason, source === "simulated" ? "仅对照模拟历史。" : "仅按当日真实预警的主因匹配此前同方向事件。"].filter(Boolean).join(" ");
    root.replaceChildren(node("p", note, "muted"));
    if (list.length) root.append(table("自动检索案例",
      ["事件区间","代表日","预警指标","方向","代表日市场等级","代表日分位","本次分位","分位差（绝对值，百分点）"],
      list.map(m => {
        const day = m.as_of, now = current?.[m.indicator]?.percentile;
        const diff = m.distance ?? (Number.isFinite(m.percentile) && Number.isFinite(now) ? Math.abs(now - m.percentile) : null);
        const points = !Number.isFinite(diff) ? "—" : diff > 0 && diff < 0.00005 ? "不足 0.01" : (diff * 100).toFixed(2);
        return {cells:[m.start && m.end && m.start !== m.end ? m.start + " 至 " + m.end : day,
          day,features[m.indicator] || m.indicator,dir(m.direction),grade(m.level),percent(m.percentile),percent(now),points]};
      })));
  }
  let caseTicket = 0, offset = 0, searched = false;
  const step = 10;
  function setRange(first,last) {
    for (const key of ["start","end"]) {
      const input = $("case-"+key);
      input.min = first;
      input.max = last;
      // 只更新尚未使用的默认筛选。检索后保留原条件与结果，重置时再使用新范围。
      if (!searched && input.value === input.defaultValue) {
        input.value = input.defaultValue = key==="start" ? first : last;
      }
    }
  }
  async function search(startAt=0) {
    const seq = ++caseTicket;
    const params = new URLSearchParams({offset:startAt,limit:step});
    for (const key of ["start","end","level","indicator","direction"]) {
      if ($("case-"+key).value) params.set(key,$("case-"+key).value);
    }
    searched = true;
    message("case-error","");
    $("case-results").replaceChildren();
    $("case-total").textContent = "检索中…";
    $("case-prev").disabled = $("case-next").disabled = true;
    try {
      const data = await api("/api/desk/cases?"+params);
      if (seq !== caseTicket) return;
      Object.assign(directions, data.direction_names);
      const selectedDir = $("case-direction").value;
      selectChoices("case-direction",[["","全部方向"],...data.directions.map(k=>[k,dir(k)])],selectedDir);
      const rows = data.items.map(m=>{
        const restore = node("button","复盘","subtle");
        const sample = samples.find(s=>s.as_of===m.as_of);
        restore.dataset.day = m.as_of;
        restore.disabled = !sample;
        restore.addEventListener("click",()=>{
          if (editing || submitting) {message("case-error","请先完成持仓编辑或等待提交结束。");return;}
          if (replay) leaveReplay();
          $("trade-year").value = m.as_of.slice(0,4);
          $("source-real").checked = true;
          sourceState();
          selectDate(sample);
          choose("market");
          $("workspace").scrollIntoView();
        });
        return {cells:[m.as_of,features[m.indicator] || m.indicator,dir(m.direction),gradeTag(m.level),percent(m.percentile),restore]};
      });
      $("case-results").replaceChildren(rows.length ? table("真实历史预警",["交易日","主要预警指标","方向","预警等级","历史分位","操作"],rows) :
        node("p","没有符合条件的历史预警。","empty"));
      offset = startAt;
      $("case-total").textContent = (rows.length ? (offset+1) + "–" + (offset+rows.length) + " / " : "") + data.total + " 项";
      $("case-prev").disabled = offset <= 0;
      $("case-next").disabled = offset + step >= data.total;
    } catch (e) {
      if (seq !== caseTicket) return;
      $("case-total").textContent = "";
      message("case-error",e.message);
    }
  }

  let loading = false;
  async function load() {
    if (loading) return;
    loading = true;
    marketSync.directory("loading");
    try {
      dateError = "";
      $("retry-snapshot").hidden = true;
      message("preview-error", "");
      setSubmitState();
      if (!initialized) {
        catalog = await api("/api/desk/catalog");
        const choices = items => items.map(item=>[item.id, item.id+" · "+item.name]);
        selectChoices("sim-portfolio",[["","不导入持仓"],...choices(catalog.portfolios)],"");
        selectChoices("sim-scenario",choices(catalog.scenarios),"S01");
        sourceState();
        setStrength();
      }
      try {
        await loadSamples();
        $("tab-cases").disabled = false;
        marketSync.directory("ready");
      }
      catch (e) {
        // 交易日目录故障不影响独立模拟，重试只刷新真实日期，不重置持仓。
        dateError = e.message + " 仍可使用模拟市场。";
        for (const part of ["year", "month", "day"]) selectChoices("trade-"+part, []);
        selectSample(null);
        marketSync.directory("error");
      }
    } catch (e) {
      marketSync.directory("error");
      $("result").setAttribute("aria-busy","false");
      $("retry-snapshot").hidden = false;
      $("desk-state").textContent = "分析条件暂不可用";
      message("preview-error", e.message);
      setSubmitState();
    } finally { loading = false; }
  }
  function init() {
    $("market-source").addEventListener("change",()=>{sourceState();setSubmitState();});
    for (const key of ids) $("tab-"+key).addEventListener("click",()=>choose(key));
    $("sim-portfolio").addEventListener("change",()=>{
      custom = null;
      $("sim-portfolio").title = portfolio()?.description || "";
      setSubmitState();
    });
    $("sim-scenario").addEventListener("change",()=>{setStrength();setSubmitState();});
    $("sim-strength").addEventListener("change",()=>{
      $("sim-strength").title = scenario()?.strength_labels?.[$("sim-strength").value] || "";
      setSubmitState();
    });
    $("position-edit").addEventListener("click",()=>edit(true));
    $("sim-edit").addEventListener("click",()=>edit(true));
    $("sim-cancel").addEventListener("click",()=>edit(false));
    $("sim-apply").addEventListener("click",apply);
    $("sim-reset").addEventListener("click",()=>{custom = null; edit(false);});
    $("retry-snapshot").addEventListener("click", () => {
      load();
      marketSync.check("retry");
    });
    selectChoices("case-indicator",[["","全部指标"],...Object.entries(features)]);
    selectChoices("case-level",[["","全部等级"],...["3","2","1"].map(k=>[k,k+" 级"])]);
    $("case-search").addEventListener("submit",e=>{e.preventDefault();search();});
    $("case-search").addEventListener("reset",()=>setTimeout(()=>{
      $("case-start").value = $("case-start").min;
      $("case-end").value = $("case-end").max;
      search();
    },0));
    $("case-prev").addEventListener("click",()=>search(Math.max(0,offset-step)));
    $("case-next").addEventListener("click",()=>search(offset+step));
    load();
  }
  return {init, recover:() => (!initialized || (dateError && !dates.length)) && load(), draft, preview, selectSample, lockControls, beginReplay, restore, finishTask, compareChart, describe, legacyName, setRange,
    get editing(){return editing;},
    get previewing(){return !!pendingPreview;},
    get ready(){return initialized && !pendingPreview && !editing && !replay && !!(simulated() ? scenario() : selected);},
    get overlay(){return !!(visible?.risk.scenario || visible?.risk.simulation);}};
})();
