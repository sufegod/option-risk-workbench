---
name: report
title: 风险报告生成
description: 汇总当日证据、专业解读、案例检索状态及质量标记，归档同源 JSON 和 Markdown。
scenarios: [风险复核, 中文报告归档]
inputs: [本次分析证据引用, 案例状态, 专业解读与模型调用记录]
tools: [market__get_iv_surface, risk__assess_market, report__save_report]
steps: [核对快照与证据引用, 整理中文研判及局限, 校验正式等级与触发项, 归档并返回报告引用]
focus: [量化事实, 定性研判, 案例状态, 审计追溯]
outputs: [中文研判, JSON 结构化结果, Markdown 报告]
examples: [生成当日风险报告并列明证据来源。]
reference: 风险报告模板.md
---
# 风险报告生成

作为独立入口时通过 Market、Risk（{"mode":"comprehensive"}）获取当前任务证据，单独的报告任务不做案例检索。随综合任务加载时使用上游结论和实际案例状态，不重复取数。Report 在最后调用一次，计划参数为空对象。定性解读只使用本次已核验的方向摘要，不能修改数值。归档失败时明确失败状态，严禁展示无效下载。
