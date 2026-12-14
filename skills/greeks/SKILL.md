---
name: greeks
title: Greeks 截面集中度分析
description: 识别标准合约的 Gamma、Vega 峰值区域和截面集中程度，解释市场敏感度分布。
scenarios: [市场风险集中, 敏感度分布, Greeks 分布假设对照]
inputs: [标准合约行情与有效性, 剩余期限及标的现价, Gamma 与 Vega, 同源历史]
tools: [market__get_iv_surface, risk__assess_market]
keywords: [Greeks, 希腊, Gamma, Vega, 集中, 截面, 敏感度分布]
indicators: [concentration]
steps: [核对标准合约及覆盖情况, 拆分期限与虚实区域, 定位两类绝对敏感度峰值, 对照历史分位与模拟假设]
focus: [标准合约有效性, Gamma 与 Vega 峰值区域及占比, 集中度分级]
outputs: [峰值指标及区域, 样本覆盖与排除情况, 集中度分位及等级或缺失原因]
examples: [哪个区域的合约敏感度最集中？, Gamma 和 Vega 的峰值是否在同一区域？]
reference: 截面集中度说明.md
---
# Greeks 截面集中度分析

独立任务先由 Market 读取锁定行情，再以 comprehensive 模式调用 Risk，提取 concentration。综合任务直接复用该结果，避免再次调用。分开陈述标准合约分布及组合持仓。只对有效指标给出分级结论，标明排除和缺失情况。
