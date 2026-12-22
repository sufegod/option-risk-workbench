"use strict";

// 历史查看只切换记录区。正式任务、报告和问答会话仍由工作台管理。
(() => {
  const root = $("records"), panel = $("record-execution"), archive = $("archive");
  const formal = $("execution");
  const missing = "未记录";
  const kinds = {report:"报告解读", calculation:"问答计算", rule:"规则处理", clarification:"问题澄清"};
  const outcomes = {
    answered:"已答复", rule:"已拒绝", clarification:"需澄清", partial:"部分完成", fallback:"采用程序结果",
    mixed:"部分表述已替换", failed:"失败", interrupted:"已中断", pending:"进行中"
  };
  const results = {
    ok:"成功", incomplete:"结果不完整", denied:"已拒绝", unavailable:"服务不可用", auth:"鉴权失败",
    timeout:"超时", invalid:"校验失败", busy:"服务繁忙", failed:"失败", audit:"审计失败", interrupted:"已中断"
  };
  const validation = {passed:"通过", partial:"部分通过", rejected:"未通过"};
  const mcpTools = new Set(["case__history_stats", "risk__scenario_compare"]);
  const hasReport = task => task?.report_path && ["completed", "partial"].includes(task.status);
  const time = ms => !Number.isFinite(ms) ? missing : ms < 1000 ? ms + " ms" : fmt(ms / 1000) + " 秒";
  const amount = n => Number.isFinite(n) ? fmt(n) : missing;
  const date = value => value && Number.isFinite(Date.parse(value))
    ? new Date(value).toLocaleString("zh-CN", {hour12:false, timeZone:"Asia/Shanghai"}) : missing;
  const button = (title, action, cls = "subtle") => {
    const el = node("button", title, cls);
    el.type = "button";
    el.addEventListener("click", action);
    return el;
  };
  // 列表只加载公开摘要。查阅详情时保存筛选和原位置，不替换工作台当前报告。
  const list = $("history"), grid = $("record-grid"), scroll = $("record-scroll");
  const query = $("record-query"), day = $("record-day"), market = $("record-market");
  const state = $("record-state"), currentOnly = $("record-current"), heading = $("record-heading");
  let view = null, live = null, listKey, timer, searchTimer;
  let filter = "all", related, returnList, savedPosition, page = 1, anchor = "";
  const selectedId = () => window.reportQA.currentId();
  const tabs = Object.entries({all:"全部记录", analysis:"风险分析", qa:"报告问答"}).map(([key,title]) => {
    const tab = button(title, () => { filter = key; resetPage(); }, "record-tab");
    tab.dataset.kind = key;
    tab.append(node("span", "", "record-badge"));
    $("record-tabs").append(tab);
    return tab;
  });

  function queryParams() {
    return {kind:filter, q:query.value.trim(), day:day.value, source:market.value, status:state.value,
      trace_id:related?.id || (currentOnly.checked ? selectedId() : "") || "", page, anchor};
  }
  function restoreParams(p = {}) {
    filter = p.kind || "all";
    query.value = p.q || "";
    day.value = p.day || "";
    market.value = p.source || "all";
    state.value = p.status || "all";
    currentOnly.checked = !!p.trace_id && selectedId() === p.trace_id;
    page = p.page || 1;
    anchor = p.anchor || "";
  }
  const listTime = value => {
    const parsed = date(value);
    if (parsed === missing) return node("span",missing,"record-date");
    const [day, stamp] = parsed.split(" ");
    const el = node("span", stamp || parsed, "record-date");
    if (stamp) el.append(node("small", day));
    return el;
  };
  function badge(row) {
    const isQA = row.kind === "qa";
    if (isQA) return status({status:row.status,execution:{outcome:row.outcome}});
    const origin = row.generation || row.result?.report?.reading?.generation;
    const local = {local:"本地解读",mixed:"部分本地解读"}[origin];
    const tag = node("span", [statuses[row.status] || missing, local].filter(Boolean).join(" · "), "tag");
    tag.dataset.status = local && row.status === "completed" ? "partial" : row.status;
    return tag;
  }
  function titleFor(row) {
    return row.kind === "qa" ? row.question || "问题未记录" :
      row.task?.inputs?.goal?.trim() || "综合风险分析";
  }
  function listRow(row) {
    const isQA = row.kind === "qa", info = taskInfo({...row.task,result:{risk:{valid_indicator_count:row.valid_indicator_count}}});
    const item = node("div", "", "record-row record-item");
    item.dataset.trace = row.trace_id;
    const type = node("span", isQA ? "报告问答" : "风险分析", "record-type");
    if (isQA) {
      item.dataset.request = row.request_id;
      type.classList.add("is-question");
    }
    const context = node("div", "", "record-context");
    const title = button(titleFor(row), () => inspect(row.trace_id, row, row.request_id), "record-title");
    title.title = title.textContent;
    const sub = node("span", "", "record-sub");
    const category = operations[row.operation]?.type || kinds[row.qa_kind];
    if (isQA) sub.append(node("span", ["第 " + row.round + " 轮",category].filter(Boolean).join(" · "), "record-index"));
    else if (row.alert_level != null) {
      const level = node("span", row.alert_level ? row.alert_level + " 级预警" : "0 级 · 无预警", "grade");
      level.dataset.grade = row.alert_level;
      sub.append(level);
    }
    const source = node("span", info.source, "record-source");
    source.title = info.source;
    if (!isQA && row.alert_level == null && hasReport(row.task) && row.valid_indicator_count === 0)
      sub.append(node("span", "无法定级", "record-index"));
    sub.append(source);
    if (!isQA && row.qa_count > 0) {
      const qa = button("问答 " + row.qa_count + " 轮", () => showRelated(row.trace_id, info.source), "record-link");
      sub.append(qa);
    }
    context.append(title, sub);
    const elapsed = row.elapsed_ms == null && ["pending","running","queued"].includes(row.status) ?
      "—" : time(row.elapsed_ms);
    item.append(type, context, listTime(row.created_at), node("span", elapsed, "record-elapsed"), badge(row),
      node("span", "", "record-chevron"));
    return item;
  }
  function position() {
    const item = document.activeElement?.closest(".record-item");
    return {top:grid.scrollTop, trace:item?.dataset.trace, id:item?.dataset.request};
  }
  function restorePosition(saved) {
    grid.scrollTop = saved?.top || 0;
    if (saved?.trace) {
      const item = [...list.children].find(el => el.dataset.trace === saved.trace && el.dataset.request === saved.id);
      item?.querySelector(".record-title")?.focus({preventScroll:true});
    }
  }
  function showRelated(id, source) {
    if (!related) returnList = {params:queryParams(), pos:view ? savedPosition : position()};
    related = {id, source};
    restoreParams({kind:"qa"});
    toList();
  }
  function resetPage() {
    clearTimeout(searchTimer);
    page = 1;
    anchor = "";
    return search();
  }
  async function search(saved) {
    if (!root.open || view) return;
    clearTimeout(timer);
    const key = listKey = Symbol();
    message("history-error", "");
    currentOnly.disabled = !selectedId() || !!related;
    if (currentOnly.disabled) currentOnly.checked = false;
    const relation = $("record-related");
    relation.hidden = !related;
    if (related) {
      const undo = button("返回原列表", () => {
        related = null;
        restoreParams(returnList.params);
        toList(returnList.pos);
      }, "manage-link");
      relation.replaceChildren(undo, node("span", "关联报告 · " + related.source));
    }
    day.disabled = market.value === "simulated";
    if (day.disabled) day.value = "";
    for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab.dataset.kind === filter));
    $("record-prev").disabled = $("record-next").disabled = true;
    message("record-notice","");
    list.setAttribute("aria-busy","true");
    list.inert = true;
    try {
      const params = queryParams();
      if (!params.anchor) delete params.anchor;
      const data = await window.reportQA.searchRecords(params);
      if (listKey !== key || !root.open || view) return;
      page = data.page;
      anchor = data.anchor;
      for (const tab of tabs) {
        const n = data.counts[tab.dataset.kind];
        tab.lastElementChild.textContent = n == null ? "—" : amount(n);
      }
      message("record-notice", data.notice);
      $("record-total").textContent = "共 " + amount(data.total) + " 条";
      $("record-page").textContent = page + " / " + data.pages;
      $("record-prev").disabled = page <= 1;
      $("record-next").disabled = page >= data.pages;
      list.replaceChildren(...data.rows.map(listRow));
      if (!data.rows.length) list.append(node("p", data.notice || "没有符合条件的记录。", "empty"));
      list.inert = false;
      restorePosition(saved);
      if (data.rows.some(r => ["pending","queued","running"].includes(r.status))) {
        timer = setTimeout(() => search(position()), 2200);
      }
    } catch (err) {
      if (listKey !== key || !root.open || view) return;
      message("history-error", "任务记录暂时无法读取，请刷新重试。" + (err.status ? err.message : ""));
      list.replaceChildren();
      $("record-page").textContent = $("record-total").textContent = "—";
      for (const tab of tabs) tab.lastElementChild.textContent = "—";
    } finally {
      if (listKey === key) {
        list.setAttribute("aria-busy","false");
        list.inert = false;
      }
    }
  }

  function toList(saved) {
    clearTimeout(timer);
    view = null;
    panel.hidden = true;
    archive.hidden = false;
    heading.textContent = "任务记录";
    $("record-qa").replaceChildren();
    if (!root.open) root.showModal();
    search(saved);
  }

  function status(row) {
    const outcome = row.execution?.outcome;
    const label = outcomes[outcome] || {pending:"进行中", failed:"失败", answered:"已答复"}[row.status];
    const tag = node("span", [label, row.status === "unsaved" && "未保存"].filter(Boolean).join(" · ") || missing, "tag");
    if (row.status === "pending") tag.dataset.status = "running";
    else if (row.status === "failed" || ["failed","interrupted"].includes(outcome)) tag.dataset.status = "failed";
    else if (row.status === "unsaved" || ["fallback","mixed","partial","clarification"].includes(outcome))
      tag.dataset.status = "partial";
    else if (outcome === "rule" || !label) tag.dataset.status = "neutral";
    return tag;
  }

  const operations = {
    case__history_stats: {type:"历史统计", action:"核算历史数据", title:"MCP 调用 · 历史统计"},
    risk__scenario_compare: {type:"情景试算", action:"对比情景与持仓影响", title:"MCP 调用 · 情景试算"},
    local: {type:"持仓补算", action:"补算持仓指标", title:"本地持仓补算"}
  };

  function checklist(row) {
    const list = node("ol", "", "plan"), e = row.execution || {};
    function add(title, detail) {
      const item = node("li");
      item.append(node("strong", (list.childElementCount + 1) + ". " + title));
      if (detail) item.append(node("div", detail, "evt-detail"));
      list.append(item);
    }
    if (row.status === "pending") {
      // 运行中只有阶段通知。未收到实际回执前，不显示调用数量、用量或结果。
      for (const step of row.steps || []) {
        if (step.label.endsWith("完成")) continue;
        add(step.label.replace(/^正在核算/, ""));
      }
      if (!list.childElementCount) add("等待本轮进度");
      return list;
    }
    if (e.calls?.some(c => c.stage === "plan")) add("确认计算范围", "核对本轮提问与原报告中的分析条件");
    for (const {operation} of e.events || []) {
      const label = operations[operation]?.action;
      if (label) add(label, operation === "local" ? "本地持仓补算" : operation);
    }
    if (e.calls?.some(c => c.stage === "explain")) {
      if (e.kind === "report") add("解读报告", "根据原报告和快照回答本轮问题");
      else if (e.events?.length) add("解读核算结果", "结合本轮核算结果生成答复");
      else add("解读本轮问题");
    }
    if (e.kind === "rule") add("检查问题范围", "按报告问答规则处理");
    if (e.kind === "clarification") add("澄清问题", "需要补充分析条件");
    if (e.outcome === "fallback") add("采用程序结果", "使用已核实的内容答复");
    if (!list.childElementCount && row.steps?.some(step => step.label === "核对报告与快照"))
      add("核对报告与快照");
    return list.childElementCount ? list : node("p", "该轮未记录执行清单。", "muted");
  }

  function eventHead(ms, title, state, bad) {
    const head = node("span", "", "evt-head");
    if (Number.isFinite(ms)) head.append(node("span", "+" + time(ms), "evt-time"));
    head.append(node("strong", title, "evt-name"));
    if (state) head.append(node("span", state, bad ? "event-bad" : "record-state"));
    return head;
  }

  function modelNode(call, index, ms) {
    const item = node("li"), fold = node("details", "", "record-call"), head = node("summary");
    fold.dataset.call = index;
    const stage = {plan:"模型规划", replan:"模型调整计划", explain:"模型解读"}[call.stage] || "模型调用";
    const check = "校验" + (validation[call.validation] || missing);
    const state = call.status === "ok" ? check : results[call.status] || missing;
    const bad = call.status !== "ok" || ["partial","rejected"].includes(call.validation);
    const model = call.actual_model || (call.model ? "请求 " + call.model : "型号未记录");
    const brief = [model, time(call.latency_ms), "Tokens " + amount(call.total_tokens)];
    head.append(eventHead(ms, stage, state, bad), node("span", brief.join(" · "), "evt-detail"));
    fold.append(head,modelFacts(call));
    item.append(fold);
    return item;
  }

  function modelFacts(call) {
    const facts = node("dl", "", "record-facts");
    for (const [label, value] of [["请求模型", call.model], ["返回模型", call.actual_model],
      ["请求档位", efforts[call.reasoning_effort]], ["模型调用", results[call.status]],
      ["内容校验", validation[call.validation]], ["输入 Tokens", amount(call.input_tokens)],
      ["输出 Tokens", amount(call.output_tokens)], ["推理 Tokens", amount(call.reasoning_tokens)]]) {
      facts.append(node("dt", label), node("dd", value || missing));
    }
    return facts;
  }

  function operationNode(event, ms, end) {
    const item = node("li"), title = operations[event.operation]?.title || "操作未记录";
    const extra = [event.operation,"核算耗时 " + time(event.elapsed_ms)];
    if (Number.isFinite(end)) extra.push("结束于 +" + time(end));
    item.append(eventHead(ms, title, results[event.status] || missing, event.status !== "ok"),
      node("div", extra.join(" · "), "evt-detail"));
    return item;
  }

  function timeline(row) {
    const section = node("section"), list = node("ol", "", "events"), steps = row.steps || [];
    const {calls = [], events = []} = row.execution || {};
    const usedCalls = new Set(), usedEvents = new Set();
    const ends = new Map();
    for (const step of steps) {
      if (Number.isInteger(step.event_index))
        ends.set(step.event_index, ends.has(step.event_index) ? step.ms : null);
    }
    const heading = node("h3", "调用时间线");
    heading.append(node("span", "累计耗时", "record-clock"));
    section.append(heading);
    // 只有后端验证过的轮内索引才能合并。无关联的历史记录保留原始进度与独立明细。
    for (const [i, step] of steps.entries()) {
      const {call_index: c, event_index: e, ms} = step;
      if (Number.isInteger(c) && calls?.[c]) {
        list.append(modelNode(calls[c], c, ms));
        usedCalls.add(c);
      } else if (Number.isInteger(e) && events?.[e]) {
        if (usedEvents.has(e)) continue;
        list.append(operationNode(events[e], ms, ends.get(e)));
        usedEvents.add(e);
      } else {
        const item = node("li");
        const terminal = ["答复完成", "本轮未完成"].includes(step.label);
        const active = row.status === "pending" && i === steps.length - 1 && !step.label.endsWith("完成");
        const outcome = row.execution?.outcome;
        const knownOutcome = terminal && outcomes[outcome];
        const title = knownOutcome ? (outcome === "answered" ? "答复完成" : outcomes[outcome]) : step.label;
        const bad = knownOutcome ? ["partial","failed","interrupted"].includes(outcome) : step.label.endsWith("未完成");
        item.append(eventHead(ms, title, active ? "进行中" : "", bad));
        if (bad) item.className = "event-bad";
        list.append(item);
      }
    }
    if (steps.length) section.append(list);
    else section.append(node("p", row.status === "pending" ? "等待本轮进度…" : "该轮未记录时间线。", "muted"));
    const rest = node("ol", "", "record-unlinked");
    calls?.forEach((call, i) => { if (!usedCalls.has(i)) rest.append(modelNode(call, i)); });
    events?.forEach((event, i) => { if (!usedEvents.has(i)) rest.append(operationNode(event)); });
    if (rest.childElementCount) section.append(node("h4", "调用明细 · 未关联时间点"), rest);
    return section;
  }

  function visibleSteps(row) {
    // 以本轮唯一的动作编号匹配起止回执，同毫秒发生的其他动作仍独立显示。
    const starts = new Map(), visible = [];
    for (const step of row.timeline) {
      if (step.kind === "action" && Number.isInteger(step.number)) {
        const first = starts.get(step.number);
        if (step.status === "进行中") starts.set(step.number, {...step});
        else if (first?.label === step.label && step.ms >= first.ms) {
          Object.assign(first, {status:step.status, summary:step.summary || first.summary,
            details:{...first.details,...step.details}, elapsed_ms:step.ms-first.ms});
          starts.delete(step.number);
          continue;
        }
      }
      visible.push(starts.get(step.number) || step);
    }
    return visible;
  }

  function progressTimeline(row) {
    const section = node("section"), list = node("ol", "", "events");
    const heading = node("h3", "调用时间线");
    heading.append(node("span","北京时间 · 累计耗时","record-clock"));
    section.append(heading, list);
    const links = new Set();
    const steps = visibleSteps(row);
    for (const [i, entry] of steps.entries()) {
      const item = node("li");
      const at = date(entry.at);
      const when = at === missing ? "" : at.split(" ").at(-1);
      const head = node("span", "", "evt-head");
      const instant = node("span", [when, Number.isFinite(entry.ms) ? "+" + time(entry.ms) : ""].filter(Boolean).join("  "), "evt-time");
      if (when) instant.title = at;
      const bad = /未通过|失败|拒绝|超时|中断|降级|部分|未授权|不可用|不完整|繁忙|无效|异常|程序结果/.test(entry.status);
      const state = entry.status !== "进行中" ? entry.status :
        entry.kind === "action" ? (row.status === "pending" ? "进行中" : "未记录结果") :
        i + 1 < steps.length || row.status !== "pending" ? "开始" : "进行中";
      const title = entry.kind === "action" && entry.number ? "第 " + entry.number + " 步 · " + entry.label : entry.label;
      head.append(instant, node("strong", title, "evt-name"),
        node("span", state, bad ? "event-bad" : "record-state"));
      const call = row.execution?.calls?.[entry.call_index];
      const cost = Number.isFinite(entry.elapsed_ms) ? entry.elapsed_ms : call?.latency_ms;
      const duration = entry.event_index != null ? "核算及校验耗时 " : "耗时 ";
      const brief = [entry.summary, call?.actual_model || call?.model, Number.isFinite(cost) && duration + time(cost),
        call?.total_tokens != null && "Tokens " + amount(call.total_tokens)].filter(Boolean);
      const content = [head];
      if (brief.length) content.push(node("span", brief.join(" · "), "evt-detail"));
      const facts = node("dl", "", "record-facts");
      if (call) {
        links.add(entry.call_index);
        facts.append(...modelFacts(call).children);
      }
      for (const [k,v] of Object.entries(entry.details || {})) {
        facts.append(node("dt",k),node("dd",v));
      }
      if (facts.childElementCount) {
        const fold = node("details", "", "record-call"), summary = node("summary");
        fold.dataset.call = "step-" + i;
        summary.append(...content);
        fold.append(summary,facts);
        item.append(fold);
      } else item.append(...content);
      if (bad) item.classList.add("event-bad");
      list.append(item);
    }
    // 执行被中断时可能只有调用明细而缺少返回节点。保持独立展示，不按顺序猜配。
    const rest = node("ol","","record-unlinked");
    row.execution?.calls?.forEach((call,i) => { if (!links.has(i)) rest.append(modelNode(call,i)); });
    if (rest.childElementCount) section.append(node("h4", "调用明细 · 未关联时间点"), rest);
    return section;
  }

  function evidencePlan(row) {
    // 同一步骤的开始与完成只占一行。未实际执行的候选不能算作工具调用。
    const steps = new Map(), panel = node("div", "", "evidence-plan"), list = node("ol", "", "plan");
    const pending = row.status === "pending";
    let route, adjustment, stop;
    for (const event of row.timeline) {
      if (event.kind === "route") {
        route = event;
        if (!["未通过","失败"].includes(event.status))
          event.actions?.forEach((title, i) => steps.set(i+1, {title}));
      } else if (event.kind === "adjust") adjustment = event;
      else if (event.kind === "stop") stop = event;
      else if (event.kind === "action" && event.number) {
        const previous = steps.get(event.number);
        steps.set(event.number, {title:event.label, status:event.status, details:{...previous?.details,...event.details}});
      }
    }
    function note(title, text) {
      if (!text) return;
      const block = node("div", "", "plan-note");
      block.append(node("strong",title),node("div",text,"evt-detail"));
      panel.append(block);
    }
    if (route?.details?.["依据"]) note("取证依据", route.details["依据"]);
    for (const [index,step] of steps) {
      const item = node("li"), head = node("div", "", "evt-head");
      const state = !step.status ? (pending && !stop ? "待执行" : "未执行") :
        step.status === "进行中" && (!pending || stop) ? "未记录结果" : step.status;
      const warn = /未|失败|拒绝|超时|中断|部分|不可用|不完整|无效/.test(state);
      head.append(node("strong", index + ". " + step.title), node("span", state, warn ? "event-bad" : "record-state"));
      item.append(head);
      const details = step.details || {};
      const summary = ["依赖","范围","排序依据","选取","指标","统计方式","请求范围","匹配","依据"]
        .map(k => details[k] && (k === "依赖" ? k + details[k] : k === "匹配" ? "匹配 " + details[k] : details[k])).filter(Boolean);
      if (summary.length) item.append(node("div",summary.join(" · "),"evt-detail"));
      list.append(item);
    }
    if (steps.size) panel.append(list);
    else if (route?.summary) note("取证计划",route.summary);
    if (adjustment) note(adjustment.label,adjustment.summary);
    if (stop) {
      note("停止原因",stop.summary);
      const counts = ["取证动作","模型调用"].filter(k=>stop.details?.[k]).map(k=>k + " " + stop.details[k]);
      if (counts.length) panel.append(node("div",counts.join("　·　"),"plan-counts"));
    }
    return panel;
  }

  function qaPlan(row) {
    const e = row.execution || {};
    if (!row.timeline?.length) return checklist(row);
    if (row.timeline.some(s => s.kind === "route" || s.kind === "action")) return evidencePlan(row);
    const list = node("ol", "", "plan");
    function add(title, detail) {
      const item = node("li");
      item.append(node("strong", (list.childElementCount + 1) + ". " + title));
      if (detail) item.append(node("div", detail, "evt-detail"));
      list.append(item);
    }
    for (const step of row.timeline) {
      if (step.kind === "decision" || step.kind === "evidence") add(step.label, step.summary);
    }
    for (const event of e.events || []) {
      const op = operations[event.operation];
      if (op) add(op.action, event.operation === "local" ? "本地持仓补算" : event.operation);
    }
    if (e.calls?.some(c=>c.stage === "explain")) add(e.events?.length ? "解读核算结果" : "解读报告");
    if (e.outcome === "fallback") add("采用程序结果", "使用已核实的内容答复");
    const stop = row.timeline.find(s => s.kind === "stop");
    if (stop?.summary) add("停止原因", stop.summary);
    if (list.childElementCount) return list;
    return row.status === "pending" ? node("p", "正在确认本轮处理方式…", "muted") : checklist(row);
  }

  function skillTags(row) {
    const section = node("div", "", "record-skills");
    const groups = new Map();
    for (const skill of row.execution?.skills || []) {
      const roles = (row.timeline || []).filter(t=>t.skill_id === skill.id);
      const group = roles.some(t=>t.kind === "skill") ? "执行技能" :
        roles.some(t=>t.kind === "rule") ? "引用规则" : "技能记录";
      if (!groups.has(group)) {
        const line = node("div", "", "skills");
        line.append(node("small", group));
        section.append(line);
        groups.set(group,line);
      }
      const pill = node("span", itemTitle("skills", skill.id) + " · " + (skill.version ? "v" + skill.version : "版本未记录"));
      pill.title = roles.map(t=>t.summary).filter(Boolean).join(" · ");
      groups.get(group).append(pill);
    }
    if (!groups.size && row.status !== "pending")
      section.append(node("small", row.execution?.skills ? "未加载 Skill" : "Skill 未记录"));
    return section;
  }

  function readOnly(row) {
    const answer = node("details", "", "record-answer");
    answer.append(node("summary", "完整问答及图表"));
    if (row.quote) answer.append(node("blockquote", row.quote, "qa-citation"));
    if (row.answer) {
      const text = node("p");
      qaDisplay.inline(text, row.answer);
      answer.append(text);
    } else answer.append(node("p", row.status === "pending" ? "等待答复。" : "本轮没有答复。", "muted"));
    qaDisplay.append(answer, {question:row.question, answer:row.answer, display:row.display});
    return answer;
  }

  function metrics(pairs) {
    const wrapper = node("div", "", "record-metrics");
    for (const [k,v] of pairs) {
      const item = node("div");
      item.append(node("small", k), node("strong",v));
      wrapper.append(item);
    }
    return wrapper;
  }
  function overview(ctx, row, number) {
    const {task} = ctx;
    const info = taskInfo(task), e = row?.execution || {};
    const risk = task.result?.risk || task.result?.report || {};
    const mcp = e.events?.every(event => event.operation === "local" || mcpTools.has(event.operation))
      ? e.events.filter(event => event.operation !== "local").length : null;
    const title = node("div", "", "record-lead");
    const titleText = row ? row.question : task.inputs?.goal?.trim() || "综合风险分析";
    const subject = row ? ["报告问答", "第 " + number + " 轮", operations[e.events?.length===1 && e.events[0].operation]?.type || kinds[e.kind]].filter(Boolean) : ["风险分析"];
    const badgeLine = node("div", "", "record-sub");
    badgeLine.append(node("strong", subject.join(" · "),"record-index"), row ? status(row) : badge(task));
    title.append(badgeLine,node("h3",titleText || missing));
    const meta = [info.source, row && risk.alert_level != null && "所属报告 " + risk.alert_level + " 级",
      "发起时间（北京） " + date(row ? e.created_at : task.created_at)];
    title.append(node("p", meta.filter(Boolean).join(" · "), "muted"));
    const level = risk.alert_level == null ? (risk.features ? "无法定级" : "—") : risk.alert_level + " 级";
    const values = row ?
      [["模型调用", e.calls ? e.calls.length + " 次" : missing],["MCP 请求", mcp == null ? missing : mcp + " 次"]] :
      [["综合预警", level],["参评指标",risk.valid_indicator_count != null ? risk.valid_indicator_count + " / 5" : missing]];
    const duration = row ? e.elapsed_ms : task.elapsed_ms;
    const tokens = row ? e.total_tokens : task.tokens;
    const busy = row ? row.status === "pending" : ["queued","running"].includes(task.status);
    values.push(["总耗时",busy ? "进行中" : time(duration)],["Tokens",busy ? "—" : amount(tokens)]);
    $("record-summary").replaceChildren(title,metrics(values));
    if (row?.detail || (!row && task.result?.error))
      $("record-summary").append(node("p",row?.detail || task.result.error,"qa-warning"));
    if (row && !row.timeline?.length && row.status !== "pending")
      $("record-summary").append(node("small","历史记录仅展示当时保存的执行步骤。","record-legacy"));
  }
  function back() {
    toList(savedPosition);
  }
  function actions(ctx) {
    const buttons = [button("← 返回列表", back, "manage-link")];
    const {id, target, task, rows} = ctx;
    const report = button("所属风险分析", () => inspect(id));
    if (target) {
      buttons.push(report);
      const index = rows?.findIndex(r=>r.request_id===target) ?? -1;
      for (const [n,label] of [[-1,"上一轮"],[1,"下一轮"]]) {
        const other = index>=0 && rows[index+n]?.request_id;
        const go = button(label, ()=>inspect(id,null,other));
        go.disabled = !other;
        buttons.push(go);
      }
      if (selectedId() === id && index>=0)
        buttons.push(button("查看对应问答", () => openAnswer(target), "primary"));
    } else if (hasReport(task)) {
      const related = button("关联问答" + (rows ? " " + rows.length + " 轮" : ""),
        () => showRelated(id,taskInfo(task).source));
      related.disabled = rows?.length===0;
      const replay = button(selectedId() === id ? "查看报告" : "回放报告", async () => {
        message("history-error","");
        replay.disabled = true;
        await window.replayTask(id, () => root.open && view === ctx);
        replay.disabled = !replayAllowed();
      }, "primary");
      replay.dataset.replay = id;
      replay.disabled = !replayAllowed();
      buttons.push(related, replay);
    }
    $("record-actions").replaceChildren(...buttons);
  }

  function draw(ctx) {
    if (view !== ctx || !root.open || !ctx.task) return;
    const {task,rows,target} = ctx;
    actions(ctx);
    if (!target) {
      overview(ctx);
      renderTask(task, true);
      renderEvents(new Map(ctx.events.map(row=>[row.event_id,row])),task,true);
      formal.hidden = false;
      return;
    }
    if (!rows) return;
    const index = rows.findIndex(r=>r.request_id===target), row = rows[index];
    const area = $("record-qa");
    if (!row) {
      area.replaceChildren();
      $("record-summary").textContent = "该轮问答已清理或暂时不可用，可返回所属风险分析。";
      ctx.snapshot = null;
      return;
    }
    const snapshot = JSON.stringify(row);
    if (snapshot === ctx.snapshot) return;
    ctx.snapshot = snapshot;
    const open = new Set([...area.querySelectorAll("details[open]")].map(el => el.dataset.call || "answer"));
    const top = scroll.scrollTop;
    overview(ctx,row,index+1);
    const info = node("p", "原报告模型　" + taskInfo(task).model, "record-model");
    const code = node("small", "所属任务　" + ctx.id, "record-model");
    info.append(code);
    const columns = node("div", "", "execution-grid record-columns"), left = node("section");
    left.append(node("h3","执行计划"), qaPlan(row));
    columns.append(left,row.timeline?.length ? progressTimeline(row) : timeline(row));
    area.replaceChildren(info,skillTags(row),columns,readOnly(row));
    area.hidden = false;
    for (const fold of area.querySelectorAll(".record-call,.record-answer"))
      fold.open = open.has(fold.dataset.call || "answer");
    scroll.scrollTop = top;
  }

  async function load(ctx) {
    clearTimeout(timer);
    const key = ctx.key = Symbol();
    const path = "/api/tasks/" + encodeURIComponent(ctx.id);
    try {
      message("history-error","");
      const [task,events] = await Promise.all([api(path),ctx.target ? [] : api(path + "/timeline")]);
      if (view !== ctx || ctx.key !== key) return;
      if (task.trace_id !== ctx.id || !Array.isArray(events)) throw new Error();
      ctx.task = task;
      ctx.events = events;
      if (live?.id===ctx.id && selectedId()===ctx.id && window.reportQA.hasSession(ctx.id)) ctx.rows = live.rows;
      draw(ctx);
      if (hasReport(task)) {
        const version = ctx.version;
        const data = await window.reportQA.read(ctx.id);
        if (ctx !== view || ctx.key !== key || ctx.version !== version) return;
        if (live?.id===ctx.id && selectedId()===ctx.id && window.reportQA.hasSession(ctx.id) &&
            live.rows.some(r=>r.status==="pending" && !data.rows.some(d=>d.request_id===r.request_id))) return;
        ctx.rows = data.rows;
        if (data.notice) message("history-error",data.notice);
        draw(ctx);
        if (data.busy && !(live?.id === ctx.id && window.reportQA.hasSession(ctx.id))) timer = setTimeout(()=>load(ctx),1800);
      } else if (["queued","running"].includes(task.status)) timer = setTimeout(()=>load(ctx),1400);
      else if (ctx.target) $("record-summary").textContent = "该任务没有可供查看的报告问答。";
    } catch (err) {
      if (ctx !== view || ctx.key !== key) return;
      if (!ctx.task || (ctx.target && !ctx.rows)) $("record-summary").replaceChildren();
      message("history-error", (ctx.task ? "问答" : "任务") + "记录暂时无法读取，请刷新重试。");
    }
  }

  function inspect(id, brief, target) {
    if (!id) return;
    clearTimeout(timer);
    clearTimeout(searchTimer);
    listKey = null;
    if (!root.open) {
      restoreParams();
      related = null;
      savedPosition = null;
      root.showModal();
    } else if (!view) savedPosition = position();
    archive.hidden = formal.hidden = $("record-qa").hidden = true;
    panel.hidden = false;
    heading.textContent = target ? "报告问答详情" : "风险分析详情";
    $("record-summary").textContent = "正在读取任务记录…";
    $("record-qa").replaceChildren();
    scroll.scrollTop = 0;
    view = {id,target,version:0};
    $("record-copy").textContent = "复制";
    actions(view);
    $("record-actions").firstChild.focus({preventScroll:true});
    return load(view);
  }
  function openAnswer(requestId) {
    if (!requestId || !view || requestId !== view.target || selectedId() !== view.id) return;
    const id = view.id;
    root.close();
    window.reportQA.locate(id,requestId);
  }
  function update(id, rows) {
    const last = rows.at(-1);
    const changed = live?.id !== id || live.length !== rows.length || live.status !== last?.status;
    live = {id,rows,length:rows.length,status:last?.status};
    showRunning();
    if (!root.open) return;
    if (!view && changed) refresh();
    if (view?.id !== id) return;
    if (!rows.length) list.replaceChildren();
    view.version++;
    view.rows = rows;
    draw(view);
  }

  function showRunning() {
    const items = [];
    if (active?.running) {
      const id = active.id;
      items.push(button("风险分析 · 查看进度", () => inspect(id), "record-progress"));
    }
    const row = live?.id && live.id === selectedId() && live.rows.find(r=>r.status==="pending");
    if (row) {
      const id = live.id;
      items.push(button("报告问答 · 查看进度", () => inspect(id,null,row.request_id),"record-progress"));
    }
    $("record-active").replaceChildren(...items);
  }
  function refresh() {
    showRunning();
    if (!root.open) return;
    if (view) return load(view);
    const pos = position();
    anchor = "";
    return search(pos);
  }
  function open() {
    restoreParams();
    related = returnList = null;
    showRunning();
    list.replaceChildren();
    return toList();
  }
  function changePage(by) {
    page += by;
    return search();
  }

  $("open-records").addEventListener("click",open);
  $("report-log").addEventListener("click",()=>inspect($("report-log").dataset.trace));
  $("record-close").addEventListener("click",()=>root.close());
  root.addEventListener("close", () => {
    if (root.open) return;
    clearTimeout(timer);
    clearTimeout(searchTimer);
    listKey = view = null;
    query.value = "";
    list.replaceChildren();
    $("record-qa").replaceChildren();
    $("record-summary").replaceChildren();
  });
  $("record-copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("trace-id").textContent);
      $("record-copy").textContent = "已复制";
      setTimeout(()=>{ $("record-copy").textContent = "复制"; },1600);
    } catch { message("history-error","暂无法复制，请选中任务编号手动复制。"); }
  });
  $("record-prev").addEventListener("click",()=>changePage(-1));
  $("record-next").addEventListener("click",()=>changePage(1));
  $("refresh-history").addEventListener("click",refresh);
  $("record-filter").addEventListener("submit",e=>{e.preventDefault(); resetPage();});
  $("record-filter").addEventListener("reset",e=>{
    e.preventDefault();
    restoreParams();
    related = returnList = null;
    resetPage();
  });
  query.addEventListener("input",e=>{
    clearTimeout(searchTimer);
    if (!e.isComposing) searchTimer=setTimeout(resetPage,280);
  });
  for (const el of [market,state,day,currentOnly]) el.addEventListener("change",resetPage);
  window.addEventListener("workbench-online",refresh);
  window.taskRecords = {
    open,inspect,refresh,update,openAnswer,back,showRelated,changePage,
    current:showRunning, showingHistory:()=>root.open,
    locate:(id, requestId) => requestId && inspect(id,null,requestId)
  };
})();
