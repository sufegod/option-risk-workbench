"use strict";

// 网页是否存活只由轻量健康检查判断。网关、模型和单个接口分别提示故障。
window.linkState = (() => {
  let misses = 0, timer, probing, instance, offline = false, suspect = false;
  let lastRecovery = -Infinity;
  const writes = "#sync-retry,#refresh-tools,#save-gateway,#check-gateway,#external-save,#sync-models,#test-models,#discover-models,#save-preference,#action-confirm";
  function paint(state, hint = "") {
    const status = $("connection-state");
    status.dataset.state = state;
    status.textContent = {ok:"服务正常", connecting:"正在复查连接", degraded:"部分服务异常", offline:"连接中断"}[state];
    status.title = hint;
    $("connection-warning").hidden = !hint;
    $("connection-reason").textContent = hint;
    $("reconnect").textContent = state === "degraded" ? "重新检查" : "重新连接";
    const paused = state === "offline";
    if (paused === offline) return;
    offline = paused;
    for (const button of document.querySelectorAll(writes)) button.inert = paused;
    setSubmitState();
    window.reportQA?.connection();
    if (paused) active?.stream?.close();
  }

  function schedule(delay) {
    clearTimeout(timer);
    if (!document.hidden) timer = setTimeout(check, delay);
  }
  async function read(url) {
    const response = await fetch(url, {cache:"no-store", signal:AbortSignal.timeout(3000)});
    if (!response.ok) throw new Error();
    return response.json();
  }
  async function probe() {
    let web;
    try {
      web = await read("/api/health");
      if (web?.service !== "option-risk-web" || web.status !== "ok") throw new Error();
    } catch {
      misses++;
      if (misses < 2) paint("connecting");
      else paint("offline", "工作台连接中断，已保留当前结果和输入。请确认一键启动器中的服务正在运行，网页会自动重连。");
      schedule([0, 1500, 5000, 10000, 20000][misses] || 30000);
      return;
    }
    const restarted = Boolean(instance && web.instance_id && instance !== web.instance_id);
    // 单个接口持续异常时，限制关联读取频率。网页中断恢复或实例变化仍立即核对。
    const resumed = misses || restarted || (suspect && performance.now() - lastRecovery > 15000);
    if (resumed) lastRecovery = performance.now();
    instance = web.instance_id || instance;
    misses = 0;
    suspect = false;
    paint("ok");
    if (resumed) window.dispatchEvent(new CustomEvent("workbench-online", {detail:{restarted}}));
    try {
      const status = await read("/api/gateway/status?builtin=1");
      const available = new Set(status.services.flatMap(s => s.tools.filter(t => t.available).map(t => t.name)));
      const missing = ["market__get_iv_surface","risk__assess_market","report__save_report"].filter(t => !available.has(t));
      if (missing.length) paint("degraded", "分析所需工具暂不可用（" + missing.map(t => tools[t]).join("、") + "），可在 MCP 网关管理中检查。");
      else if (!available.has("case__search_cases")) paint("degraded", "自动案例检索不可用，仍可分析并生成报告。");
    } catch {
      paint("degraded", "网页已连接，暂时无法核实网关状态。可在 MCP 网关管理中检查。");
    }
    schedule(suspect ? 1000 : 20000);
  }
  function check() {
    if (probing) return probing;
    clearTimeout(timer);
    probing = probe().finally(() => { probing = null; });
    return probing;
  }
  function transport() {
    suspect = true;
    if (!offline && !probing && !misses) schedule(500);
    return Object.assign(new Error(offline ? "工作台连接中断，请在重连后重试。" : "未收到服务响应，正在检查连接。"), {transport:true});
  }
  async function request(url, options = {}) {
    if (offline && !["GET", "HEAD"].includes((options.method || "GET").toUpperCase()))
      throw new Error("工作台连接中断，操作未提交。请在重连后重试。");
    const bounded = !options.method || options.method === "GET" || url === "/api/tasks";
    if (bounded && !options.signal) options = {...options, signal:AbortSignal.timeout(30000)};
    try { return await fetch(url, options); }
    catch (err) {
      if (err.name === "AbortError") throw err;
      throw transport();
    }
  }
  document.addEventListener("DOMContentLoaded", () => {
    $("reconnect").addEventListener("click", check);
    document.addEventListener("visibilitychange", () => document.hidden ? clearTimeout(timer) : check());
    window.addEventListener("online", check);
    window.addEventListener("pageshow", e => { if (e.persisted) check(); });
    if (!document.hidden) check();
  });
  return {get offline(){return offline;}, request, transport, check};
})();
