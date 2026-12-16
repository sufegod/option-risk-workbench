// 仅解释已显示的结果。分位分子、评级和公式中间量均来自该次计算，不按当前表单重算。
const metricSheet = (() => {
  const dialog = $("metric-dialog");
  const list = $("metric-key"), source = $("metric-source"), body = $("metric-body");
  const valid = Number.isFinite;
  const pct = x => valid(x) ? fmt(x * 100, 5) + "%" : "—";
  const pp = x => valid(x) ? fmt(x * 100, 5) + " 个百分点" : "—";
  const num = x => valid(x) ? fmt(x, 6) : "—";
  const line = (text, cls) => node("p", text, cls);
  const note = text => line(text, "metric-note");
  const calc = text => line(text, "metric-calc");

  function fraction(rank, count, below) {
    if (!valid(rank)) return "未定级" + (valid(count) ? " · 有效 " + count + " 日" : "");
    if (Number.isInteger(below) && count > 0) return below + " / " + count + " = " + percent(rank);
    return percent(rank) + (valid(count) ? " · 有效 " + count + " 日" : "") + "（未记录分子）";
  }

  const methods = {
    iv_deviation(box, f, l, c) {
      box.append(calc("Z = (节点 IV − 历史中位数) / (" + c.mad_scale + " × MAD)"));
      if ([l.iv, l.median, l.mad, f.value].every(valid) && l.mad > 0) {
        box.append(line("(" + pct(l.iv) + " − " + pct(l.median) + ") / (" + c.mad_scale + " × " +
          pct(l.mad) + ") ≈ " + fmt(f.value, 4)));
        if (valid(l.grid_observations) && valid(f.valid_grid_nodes))
          box.append(note("该节点有效 " + l.grid_observations + " 日。本次有 " + f.valid_grid_nodes + " 个节点参与比较。"));
      } else if (valid(f.value)) box.append(note("原结果未保存完整的节点 IV、中位数或 MAD。"));
      box.append(note("30 天和 60 天各取平值、25Δ 认购和认沽。每个节点使用此前 " + c.iv_window +
        " 个交易日，至少 " + c.iv_min_observations + " 个有效值。MAD 是 IV 与中位数之差的绝对值的中位数，等于零的节点跳过。取 |Z| 最大的节点，按 |Z| 排位。"));
    },
    rr25_change(box, f, l) {
      box.append(calc("30 天 RR25 = 25Δ 认购 IV − 25Δ 认沽 IV\n日变化 = 当日 RR25 − 上一交易日 RR25"));
      for (const [tag, call, put, rr] of [["当日", l.call_iv, l.put_iv, f.current_rr25],
        [l.previous_day || "上一交易日", l.previous_call_iv, l.previous_put_iv, f.previous_rr25]]) {
        if (valid(rr)) box.append(line(tag + "　" + ([call, put].every(valid) ? pct(call) + " − " + pct(put) + " ≈ " : "") + pp(rr)));
      }
      if ([f.value, f.current_rr25, f.previous_rr25].every(valid)) box.append(line("日变化　" + fmt(f.current_rr25 * 100, 5) + " − (" +
        fmt(f.previous_rr25 * 100, 5) + ") ≈ " + pp(f.value)));
      else if (valid(f.value)) box.append(note("原结果未保存完整的两日 RR25 水平。"));
      box.append(note("按日变化的绝对值排位。正值表示认购相对认沽走强，负值表示认沽相对认购走强。"));
    },
    term_spread(box, f, l) {
      box.append(calc("利差 = 30 天平值 IV − 60 天平值 IV\n日变化 = 当日利差 − 上一交易日利差"));
      if (valid(f.value)) {
        box.append(line("当日利差　" + ([l.short_atm_iv, l.long_atm_iv].every(valid) ?
          pct(l.short_atm_iv) + " − " + pct(l.long_atm_iv) + " ≈ " : "") + pp(f.value)));
        if (valid(f.change)) box.append(line((f.previous_day || "上一交易日") + " 利差 " + pp(f.previous_spread) + "，日变 " + pp(f.change)));
        const zero = f.value <= 0 && valid(f.inversion_percentile);
        const spread = zero ? "非倒挂，按规则记 0%" + (valid(f.inversion_baseline_count) ? " · 有效 " + f.inversion_baseline_count + " 日" : "") :
          fraction(f.inversion_percentile, f.inversion_baseline_count, f.inversion_below_count);
        const change = fraction(f.change_percentile, f.change_baseline_count, f.change_below_count);
        for (const [path, text] of [["spread", "倒挂水平　" + spread], ["change", "日变化强度　" + change]]) {
          box.append(line(text + (f.ranking_basis === path ? " · 采用" : ""), f.ranking_basis === path ? "metric-chosen" : ""));
        }
        if (!valid(f.change)) box.append(note("缺少可比较的前一交易日利差，日变化路径不可用。"));
      }
      box.append(note("正利差按历史利差排位，非正利差在样本充足时记零。日变化按绝对值排位。取较高的有效分位，相同取水平。"));
    },
    curvature(box, f, l) {
      box.append(calc("右侧权重 = (中间行权价 − 左侧行权价) / (右侧行权价 − 左侧行权价)\n插值 IV = 左 IV + (右 IV − 左 IV) × 右侧权重\n局部曲率 = |中间 IV − 插值 IV|"));
      if (Array.isArray(l.strikes)) {
        box.append(line((l.side === "C" ? "认购" : l.side === "P" ? "认沽" : "") + "行权价　" + l.strikes.map(num).join(" / ")));
        if (Array.isArray(l.ivs) && l.ivs.length === 3 && l.ivs.every(valid) && valid(l.right_weight)) {
          box.append(line("对应 IV　" + l.ivs.map(pct).join(" / ")),
            line("右侧权重 " + num(l.right_weight) + "，插值 IV " + pct(l.neighbor_estimate)),
            line("|" + pct(l.ivs[1]) + " − " + pct(l.neighbor_estimate) + "| ≈ " + pp(f.value)));
        } else {
          box.append(line("插值 IV " + pct(l.neighbor_estimate) + "，有符号残差 " + pp(l.signed_residual)),
            note("原结果未保存三点 IV 与权重。"));
        }
      }
      box.append(note("只比较同到期日、同购沽方向的相邻三档。取绝对残差最大的一组排位，保留凸起或凹陷方向。"));
    },
    concentration(box, f, l, c) {
      box.append(calc("区域占比 = 区域内敏感度绝对值之和 / 全截面敏感度绝对值之和\n集中度 = max(Gamma 峰值占比，Vega 峰值占比)"));
      for (const key of ["gamma", "vega"]) {
        const peak = l.peaks?.[key];
        if (!peak) continue;
        const ratio = [peak.numerator, peak.denominator].every(valid) && peak.denominator > 0 ?
          num(peak.numerator) + " / " + num(peak.denominator) + " ≈ " : "";
        box.append(line((key === "vega" ? "Vega" : "Gamma") + "　" + (peak.region || "") +
          (valid(peak.count) ? " · " + peak.count + " 份合约" : "")),
          line(ratio + percent(peak.share) +
            (key === l.greek ? " · 采用" : ""), key === l.greek ? "metric-chosen" : ""));
      }
      box.append(note("按期限与行权价 / 标的价划分九区。" + (c.concentration_bins ? c.concentration_bins + "。" : "")));
      if (c.concentration_basis) box.append(note(c.concentration_basis));
    }
  };

  function display(risk, measure, gradeTag) {
    const record = source.value === "overlay" ? risk.scenario : risk;
    const key = list.value, f = record.features?.[key] || {}, c = risk.calibration || {};
    const version = risk.rule_version;
    const hasCuts = Array.isArray(c.percentiles) && c.percentiles.length === 3 && c.percentiles.every(valid);
    const supported = version === "50etf-daily-v5" && c.rank_comparison === "<" && hasCuts &&
      [c.window,c.min_observations,c.mad_scale,c.iv_window,c.iv_min_observations].every(valid);
    const result = node("section", null, "metric-result");
    const top = node("div", null, "metric-outcome");
    top.append(node("strong", measure(key, f)), gradeTag(f.level));
    result.append(top);
    const place = featureLocation(key, f);
    if (place !== "—") result.append(note(place));
    const nonInverted = supported && key === "term_spread" && f.ranking_basis === "spread" &&
      valid(f.value) && f.value <= 0 && f.percentile === 0;
    if (nonInverted) result.append(line("非倒挂，按规则记 0%"));
    else result.append(line("历史分位　" + fraction(f.percentile, f.baseline_count, f.below_count)));
    if (hasCuts) {
      const marks = node("div", null, "metric-scale");
      const [a, b, d] = c.percentiles.map(percent);
      ["< " + a, "[" + a + ", " + b + ")", "[" + b + ", " + d + ")", "≥ " + d].forEach((label, level) => {
        const mark = node("span", level + " 级");
        mark.append(node("small", label));
        if (f.level === level) mark.setAttribute("aria-current", "true");
        marks.append(mark);
      });
      result.append(marks);
    }
    body.replaceChildren(result);
    const missing = record.missing_indicators?.find(issue => issue.name === key);
    if (f.level == null) body.append(line(missing?.reason || "该项不可评估，原结果未记录具体原因。", "metric-gap"));
    if (supported) {
      const box = node("section", null, "metric-method");
      box.append(node("h3", valid(f.value) ? "公式与本次代入" : "计算方法"));
      methods[key](box, f, f.location || {}, c);
      body.append(box);
    } else {
      body.append(note("沿用原记录的分位与等级。旧版未提供可核对的完整公式参数。"));
    }
    const baseline = record.baseline || risk.baseline || {};
    body.append(node("h3", "分级依据"));
    if (supported) {
      body.append(line("分位 = 强度严格低于本次的历史日数 / 有效日数。相等值只计入分母。"),
        note("使用此前完整 " + c.window + " 个交易日，不含当日。每条序列至少 " + c.min_observations +
          " 个有效值。展示值已舍入，定级使用原值。"));
    } else if (valid(c.window)) {
      body.append(note("原记录的历史窗口为 " + c.window + " 个交易日" +
        (valid(c.min_observations) ? "，至少 " + c.min_observations + " 个有效值。" : "。")));
    }
    if (baseline.start && baseline.end) body.append(note((risk.simulation ? "模拟历史" : "历史区间") +
      "　" + baseline.start + " 至 " + baseline.end + (valid(baseline.count) ? " · " + baseline.count + " 日" : "")));
    body.append(note("规则版本　" + (version || "原结果未记录")));
    dialog.querySelector(".metric-scroll").scrollTop = 0;
  }

  function open(risk, state, key, measure, gradeTag) {
    const date = risk.simulation?.version === "SIM-DESK-V2" ? "" : risk.as_of;
    $("metric-context").textContent = [state, date, $("source-badge").textContent].filter(Boolean).join(" · ");
    message("metric-stale", state !== "历史回放" && !$("draft-message").hidden ? "下方为上次运行结果，尚未按新条件更新。" : "");
    selectChoices("metric-key", Object.entries(features), key);
    source.hidden = !risk.scenario;
    source.value = risk.scenario ? "overlay" : "base";
    list.onchange = source.onchange = () => display(risk, measure, gradeTag);
    display(risk, measure, gradeTag);
    dialog.showModal();
  }
  function close() {
    if (dialog.open) dialog.close();
  }
  $("metric-close").onclick = close;
  dialog.onclick = e => {
    if (e.target === dialog && e.clientX < dialog.getBoundingClientRect().left) close();
  };
  $("metric-basis").onclick = () => {
    close();
    const panel = $("calibration-panel");
    panel.open = true;
    panel.querySelector("summary").focus({preventScroll:true});
    panel.scrollIntoView({block:"center"});
  };
  return {open, close};
})();
