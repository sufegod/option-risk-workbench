---
name: case_review
title: 历史风险案例回溯
description: 对正式预警回溯同指标、同方向的较早事件，说明异同、检索状态和证据局限。
scenarios: [出现正式预警, 解释相似事件, 核对案例检索状态]
inputs: [正式等级与并列触发项, 触发方向和历史分位, 同源历史事件]
tools: [market__get_iv_surface, risk__assess_market, case__search_cases]
conditions:
  case__search_cases: 仅原始行情正式等级大于 0 时执行。无评级、无预警、无匹配和服务不可用分别记录。
keywords: [回溯, 历史事件, 历史案例, 历史上, 相似案例, 类似情况, 类似风险, 复盘]
steps: [核对本次正式等级, 过滤此前同源事件, 匹配指标及方向并合并连续日, 比较分位与异常位置, 说明检索结果或缺口]
focus: [触发依据, 历史代表日, 当前与历史事件的异同, 匹配状态]
outputs: [相似事件及时间段, 分位差异与位置对照, 未检索或无匹配的原因]
examples: [历史上有没有相似的左翼异常？, 本次期限结构与匹配案例差异多大？]
reference: 事件匹配说明.md
---
# 历史风险案例回溯

独立任务先通过 Market、Risk（comprehensive）取得同一任务的证据，综合任务复用前两步。Case 可用时计划参数为空对象，run_if 为 on_alert。执行器注入 Risk 证据。正式等级大于 0 才执行，此条件不受持仓、用户要求或假设叠加影响。缺少服务时保留市场结论。
