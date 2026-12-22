"use strict";

// 只用文本节点和本机绘制的图形。回答和历史记录不能提供 HTML、URL 或绘图脚本。
const qaDisplay = (() => {
  const fmt = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 6});
  const show = value => value == null ? "缺失" : typeof value === "number" ? fmt.format(value) : String(value);
  const money = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});

  function inline(parent, text) {
    const heading = /^#{1,4} +/.test(text);
    if (heading) parent.classList.add("qa-lead");
    text = text.replace(/^#{1,4} +/, "").replace(/^[-*] +/, "• ");
    for (const part of text.split(/(\*\*[^*\n]+\*\*|\x60[^\x60\n]+\x60)/)) {
      if (/^\*\*[^*]+\*\*$/.test(part)) parent.append(node("strong", part.slice(2, -2)));
      else if (/^\x60[^\x60]+\x60$/.test(part)) parent.append(node("code", part.slice(1, -1)));
      else parent.append(part);
    }
  }
  function table(data, open) {
    const box = node("details", "", "qa-data");
    box.open = open && data.rows.length <= 8;
    box.append(node("summary", data.title + " · " + data.rows.length + " 行"));
    const wrap = node("div", "", "qa-grid");
    wrap.tabIndex = 0;
    const grid = node("table");
    grid.setAttribute("aria-label", data.title);
    const header = grid.createTHead().insertRow();
    for (const value of data.columns) {
      const th = node("th", value);
      th.scope = "col";
      header.append(th);
    }
    const body = grid.createTBody();
    for (const line of data.rows) {
      const tr = body.insertRow();
      for (const cell of line) tr.append(node("td", show(cell), cell == null ? "qa-gap" : ""));
    }
    wrap.append(grid);
    box.append(wrap);
    return box;
  }
  function chart(data) {
    const {labels, unit, values, kind} = data;
    const title = data.title + (unit && !data.title.endsWith(unit) ? " · " + unit : "");
    const figure = node("figure", "", "qa-chart");
    figure.append(node("figcaption", title));
    const nums = values.filter(Number.isFinite);
    if (!nums.length) {
      figure.append(node("p", "本区间无有效值"));
      return figure;
    }
    const min = Math.min(0, ...nums), max = Math.max(0, ...nums);
    const range = max - min || 1;
    if (kind === "bar") {
      const zero = -min * 100 / range;
      for (const [i, label] of labels.entries()) {
        const v = values[i];
        const row = node("div", "", "qa-bar-row");
        const track = node("div", "", "qa-bar-track");
        const bar = node("span", "", v < 0 ? "qa-negative" : "");
        const axis = node("i");
        axis.style.left = zero + "%";
        bar.style.left = Math.min(zero, (v - min) * 100 / range) + "%";
        bar.style.width = (v == null ? 0 : Math.abs(v) * 100 / range) + "%";
        track.append(bar, axis);
        row.append(node("span", label), track, node("b", show(v)));
        figure.append(row);
      }
      return figure;
    }
    const el = (type, attrs, text) => {
      const shape = document.createElementNS("http://www.w3.org/2000/svg", type);
      for (const [k, v] of Object.entries(attrs)) shape.setAttribute(k, v);
      if (text != null) shape.textContent = text;
      return shape;
    };
    const svg = el("svg", {viewBox:"0 0 320 144", role:"img", "aria-label": title + "，明细见下表"});
    const x = i => labels.length === 1 ? 177 : 60 + 247 * i / (labels.length - 1);
    const y = v => 16 + (max - v) * 98 / range;
    for (const value of new Set([max, 0, min])) {
      const py = y(value);
      svg.append(el("line", {x1:60, x2:307, y1:py, y2:py, stroke:value ? "#dbe5e0" : "#849d96"}));
      if (value === 0 || Math.abs(py - y(0)) > 13)
        svg.append(el("text", {x:54, y:py + 4, "text-anchor":"end"}, show(Number(value.toPrecision(4)))));
    }
    let path = "", gap = true;
    values.forEach((v, i) => {
      if (v == null) { gap = true; return; }
      path += (gap ? "M" : "L") + x(i) + " " + y(v);
      gap = false;
    });
    svg.append(el("path", {d:path, fill:"none", stroke:"#177763", "stroke-width":1.8}));
    values.forEach((v, i) => {
      const point = el("circle", {cx:x(i), cy:y(v ?? 0), r:v == null || values.length < 50 ? 3 : 1.5,
        fill:v == null ? "#fff" : "#177763", stroke:v == null ? "#a45c1d" : "none"});
      point.append(el("title", {}, labels[i] + " · " + show(v) + (v == null ? "" : " " + unit)));
      svg.append(point);
    });
    svg.append(el("text", {x:60, y:136}, labels[0]));
    if (labels.length > 1) svg.append(el("text", {x:307, y:136, "text-anchor":"end"}, labels.at(-1)));
    figure.append(svg);
    if (nums.length < values.length) figure.append(node("small", "空心圆标记缺失日，折线在此断开。"));
    return figure;
  }
  // 摘要表只摘取已核实的原表字段，不在浏览器二次计算损益或限额。
  function comparison(data) {
    const limit = data.tables.find(t => t.title === "一阶损益与限额核对");
    const source = limit || data.tables.find(t => t.title === "一阶模拟损益及敞口");
    if (!source || !source.rows.length || source.columns[2] !== "模拟损益（元）") return null;
    const currency = n => Number.isFinite(n) ? money.format(n) : "缺失";
    const summary = {
      title: limit ? "一阶模拟损益与限额核对（元）" : "一阶模拟损益对比（元）",
      columns: ["情景与仓位", "模拟损益", limit ? "限额核对" : "较原报告"],
      rows: source.rows.map(([scenario, book, pnl, delta, status, gap]) => {
        const label = scenario.replace("（原情景）", "") + " · " + book;
        if (!limit) return [label, currency(pnl), currency(delta)];
        const verdict = status === "超限" ? "超 " + currency(gap) :
          status === "未超限" ? "余 " + currency(gap) : status;
        return [label, currency(pnl), verdict];
      }),
    };
    const card = table(summary, true);
    card.classList.add("qa-comparison");
    if (limit) {
      const caption = card.querySelector("summary");
      caption.textContent = "一阶模拟损益 · 限额 " + currency(limit.rows[0][3]) + " 元";
      card.querySelectorAll("tbody tr").forEach((tr, i) =>
        tr.classList.toggle("qa-excess", limit.rows[i][4] === "超限"));
    }
    return card;
  }
  function calculation(row, data) {
    const box = node("section", "", "qa-computed");
    const more = node("details", "", "qa-basis qa-data");
    more.append(node("summary", "核对依据与明细"));
    const q = row.question || "";
    const brief = /只(?:想)?(?:要|需|给|看|说|报|告诉|返回|显示)|仅(?:需|给|要|看|返回)/.test(q) &&
      /结果|数字|数值|这个数|答案|一句话|金额/.test(q);
    const askFormula = /算式|公式|计算过程|如何计算|怎么算|推导/.test(q);
    const askChart = /画|绘|图表|走势|曲线|趋势/.test(q);
    const askGrade = /等级|几级|预警/.test(q) && !/损益|亏损|损失|限额|超限|盈亏/.test(q);
    const compact = !brief && !askGrade && comparison(data);
    const hits = data.tables.find(t => t.title === "命中明细");
    const focus = !brief && !compact && (hits || data.tables.find(t =>
      t.title.startsWith("全仓敞口") || t.title === "预设冲击与市场等级"));
    for (const text of data.limitations) {
      if (row.answer && row.answer.includes(text)) continue;
      // 只有已知的通用说明可以折叠。数据不足、未执行、回退及未知告警保持可见。
      const general = /^(沿用同一模拟基准|模拟损益仅反映一阶|Vega 沿用报告敞口单位)/.test(text);
      const covered = text.startsWith("缺失原因包括") && /缺失|缺测|缺少|无法确认/.test(row.answer);
      (general || covered ? more : box).append(node("p", text, general || covered ? "qa-origin" : "qa-limit"));
    }
    if (compact) box.append(compact);
    if (focus) box.append(table(focus, true));
    for (const text of data.formulas) {
      const visible = askFormula && !brief && !/[÷×=≈]/.test(row.answer);
      (visible ? box : more).append(node("div", text, "qa-equation"));
    }
    for (const c of data.charts) {
      const visible = !brief && (askChart || c.kind === "line" || (askGrade && c.values.length > 1));
      (visible ? box : more).append(chart(c));
    }
    const other = data.tables.filter(t => t !== focus);
    other.forEach((t, i) => more.append(table(t, !i && other.length === 1)));
    more.append(node("p", data.source, "qa-origin"));
    box.append(more);
    return box;
  }
  function append(item, row) {
    for (const data of row.display || []) {
      item.append(calculation(row, data));
    }

  }
  return {append, inline};
})();
