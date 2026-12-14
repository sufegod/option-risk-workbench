---
name: comprehensive
title: 综合期权风险分析
description: 对单个交易日完成五项风险评估，保留全部并列触发项，并归档中文研判。
scenarios: [综合风险判断, 未填写目标, 跨专业问题]
inputs: [交易日与数据来源, 行情快照引用, 可选的自然语言目标]
tools: [market__get_iv_surface, risk__assess_market, case__search_cases, report__save_report]
conditions:
  case__search_cases: 仅当正式等级大于 0 时检索。服务离线时保留原等级并说明原因。
includes: [surface, portfolio, report]
defaults: [report]
steps: [读取并锁定行情快照, 全量评估五项指标和模拟持仓, 结合问题及异常补充专业解读, 有预警时检索历史案例, 生成并归档报告]
focus: [正式预警等级与并列触发项, 重点问题, 证据局限]
outputs: [综合研判, 五项指标, 模拟组合影响, 案例状态和可追溯报告]
examples: [今天的主要风险来自哪里？, 偏斜变化和模拟组合分别有什么异常？]
---
# 综合期权风险分析

用户可以指定解读重点，不能更改快照、跳过全量计算或决定正式等级。综合任务使用 Market 读取当日行情，Risk 的参数为 {"mode":"comprehensive"}。其余工具的计划参数为空对象，快照、任务号与上一步证据由执行器注入。
按需组合曲面与持仓技能，共用本次 Risk 输出。仅在目录有 Case 时列入计划并设 run_if=on_alert。Case 只查同来源、分析日之前可追溯的事件。无匹配与服务不可用分别报告。最后由 Report 一次性归档。
必须有完整的此前 500 个交易日，每个参与评级的序列至少有 250 个有效观测。缺失不补零，不从窗外递补。分位按严格小于统计，90%、95%、99% 为分级下限。五项都有等级才取最高值，并保留并列最高的非零触发项。证据不足时保留单项并解释缺口。99% 不能推出综合三级预警的频率。
