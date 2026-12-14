---
name: portfolio
title: Greeks 与模拟持仓分析
description: 分解标准合约的 Gamma 与 Vega 区域集中度，解释模拟组合的局部冲击、持仓贡献与教学预算。
scenarios: [敏感度集中, 组合风险, 模拟持仓情景]
inputs: [标准合约敏感度, 模拟张数, 有效合约乘数, Vega 单位及冲击幅度]
tools: [market__get_iv_surface, risk__assess_market]
keywords: [组合, 持仓, 敞口, 希腊, Greeks, Gamma, Vega, 集中, 情景, 损益, 头寸, 盈亏]
indicators: [concentration]
steps: [按期限和行权价划分九个区域, 分别定位 Gamma 和 Vega 峰值, 核实情景单位, 对照模拟合约常态与场景 IV, 解释逐腿损益和预算状态]
focus: [两类敏感度峰值, 模拟持仓贡献, 一阶情景损益及局限, 模拟测试的预算触发与降级原因]
outputs: [集中区域, 组合 Gamma 和 Vega, 情景影响或无法估算的原因]
examples: [当前组合的 Vega 敞口如何？, 哪个区域的合约敏感度最集中？]
reference: Greeks与持仓分析说明.md
---
# Greeks 与模拟持仓分析

独立分析使用 Market 的空参数计划步骤和 Risk 的 {"mode":"portfolio"}。综合任务复用本次计算。明确区分标准合约分布和模拟头寸的风险。按合约列示带符号贡献，汇总并说明方向。无法确认单位或乘数时不估算缺失值。市场实际持仓、成交或策略意图不可从该分布推出。模拟盈亏不参与正式等级。
