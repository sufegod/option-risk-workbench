"use strict";

(() => {
  const panel = $("qa-panel"), toggle = $("qa-toggle"), turns = $("qa-turns");
  const input = $("qa-input"), quoteButton = $("qa-quote-action");
  const narrow = matchMedia("(max-width: 1109px)");
  let pending = null, view = null, selection = null, edits = 0;

  async function request(ctx, action = "", body = {}) {
    const url = "/api/report-qa/" + encodeURIComponent(ctx.id) + (action ? "/" + action : "");
    const headers = {"X-Report-QA": "local"};
    if (ctx.token) headers["X-QA-Session"] = ctx.token;
    const options = {headers, cache: "no-store", keepalive: action === "end"};
    if (action) {
      headers["Content-Type"] = "application/json";
      options.method = "POST";
      options.body = JSON.stringify(body);
    }
    const response = await linkState.request(url, options);
    let data;
    try { data = await response.json(); } catch { throw linkState.transport(); }
    if (!response.ok)
      throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : "问答服务暂时不可用。"),
        {status: response.status});
    if (action !== "end" && (!Array.isArray(data.rows) || typeof data.active !== "boolean")) throw new Error();
    return data;
  }

  // 只有实际展示新报告才接收创建任务时颁发的会话，凭据不写入报告或浏览器存储。
  function end(ctx) {
    if (!ctx?.token) return;
    request(ctx, "end").catch(() => {});
    ctx.token = "";
  }
  function discard(id) {
    if (pending?.id !== id) return;
    end(pending);
    pending = null;
  }
  function reset() {
    edits++;
    clearTimeout(view?.timer);
    end(view);
    end(pending);
    view = pending = null;
    hideSelection();
    collapse();
    toggle.hidden = true;
    turns.replaceChildren();
    input.value = "";
    setQuote("");
    $("qa-composer").hidden = $("qa-notice").hidden = $("qa-stale").hidden = true;
  }
  function present(task, replay) {
    const token = !replay && task?.trace_id && pending?.id === task.trace_id ? pending.token : "";
    if (token) pending = null;
    reset();
    if (!task?.report_path || !task.trace_id) return;
    const info = taskInfo(task);
    view = {id: task.trace_id, token, rows: [], sequence: 0, loaded: false};
    $("qa-source").textContent = info.source;
    $("qa-model").textContent = "原模型 · " + info.model;
    toggle.disabled = false;
    toggle.hidden = false;
    controls();
  }

  function fit() {
    if (panel.hidden || narrow.matches) return;
    panel.style.setProperty("--qa-top", Math.max(12, $("qa-layout").getBoundingClientRect().top) + "px");
  }
  function layout() {
    const modal = !panel.hidden && narrow.matches;
    $("qa-shade").hidden = !modal;
    document.body.classList.toggle("qa-modal", modal);
    for (const el of document.querySelectorAll(".top, #task-form, #replay, #qa-main, .extras")) el.inert = modal;
    if (modal) {
      panel.setAttribute("role", "dialog");
      panel.setAttribute("aria-modal", "true");
    } else {
      panel.removeAttribute("role");
      panel.removeAttribute("aria-modal");
    }
    fit();
  }
  function expand() {
    if (!view) return;
    panel.hidden = false;
    toggle.setAttribute("aria-expanded", "true");
    $("workspace").classList.add("qa-open");
    layout();
    if (!narrow.matches && panel.getBoundingClientRect().bottom > innerHeight) {
      panel.scrollIntoView({block: "nearest", behavior: "instant"});
    }
    if (!view.action && (!view.loaded || !view.token || view.needsRead)) refresh(view);
    (view.token && !input.disabled ? input : $("qa-close")).focus({preventScroll: true});
  }
  function collapse() {
    if (panel.hidden) return;
    // 并排阅读时收起右栏会改变正文的行数，尽量让当前段落停留在同一处。
    const anchor = view && !narrow.matches && document.elementFromPoint?.(innerWidth / 3, 30)
      ?.closest("#narrative, #watch-reading, #highlights article, #report-limitations, #business-tabs, .business > div, tr");
    const before = anchor ? anchor.getBoundingClientRect().top : 0;
    panel.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
    $("workspace").classList.remove("qa-open");
    layout();
    if (anchor && $("qa-main").contains(anchor))
      window.scrollBy({top: anchor.getBoundingClientRect().top - before, behavior: "instant"});
    if (view) toggle.focus({preventScroll: true});
  }

  function hideSelection() {
    selection = null;
    quoteButton.hidden = true;
  }
  function findSelection() {
    hideSelection();
    const selected = getSelection();
    if (!view?.token || input.disabled || selected?.isCollapsed || !selected?.rangeCount || $("qa-main").inert) return;
    const range = selected.getRangeAt(0);
    const root = range.commonAncestorContainer;
    const area = (root.nodeType === Node.TEXT_NODE ? root.parentElement : root)?.closest?.(
      "#narrative, #watch-reading, #highlights article, #report-limitations");
    if (!area) return;
    const text = selected.toString().trim();
    const box = range.getBoundingClientRect();
    if (!text || box.bottom < 0 || box.top > innerHeight || (!box.width && !box.height)) return;
    selection = {view, text, area};
    quoteButton.hidden = false;
    const x = box.left + (box.width - quoteButton.offsetWidth) / 2;
    const y = box.top - quoteButton.offsetHeight - 6;
    quoteButton.style.left = Math.max(8, Math.min(x, innerWidth - quoteButton.offsetWidth - 8)) + "px";
    quoteButton.style.top = (y > 8 ? y : Math.min(box.bottom + 6, innerHeight - quoteButton.offsetHeight - 8)) + "px";
  }
  function setQuote(text) {
    edits++;
    $("qa-quote").textContent = text;
    $("qa-excerpt").hidden = !text;
  }
  quoteButton.addEventListener("mousedown", event => event.preventDefault());
  quoteButton.addEventListener("click", () => {
    if (!view?.token || selection?.view !== view || !selection.area.isConnected) return;
    setQuote(selection.text);
    getSelection().removeAllRanges();
    hideSelection();
    expand();
    controls();
  });
  document.addEventListener("selectionchange", findSelection);
  $("qa-unquote").addEventListener("click", () => { setQuote(""); controls(); input.focus(); });

  function locked() {
    return linkState.offline || !!(view.action || !view.loaded || view.busy || view.unsaved || view.needsRead);
  }
  function controls() {
    if (!view) return;
    const writable = !!view.token;
    $("qa-label").textContent = writable ? "报告问答" : "查看问答";
    $("qa-title").textContent = writable ? "报告问答" : "问答记录";
    const hasDraft = input.value || $("qa-quote").textContent;
    $("qa-composer").hidden = (!writable && !hasDraft) || (view.action === "ask" && !view.retry);
    const tooLong = [...input.value].length > 2000 || [...$("qa-quote").textContent].length > 2000;
    input.readOnly = !writable;
    input.disabled = view.action === "ask" || view.action === "clear";
    if (input.disabled) hideSelection();
    $("qa-send").disabled = !writable || locked() || !input.value.trim() || tooLong;
    $("qa-unquote").disabled = input.disabled;
    $("qa-clear").hidden = !view.rows.length && !view.attempt;
    $("qa-clear").disabled = linkState.offline || view.action === "clear";
    for (const btn of turns.querySelectorAll(".qa-retry")) btn.disabled = locked();
    const notice = (linkState.offline && "连接中断，已保留当前问答和草稿。重连后将核对记录。") ||
      view.error || view.expired || (view.unsaved && writable ? view.notice || "回答未保存，关闭页面后可能丢失。请先重试保存。" :
      tooLong ? "问题和引用各限 2000 字，请缩短后再发送。" : view.notice);
    $("qa-status").textContent = notice || "";
    $("qa-refresh").hidden = !view.needsRead;
    $("qa-refresh").disabled = !!view.action;
    $("qa-recover").hidden = !writable || !view.unsaved;
    $("qa-recover").disabled = linkState.offline || !!view.action;
    $("qa-notice").hidden = !notice && $("qa-recover").hidden && $("qa-refresh").hidden;
  }
  function answerText(text) {
    const answer = node("div", "", "qa-answer");
    // 换行原样保留在行内元素之间，复制和回看均得到记录中的纯文本。
    const formula = /^\s*\d+\s*[÷/]\s*\d+\s*[=≈]\s*\d+(?:\.\d+)?\s*[%％]。?\s*$/;
    const parts = text.split(/(\r?\n(?:[ \t]*\r?\n)*)/);
    let lead = true;
    for (const part of parts) {
      if (!part) continue;
      if (part.endsWith("\n")) {
        answer.append(part);
        if (/\n[ \t]*\r?\n/.test(part)) lead = false;
      } else {
        const style = formula.test(part) ? "qa-formula" : lead ? "qa-lead" : "";
        const span = node("span", "", style);
        qaDisplay.inline(span, part);
        answer.append(span);
      }
    }
    return answer;
  }
  function turn(row) {
    const item = node("article", "", "qa-turn");
    item.dataset.requestId = row.request_id;
    item.tabIndex = -1;
    const question = node("div", "", "qa-prompt");
    if (row.quote) question.append(node("blockquote", row.quote, "qa-citation"));
    question.append(node("div", row.question, "qa-question"));
    item.append(question);
    if (row.answer) item.append(answerText(row.answer));
    qaDisplay.append(item, row);
    if (row.status === "pending") item.append(node("p", "正在提交问题…", "qa-pending"));
    if (row.status === "unsaved") item.append(node("p", "未保存", "qa-warning"));
    if (row.detail) item.append(node("p", row.detail, "qa-warning"));
    if (row.status === "failed" && view.token) {
      const retry = node("button", "重试", "subtle qa-retry");
      retry.title = "重新请求原模型，可能产生新的调用费用";
      retry.addEventListener("click", () => submit(row.question, row.quote || "", true));
      item.append(retry);
    }
    if (row.request_id) {
      const e = row.execution;
      const summary = [Number.isFinite(e?.elapsed_ms) && fmt(e.elapsed_ms / 1000) + " 秒",
        Number.isFinite(e?.total_tokens) && fmt(e.total_tokens) + " tokens"].filter(Boolean);
      const button = node("button", "查看本轮调用", "subtle");
      button.type = "button";
      button.addEventListener("click", () => {
        collapse();
        window.taskRecords.locate(view.id, row.request_id);
      });
      const footer = node("div", summary.join(" · "), "qa-round-link");
      footer.append(button);
      item.append(footer);
    }
    return item;
  }

  function reveal() {
    const ctx = view;
    if (!ctx?.target || panel.hidden) return;
    const target = [...turns.children].find(el => el.dataset.requestId === ctx.target);
    if (!target) return;
    ctx.target = null;
    target.focus({preventScroll:true});
    target.scrollIntoView({block:"nearest"});
  }
  function render() {
    const rows = [...view.rows];
    if (view.action === "ask") rows.push({...view.attempt, steps:view.steps, timeline:view.timeline, status:"pending"});
    if (view.loaded && !view.needsRead && view.action !== "read") window.taskRecords?.update(view.id, rows);
    turns.replaceChildren(...rows.map(turn));
    if (!rows.length && !view.error) {
      const text = !view.loaded ? "正在读取问答记录…" : view.token ?
        "直接输入问题，或选中报告原文后点击「引用提问」。" : "暂无问答记录";
      turns.append(node("p", text, "qa-empty"));
    }
    controls();
  }

  async function showProgress(ctx, sequence, id) {
    const current = () => ctx === view && ctx.action === "ask" && sequence === ctx.sequence;
    if (!current() || linkState.offline) return;
    try {
      const path = "/api/report-qa/" + encodeURIComponent(ctx.id) + "/progress?request_id=" + encodeURIComponent(id);
      const res = await linkState.request(path, {headers: {"X-Report-QA": "local", "X-QA-Session":ctx.token}, cache:"no-store"});
      if (!res.ok) return;
      const {steps, timeline} = await res.json();
      const step = timeline?.at(-1) || steps?.at(-1);
      const label = turns.lastElementChild?.querySelector(".qa-pending");
      if (current() && step) {
        if (label) label.textContent = step.label + "…";
        ctx.steps = steps || [];
        ctx.timeline = timeline;
        window.taskRecords.update(ctx.id, [...ctx.rows, {...ctx.attempt, steps, timeline, status:"pending"}]);
      }
    } catch { /* 进度暂不可用时仍等待原来的答复。 */ }
    if (current() && !linkState.offline) ctx.timer = setTimeout(() => showProgress(ctx, sequence, id), 750);
  }

  // 每次操作只更新原任务。清理记录会使更早发出的读取和生成请求失去更新页面的资格。
  async function refresh(ctx, action = "", body) {
    clearTimeout(ctx.timer);
    const sequence = ++ctx.sequence;
    const oldTop = turns.scrollTop;
    if (action) edits++;
    ctx.action = action || "read";
    ctx.steps = [];
    ctx.timeline = null;
    ctx.error = "";
    render();
    if (action === "ask") {
      turns.scrollTop = turns.scrollHeight;
      ctx.timer = setTimeout(() => showProgress(ctx, sequence, body.request_id), 420);
    }
    try {
      const data = await request(ctx, action, body);
      if (ctx !== view || sequence !== ctx.sequence) return;
      const accepted = ctx.attempt && data.rows.some(row => row.request_id === ctx.attempt.request_id);
      if (action === "clear" || (accepted && !ctx.retry && !data.busy &&
          input.value.trim() === ctx.attempt.question && $("qa-quote").textContent === ctx.attempt.quote)) {
        input.value = "";
        setQuote("");
      }
      if (!data.active) {
        if (ctx.token) ctx.expired = "原问答会话已结束，已保存的记录仍可查看。" +
          (input.value ? "未发送的草稿可复制。" : "");
        ctx.token = "";
        hideSelection();
      }
      if ((accepted && !data.busy) || action === "clear" || !data.active) ctx.attempt = null;
      if (action === "clear" && ctx.expired) ctx.expired = "问答已清理，原会话已结束。";
      if (ctx.unsaved && !data.active && action !== "clear") {
        const lost = ctx.rows.find(row => row.status === "unsaved");
        if (lost) {
          data.rows = data.rows.filter(row => row.request_id !== lost.request_id);
          data.rows.push(lost);
          ctx.expired = "会话已结束，未保存的回答仅保留在本页，请及时复制。";
          data.unsaved = true;
        }
      }
      Object.assign(ctx, {rows: data.rows, busy: data.busy, unsaved: data.unsaved, notice: data.notice,
        loaded: true, action: "", needsRead: false});
      render();
      if (accepted || action === "recover") {
        const last = turns.lastElementChild;
        const reply = last?.querySelector(".qa-answer, .qa-warning, .qa-pending");
        // 长引用或长问题时至少露出回答开头，普通问题则保留整条提问。
        const reserve = Math.min(112, turns.clientHeight);
        turns.scrollTop = Math.max(0, (last?.offsetTop || 0) - 12,
          (reply?.offsetTop || 0) + reserve - turns.clientHeight);
      } else turns.scrollTop = oldTop;
      reveal();
      if (ctx.busy && ctx.token && !linkState.offline) ctx.timer = setTimeout(() => refresh(ctx), 1600);
    } catch (err) {
      if (ctx !== view || sequence !== ctx.sequence) return;
      ctx.action = "";
      ctx.needsRead = !err.status || !action || err.status >= 500 || [403, 409].includes(err.status);
      ctx.error = err.status ? err.message : action === "ask" ?
        "发送结果待核对，系统不会重复提问。" : action === "clear" ?
        "清理结果待核对，请重新读取记录。" : "暂未收到问答服务响应，请重新读取。";
      if (err.status && action === "ask" && err.status < 500) ctx.attempt = null;
      if (action === "ask" && !err.status && !linkState.offline)
        ctx.timer = setTimeout(() => { if (ctx === view && sequence === ctx.sequence && !linkState.offline) refresh(ctx); }, 1400);
      render();
      turns.scrollTop = oldTop;
    }
  }
  function submit(question, quote, retry = false) {
    if (!view?.token || locked() || !question) return;
    const previous = view.attempt;
    const request_id = previous && previous.question === question && previous.quote === quote ?
      previous.request_id : crypto.randomUUID();
    view.retry = retry;
    view.attempt = {request_id, question, quote};
    refresh(view, "ask", view.attempt);
  }
  $("qa-composer").addEventListener("submit", event => {
    event.preventDefault();
    if (!$("qa-send").disabled) submit(input.value.trim(), $("qa-quote").textContent);
  });
  input.addEventListener("input", () => { edits++; controls(); });
  input.addEventListener("keydown", event => {
    if (!event.isComposing && event.ctrlKey && event.key === "Enter") {
      event.preventDefault();
      $("qa-composer").requestSubmit();
    }
  });
  $("qa-refresh").addEventListener("click", () => refresh(view));
  $("qa-recover").addEventListener("click", () => refresh(view, "recover"));
  $("qa-clear").addEventListener("click", () => {
    if (confirm("确定清理这份报告的全部问答记录和当前草稿吗？清理后无法恢复，原报告和快照不受影响。"))
      refresh(view, "clear");
  });
  toggle.addEventListener("click", () => panel.hidden ? expand() : collapse());
  $("qa-close").addEventListener("click", collapse);
  $("qa-shade").addEventListener("click", collapse);
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.isComposing || document.querySelector("dialog[open]")) return;
    if (selection) hideSelection();
    else collapse();
  });
  narrow.addEventListener("change", layout);
  window.addEventListener("resize", fit);
  window.addEventListener("scroll", () => {
    fit();
    if (selection) findSelection();
  }, {passive: true});
  window.addEventListener("pagehide", event => {
    const id = view?.id;
    reset();
    if (event.persisted && id) {
      view = {id, token: "", rows: [], sequence: 0, loaded: false};
      toggle.hidden = false;
      controls();
    }
  });
  window.addEventListener("workbench-online", event => {
    if (event.detail.restarted) pending = null;
    if (!view) return;
    if (event.detail.restarted) {
      if (view.token) {
        view.token = "";
        view.expired = "网页服务已重启，原会话已结束，已保存的问答可查看。" +
          (input.value ? "草稿仍可复制。" : "");
      }
    }
    if (view.action && !event.detail.restarted) {
      if (view.action === "ask" && view.attempt) {
        clearTimeout(view.timer);
        showProgress(view, view.sequence, view.attempt.request_id);
      }
      return;
    }
    if (view.token || view.expired || view.loaded || !panel.hidden) refresh(view);
  });
  window.reportQA = {
    currentId:() => view?.id,
    searchRecords(params) {
      const headers = {"X-Report-QA":"local", "Content-Type":"application/json"};
      // 仅在本页有待恢复的答复时需要区别原会话与只读回看。
      if (view?.unsaved && view.token) headers["X-QA-Session"] = view.token;
      return api("/api/records/search", {method:"POST", cache:"no-store", signal:AbortSignal.timeout(30000),
        headers, body:JSON.stringify(params)});
    },
    hasSession:id => view?.id === id && Boolean(view?.token),
    read:id => request(view?.id === id ? view : {id}),
    refresh:() => view && !view.action && refresh(view),
    connection:controls,
    locate(id, requestId) {
      if (id !== view?.id) return false;
      view.target = requestId;
      expand();
      if (!view.action) reveal();
      return true;
    },
    replacementGuard() {
      // 新分析等待结果期间，用户仍可在原报告上提问或继续编辑草稿。
      const before = edits;
      return () => before === edits && (!view || (!view.busy && (!view.action || view.action === "read")));
    },
    canSwitch() {
      if (!view) return true;
      if (view.busy || view.action === "ask" || view.action === "clear" || view.action === "recover") {
        message("form-message", "请等当前问答操作完成后再切换报告。");
        return false;
      }
      if (view.unsaved || view.attempt || input.value || $("qa-quote").textContent)
        return confirm("切换报告会关闭当前问答，未保存内容和草稿将丢失。确定继续吗？");
      return true;
    },
    issued(id, token) { end(pending); pending = token ? {id, token} : null; },
    stale(changed) { $("qa-stale").hidden = !changed; },
    discard, present, reset
  };
})();
