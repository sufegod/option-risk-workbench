---
name: surface
title: 波动率曲面分析
description: 识别 IV 偏离、RR25 变化、期限结构与局部曲率，定位异常期限及行权价。
scenarios: [曲面形态变化, 两翼偏斜, 期限结构倒挂]
inputs: [当日行情快照, 历史基线或本次任务的 Risk 结果]
tools: [market__get_iv_surface, risk__assess_market]
keywords: [波动率, 曲面, 偏斜, 期限, 倒挂, 利差, 曲率, IV, RR25, 行权价, 认购翼, 认沽翼, 波动率微笑]
indicators: [iv_deviation, rr25_change, term_spread, curvature]
steps: [核对标准化节点及有效样本, 分解四项观测与方向, 标明期限和局部位置]
focus: [IV 稳健偏离, 30 天 RR25 变化, 期限利差水平和日变化, 局部曲率]
outputs: [四项定级依据, 风险位置与方向, 缺失说明]
examples: [今天的偏斜主要来自哪一翼？, 期限结构是倒挂还是利差发生了突变？]
reference: 曲面风险指标说明.md
---
# 波动率曲面分析

面向波动率结构和定价异常问题。独立分析只读 Market，参数为空对象，再由 Risk 使用 {"mode":"surface"}。随综合分析加载时使用已有结果和同一快照，不重复调用。先核对分析日期、真实或模拟标识和节点有效性，再定位变化方向、期限、行权价。严格区分利差水平与变化的分位。只报告可核实的定价现象，不推断交易者意图。输入不足要说明原因，保留其他可评项。
