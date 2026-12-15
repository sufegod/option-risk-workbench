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
  let ticket = 0, activeTab = "market";
  const portfolio = () => catalog.portfolios.find((p) => p.id === $("sim-portfolio").value);
  const scenario = () => catalog.scenarios.find((s) => s.id === $("sim-scenario").value);
  const simulated = () => $("source-simulated").checked;

  function sourceState() {
    const sim = simulated();
    $("market-controls").hidden = $("market-controls").disabled = sim;
    $("simulation-controls").hidden = $("simulation-controls").disabled = !sim;
    message("date-message","");
  }

  function describe(book) {
    return join([book.portfolio ? "【模拟持仓】" + book.portfolio : "未导入持仓", book.quantities && "已调整",
      book.scenario && "【历史叠加】" + book.scenario + (severity[book.strength] || "")]);
  }
  function legacyName(s) {
    return join([s.scenario, s.scenario_name, severity[s.strength], s.portfolio && "【模拟持仓】" + s.portfolio,
      s.portfolio_name, s.custom && "已调整"]);
  }
  function choose(tab) {
    if (editing && tab !== "position") {
      message("edit-error","请先应用持仓调整或取消编辑。");
      return;
    }
    activeTab = tab;
    for (const key of ids) {
      $("tab-" + key).setAttribute("aria-pressed", String(tab === key));
      $(key + "-panel").hidden = tab !== key;
    }
    if (tab === "market") drawChart();
    if (tab === "cases" && !searched) search();
  }
  function lockControls() {
    $("main-controls").disabled = submitting || editing || !catalog.scenarios.length;
    for (const id of ["sim-edit", "sim-apply", "sim-cancel", "sim-reset"]) $(id).disabled = submitting || !current;
    $("sim-edit").hidden = editing;
    $("sim-apply").hidden = $("sim-cancel").hidden = $("edit-help").hidden = !editing;
    $("sim-reset").disabled ||= !custom && !editing;
    $("sim-custom").hidden = !custom;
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
  function loading(text) {
    $("result").dataset.ready = "false";
    $("result").setAttribute("aria-busy", "true");
    $("desk-state").textContent = text;
    for (const name of ids) summary(name, "读取中…");
    message("preview-error", "");
    $("retry-snapshot").hidden = true;
    setSubmitState();
  }
  function failure(error) {
    $("result").setAttribute("aria-busy", "false");
    $("desk-state").textContent = "数据暂不可用";
    $("retry-snapshot").hidden = false;
    for (const name of ids) summary(name, "暂无数据");
    message("preview-error", error.message);
    setSubmitState();
  }
  function clearPrior() {
    replay = editing = false;
    $("replay").hidden = true;
    if (active) active.dismissed = true;
    $("report-block").hidden = true;
    if (!active?.running) message("form-message","");
  }
  async function preview(sample = selected) {
    selected = sample;
    const seq = ++ticket;
    current = visible = null;
    clearPrior();
    message("edit-error","");
    loading("本地试算中…");
    try {
      const sim = simulated();
      if (!sim && !selected) throw new Error("请选择有效交易日。");
      if (sim && !scenario()) throw new Error("请选择模拟场景。");
      const request = {portfolio: portfolio()?.id || null, quantities: custom,
        ...(sim ? {market:"simulated", scenario:scenario().id, strength:$("sim-strength").value || "standard"}
                 : {market:"real", data_id:selected.data_id})};
      const data = await api("/api/desk/preview", {
        method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(request)
      });
      if (ticket !== seq) return;
      const b = sim ? data.risk?.simulation : data.risk?.workbench;
      if (!b || data.snapshot?.source !== request.market || b.portfolio !== request.portfolio || data.risk.scenario ||
          (sim ? b.scenario !== request.scenario || b.strength !== request.strength || data.risk.workbench
               : b.base_data_id !== request.data_id || data.snapshot.as_of !== sample.as_of || data.risk.simulation) ||
          (custom && JSON.stringify(data.risk.portfolio.positions.map(l=>l.quantity)) !== JSON.stringify(custom)))
        throw new Error("试算条件与所选交易日、组合或场景不一致。");
      current = {...data, request};
      show(current, "本地预览");
    } catch (err) {
      if (ticket !== seq) return;
      current = null;
      failure(err);
    }
  }
  function beginReplay() {
    ++ticket;
    replay = true;
    editing = false;
    visible = null;
    $("replay").hidden = false;
    $("replay-state").textContent = "正在读取历史任务…";
    loading("历史回放");
  }
  async function finishTask(task, view) {
    if (view.dismissed || active !== view) return;
    const risk = task.result?.risk;
    if (!risk) {
      if (view.replay) failure(new Error(task.result?.error || "历史任务没有可用的风险结果。"));
      return;
    }
    if (view.replay) {
      const seq = ticket;
      try {
        const doc = await api(snapURL(task.inputs.data_id));
        if (seq !== ticket || active !== view || !replay) return;
        $("replay-state").textContent = "历史回放 · " + taskInfo(task).source + "（上方保留当前预览条件）";
        show({snapshot: doc, risk, case: task.result.case}, "历史回放");
      } catch (e) { if (seq === ticket) failure(e); }
    } else if (current && !editing) {
      show({...current, risk, case: task.result.case}, "任务结果");
    }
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
      join([raw.as_of, book && describe(book), sim && "【模拟测试】"])]);
    $("result").dataset.ready = "true";
    $("result").setAttribute("aria-busy","false");
    $("market-title").textContent = scene ? "历史市场风险对照" : independent ? "模拟市场风险" :
      raw.source==="simulated" ? "历史模拟市场" : "当日市场风险";
    const gaps = [];
    if (risk.alert_level == null || risk.quality_flags?.length) gaps.push("市场");
    if (scene && (scene.alert_level == null || scene.degraded || scene.quality_flags?.length)) gaps.push("情景");
    if (risk.portfolio?.degraded) gaps.push("持仓");
    $("source-badge").textContent = join([independent ? "【模拟市场】" + sim.scenario_name : kind(raw.source),
      independent && (sim.strength_label || severity[sim.strength]), scene && "【历史叠加】" + scene.name, scene?.strength_label,
      gaps.length ? "【降级数据】" + gaps.join("、") : ""]);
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
    market(risk);
    positions(risk);
    matches(doc.case, raw.source);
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
  function market(risk) {
    const s = risk.scenario, base = risk.triggers || [], after = s?.triggers || [];
    const extra = after.filter((k) => !base.includes(k));
    summary("market", s ? grade(risk.alert_level) + " → 假设 " + grade(s.alert_level) :
      grade(risk.alert_level) + " " + (["无预警","关注","警告","危险"][risk.alert_level] || ""),
      s ? (s.alert_level == null || risk.alert_level == null ? "分级依据不足" : "历史叠加 · 新增 " + extra.length + " 项主触发")
        : labels(base) || (risk.alert_level == null ? "有效证据不足" : "五项指标均未触发"));
    const head = node("tr");
    const fields = s ? ["风险指标","真实基准","历史叠加后","主触发 / 等级变化"] : ["风险指标","观测值","历史分位","等级","方向与位置"];
    head.append(...fields.map(n => node("th",n)));
    $("feature-head").replaceChildren(head);
    $("features").replaceChildren(...Object.entries(features).map(([key,label]) => {
      const f = risk.features?.[key] || {}, g = s?.features?.[key] || {};
      const row = node("tr", null, (s ? after : base).includes(key) ? "triggered" : "");
      const name = node("th", label);
      name.scope = "row";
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
      } else {
        const rank = node("td", f.percentile == null ? "—" : percent(f.percentile));
        if (f.baseline_count != null) rank.append(node("small", "有效 " + fmt(f.baseline_count) + " 日"));
        const level = node("td");
        level.append(gradeTag(f.level));
        row.append(node("td",measure(key,f)), rank, level, node("td", featureLocation(key,f)));
      }
      return row;
    }));
    const trigger = (r) => labels(r.triggers) || (r.alert_level == null ? "综合等级留空" : "无");
    $("triggers").textContent = join(["主触发项 · " + trigger(risk),s && "历史叠加后 · " + trigger(s)]);
    message("quality", join([risk.quality_flags?.map(qualityText).join("、"),
      s?.quality_flags?.length ? "历史叠加 · " + s.quality_flags.map(qualityText).join("、") : ""]));
    const sim = risk.simulation;
    message("scenario-info",sim?.version==="SIM-DESK-V2"
      ? join([sim.description, "使用独立模拟行情及模拟历史基线"])
      : s && [s.description, s.assumption, ...(s.changes || [])].filter(Boolean).join(" "));
    const cal = risk.calibration || {};
    $("calibration").textContent = join([risk.rule_version, cal.iv_window && "IV 基线 " + cal.iv_window + " 日，每节点至少 " + cal.iv_min_observations + " 个有效值",
      cal.window && "历史分位窗口 " + cal.window + " 个交易日，至少 " + cal.min_observations + " 个有效值",
      "五项均可评级时取最高等级，保留并列主触发项。单项 99% 阈值不代表综合 3 级频率。"]);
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
      for (const cell of cells) {
        const td = row.insertCell();
        if (cell instanceof Node) td.append(cell);
        else td.textContent = cell;
      }
    }
    wrap.append(t);
    return wrap;
  }
  function positions(risk) {
    const p = risk.portfolio || {}, scene = risk.scenario;
    const legs = p.positions || [], preset = !!risk.workbench && !!p.id;
    const scenarioBook = risk.simulation?.version === "SIM-DESK-V2";
    const adjustable = (preset || (scenarioBook && legs.length > 0)) && !replay;
    const name = p.name || risk.simulation?.portfolio_name || "历史组合";
    const oldBudget = {breach:"超限",notice:"提示",normal:"正常",unavailable:"不可评估"};
    const state = oldBudget[p.status] || p.status || "历史组合敞口";
    summary("position",legs.length ? (scenarioBook ? "模拟预算" + state : state) : "未导入持仓",
      legs.length ? join(["模拟持仓",p.id,name]) : "仅分析市场风险");
    $("portfolio-title").textContent = legs.length ? join(["【模拟持仓】" + (p.id || ""),name,
      preset && "已匹配 " + p.mapped_count + " / " + p.active_count + " 腿",p.degraded && "【降级数据】"]) : "模拟持仓";
    $("edit-actions").hidden = !adjustable;
    const box = $("sim-preview"), lines = $("sim-lines");
    box.replaceChildren(); lines.replaceChildren();
    if (!legs.length) {
      box.append(node("p","未导入持仓。可在上方选择模拟组合，按当前市场匹配合约。","empty"));
      return;
    }
    const numbers = node("div",null,"stats");
    const sensitive = scene?.id === "S06";
    const totals = [["净 Delta",signed(p.delta)],["净 Gamma",signed(p.gamma)],["净 Vega",signed(p.vega)],
        [sensitive ? "情景净 Gamma" : "绝对 Gamma 合计", signed(sensitive ? p.scenario_gamma : p.gross_gamma)],
        [sensitive ? "情景净 Vega" : "绝对 Vega 合计", signed(sensitive ? p.scenario_vega : p.gross_vega)]];
    if (scenarioBook) {
      const usage = Number.isFinite(p.usage) ? fmt(p.usage * 100,5)+"%" : "—";
      totals.splice(3,2,["模拟损益（元）",yuan(p.scenario_pnl)],["模拟预算使用率",usage]);
    }
    for (const [key,value] of totals) {
      const item = node("div"); item.append(node("span",key),node("strong",value)); numbers.append(item);
    }
    box.append(numbers);
    if (scenarioBook) {
      const impact = node("div",null,"finding");
      impact.dataset.limit = p.status;
      impact.append(node("strong","【模拟持仓】教学预算" + state)," ",
        node("span",join(["预算 " + fmt(p.budget,2) + " 元", "提示线 " + percent(p.notice_at), "超限线 100%"])));
      const ranked = (p.main_contributors || []).map(id=>legs.find(leg=>leg.contract_id===id)).filter(Boolean);
      if (ranked.length) impact.append(node("p","按影响绝对值排序，主要合约为 " +
        ranked.map(leg=>leg.contract_id+"（"+yuan(leg.scenario_pnl)+" 元）").join("、")+"。"));
      impact.append(node("p", p.assumption || "按常态与所选场景的 IV 差估计一阶 Vega 损益。"));
      if (p.limitation) impact.append(node("p",p.limitation,"notice"));
      box.append(impact);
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
    const rows = legs.map((v,index) => {
      const col = node("span",v.contract_id || "未匹配");
      col.append(node("small",join([v.expiry,v.days != null && v.days + " 天"])));
      const side = node("span",join([v.side && (v.side === "P" ? "认沽":"认购"),v.strike && fmt(v.strike)]));
      if (v.target_days) side.append(node("small", "目标 " + v.target_days + " 天 · " + percent(v.target_ratio)));
      const qty = node("span",v.quantity===0?"已移除":signed(v.quantity,0));
      if (editing && adjustable) {
        const input = node("input");
        Object.assign(input,{type:"number",min:"-10000",max:"10000",step:"1",required:true,value:v.quantity});
        input.setAttribute("aria-label","第 " + (index+1) + " 腿 " + (v.contract_id || "未匹配") + " 张数");
        qty.replaceChildren(input);
      }
      const iv = node("span",percent(scenarioBook ? v.base_iv : v.base_iv ?? v.iv));
      if (v.iv_shock) iv.append(node("small", (scenarioBook ? "情景 " : "叠加后 ") + percent(v.iv)));
      if (preset && !scene && v.previous_day && Number.isFinite(v.previous_iv)) {
        iv.append(node("small",v.previous_day+" · "+percent(v.previous_iv)));
      }
      const cells = [col,side,qty,fmt(v.multiplier),iv,signed(v.delta),signed(v.gamma),signed(v.vega)];
      if (sensitive) cells.push(signed(v.scenario_gamma),signed(v.scenario_vega));
      if (!preset) cells.push(yuan(v.scenario_pnl));
      return {cells, style: v.quantity && (v.iv_shock || v.greek_factor>1) ? "affected" : ""};
    });
    const heads = ["合约与到期日","类型与行权价","张数","乘数",scenarioBook ? "常态 IV" : "当日 IV","Delta","Gamma","Vega"];
    if (sensitive) heads.push("情景 Gamma","情景 Vega");
    if (!preset) heads.push("模拟损益（元）");
    lines.append(table("模拟持仓逐笔明细",heads,rows));
    const detail = node("details",null,"fold");
    detail.append(node("summary",scenarioBook ? "分区贡献" : "合约匹配及分区贡献"));
    if (!scenarioBook) detail.append(node("p",p.assumption || "按本次任务快照展示。","hint"));
    if (preset) detail.append(table("按日匹配",["模板腿","目标行权价","实际行权价","匹配与缺项"],
      legs.map((v,i)=>({cells:[i+1,fmt(v.target_strike),fmt(v.strike),v.note]}))));
    if (p.buckets?.length) detail.append(table("模拟持仓分区贡献",
      ["区域","腿数",preset ? "净 Delta" : "模拟损益（元）","净 Gamma","绝对 Gamma 占比","净 Vega","绝对 Vega 占比"],
      p.buckets.map(b=>({cells:[b.bucket,b.count,preset ? signed(b.delta) : yuan(b.scenario_pnl),
        signed(b.gamma),percent(b.gamma_share),signed(b.vega),percent(b.vega_share)]}))));
    lines.append(detail);
  }
  function edit(value) {
    editing = value;
    message("edit-error","");
    positions(visible.risk);
    if (value) $("sim-lines").querySelector("input")?.focus();
    setSubmitState();
  }
  function apply() {
    const inputs = [...$("sim-lines").querySelectorAll("input")];
    if (inputs.some((el)=>!el.reportValidity())) return;
    const values = inputs.map((el)=>Number(el.value));
    if (!values.some(Boolean)) {message("edit-error","请至少保留一笔非零持仓。"); return;}
    custom = values.every((v,i)=>v===portfolio()?.quantities[i]) ? null : values;
    preview();
  }
  const dir = (id) => directions[id] || id || "—";
  function matches(c={},source) {
    const manual = visible.risk.simulation?.version==="SIM-DESK-V2";
    $("browse-note").textContent = (manual ? "真实案例仅作参考。" : "") + "复盘会切换到真实交易日，并保留当前选择的模拟持仓。";
    if (manual) {
      summary("cases","仅主动检索","模拟市场不触发自动回溯");
      $("case-status").textContent = "未自动检索";
      $("cases").replaceChildren(node("p","模拟场景仅用于验证预警，结果不计入真实历史案例。","muted"));
      return;
    }
    const list = c?.matches || [], status = caseLabels[c?.status] || "未检索";
    summary("cases",list.length ? "匹配 " + list.length + " 个事件" : status,
      list.length ? join([source==="simulated"?"模拟历史":"真实历史", "最近 " + [...list].map(m=>m.as_of).sort().at(-1)]) : "可主动浏览真实预警");
    $("case-status").textContent = join([c?.preview && "本地预览",status]);
    const root = $("cases");
    root.replaceChildren(node("p",[(list.length ? "" : c?.reason), source==="simulated"?"仅对照模拟历史。":"仅按当日真实预警的主因匹配此前同方向事件。"].filter(Boolean).join(" "),"muted"));
    if (list.length) root.append(table("自动检索案例",["事件区间","代表日","主触发项","方向","等级","历史分位","分位距离"],
      list.map(m=>({cells:[m.start && m.end && m.start!==m.end ? m.start+" 至 "+m.end : m.as_of,m.as_of,features[m.indicator] || m.indicator,dir(m.direction),grade(m.level),percent(m.percentile),percent(m.distance)]}))));
  }
  let caseTicket = 0, offset = 0, searched = false;
  const step = 10;
  function setRange(first,last) {
    for (const key of ["start","end"]) {
      const input = $("case-"+key);
      input.min = first;
      input.max = last;
      if (!input.value) input.value = input.defaultValue = key==="start" ? first : last;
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
          $("trade-year").value = m.as_of.slice(0,4);
          $("source-real").checked = true;
          sourceState();
          selectDate(sample);
          choose("market");
          $("workspace").scrollIntoView();
        });
        return {cells:[m.as_of,features[m.indicator] || m.indicator,dir(m.direction),gradeTag(m.level),percent(m.percentile),restore]};
      });
      $("case-results").replaceChildren(rows.length ? table("真实历史预警",["交易日","主触发项","方向","正式等级","历史分位","操作"],rows) :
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

  async function load() {
    try {
      loading("读取交易日…");
      catalog = await api("/api/desk/catalog");
      const choices = items => items.map(item=>[item.id, item.id+" · "+item.name]);
      selectChoices("sim-portfolio",[["","不导入持仓"],...choices(catalog.portfolios)],"");
      selectChoices("sim-scenario",choices(catalog.scenarios),"S01");
      custom = null;
      sourceState();
      setStrength();
      await loadSamples();
    } catch (e) { failure(e); }
  }
  function init() {
    $("market-source").addEventListener("change",()=>{sourceState();preview();});
    for (const key of ids) $("tab-"+key).addEventListener("click",()=>choose(key));
    $("sim-portfolio").addEventListener("change",()=>{
      custom = null;
      $("sim-portfolio").title = portfolio()?.description || "";
      preview();
    });
    $("sim-scenario").addEventListener("change",()=>{setStrength();preview();});
    $("sim-strength").addEventListener("change",()=>{
      $("sim-strength").title = scenario()?.strength_labels?.[$("sim-strength").value] || "";
      preview();
    });
    $("sim-edit").addEventListener("click",()=>edit(true));
    $("sim-cancel").addEventListener("click",()=>edit(false));
    $("sim-apply").addEventListener("click",apply);
    $("sim-reset").addEventListener("click",()=>{custom = null; preview();});
    $("retry-snapshot").addEventListener("click",()=>selected || (simulated() && scenario()) ? preview() : load());
    $("back-desk").addEventListener("click",()=>preview());
    selectChoices("case-indicator",[["","全部指标"],...Object.entries(features)]);
    selectChoices("case-level",[["","全部等级"],...["3","2","1"].map(k=>[k,k+" 级"])]);
    $("case-search").addEventListener("submit",e=>{e.preventDefault();search();});
    $("case-search").addEventListener("reset",()=>setTimeout(()=>search(),0));
    $("case-prev").addEventListener("click",()=>search(Math.max(0,offset-step)));
    $("case-next").addEventListener("click",()=>search(offset+step));
    load();
  }
  return {init, preview, lockControls, beginReplay, finishTask, compareChart, describe, legacyName, setRange,
    get ready(){return !!current && !editing && !replay;}, get request(){return current?.request;},
    get overlay(){return !!(visible?.risk.scenario || visible?.risk.simulation);}};
})();
