# Agent 与工具调用流程

**Skill 写明业务方法与可用能力，模型根据问题提出计划，程序检查并执行。** 一次模型请求可能提出多个动作。读取本地明细、调用远端模型和经 MCP 访问业务工具分开统计。

## 正式分析怎样形成计划

1. [技能加载器](../../riskapp/agent/skill_loader.py) 的 `load_catalog` 读取并校验技能元数据、正文、组合与依赖。[目标识别](../../riskapp/agent/intent.py) 提供与问题相关的专业方向。常规综合任务始终评估五项市场指标。
2. [模型适配器](../../riskapp/integrations/models/client.py) 的 `generate_task_plan` 组织前置规划，`validate_plan` 校验计划。由 [execute_task](../../riskapp/agent/executor.py) 进一步核对工具和任务的依赖条件。
3. [GatewayClient](../../riskapp/integrations/mcp/client.py) 请求[网关](../../riskapp/integrations/mcp/gateway.py)。网关按已接入服务、授权和工具名称路由到[业务实现](../../riskapp/integrations/mcp/business_tools.py)。执行器检查返回内容是否属于同一任务与快照。
4. 量化后，[supplement](../../riskapp/agent/planning.py) 结合用户目标与可用证据选择补充核查，必要时允许模型再选择一次。每个正式任务最多两项补充分析，其中模型主动增加最多一项。用户点名优先，相同任务中参数相同的同项计算复用结果。
5. [prepare_reading](../../riskapp/reports/interpretation.py) 准备可引用证据，模型组织自然语言。[assemble](../../riskapp/reports/generation.py) 校验并拼装报告，再由归档工具保存。常规路径通常有规划和解读两次模型调用，复杂路径可增加一次选择。

## 哪些步骤经过 MCP

| 业务路径 | 工具 | 何时调用 | 结果与限制 |
| --- | --- | --- | --- |
| 正式分析 | `market__get_iv_surface` | 输入已经锁定 | 读取快照与质量摘要 |
| 正式分析 | `risk__assess_market` | 取得市场输入后 | 计算市场指标与等级，有组合时附持仓评估 |
| 正式分析 | `case__search_cases` | 真实市场正式预警大于 0 且服务可用 | 检索更早的同类事件。未检索与已检索无匹配分开记录。 |
| 正式分析 | `report__save_report` | 量化结果及解释通过必要校验 | 一次归档，提供两种下载格式 |
| 报告问答 | `case__history_stats` | 用户目标需要区间核查 | 按原报告与指定条件核算历史数据 |
| 报告问答 | `risk__scenario_compare` | 明确要求对模拟副本试算 | 返回调整前后对比，保留原持仓和原评级 |

问答工具由[专用请求契约和审计逻辑](../../riskapp/integrations/mcp/qa_tools.py)约束。两项正式补充分析“同组曲率跨日拆解”和“预警区域 Gamma 贡献排序”使用[本地诊断计算](../../riskapp/analysis/market_risk/diagnostics.py)。因此，一项补充分析可以出现在时间线中而不增加 MCP 次数。

## 问答如何决定继续还是停止

问答单题最多调用模型 **3 次**，包含最终回答。最多执行 **3 个有效动作**，其中历史核查最多 1 次，获得证据后最多调整一次计划。程序按用户明确的范围、时间、排除项和原模型约束检查每个动作。

| 问题类型 | 动作和依赖 | 通常的模型调用 |
| --- | --- | --- |
| “这份报告的综合预警是几级？” | 原报告证据充分，直接回答 | 1 次 |
| “全仓绝对 Gamma 贡献前两笔减半后，净 Gamma 怎样变化？” | 先在本地排序，再把选中的两笔及明确比例交给试算工具。两步依赖在规划时已确定。 | 规划、回答，共 2 次 |
| “与持仓关联最明显的预警，此前 20 个交易日出现过几天？” | 先读持仓关联，再依据关联证据确定历史统计对象。原问题限定的窗口保持不变。 | 规划、调整、回答，最多 3 次 |

批量读明细、本地筛选排序、历史核查、情景试算按实际执行分别计数。传递前一步的结果和按已确认比例换算张数不另计。无匹配、并列影响选择、非整数张、重复请求或额度已用完时，当前动作可能提前结束。工具调用失败时，只保留可独立核实的部分。

### 读代码时关注四个判断

| 问题 | 入口 |
| --- | --- |
| 原任务和问题范围是否有效？ | [answer](../../riskapp/qa/orchestrator.py) 与 [exclusions、dependent_history](../../riskapp/qa/planning/agent_loop.py) |
| 是否允许这个计划？ | [proposal、history_issue、scenario_issue](../../riskapp/qa/planning/scope.py) 与 [selection](../../riskapp/qa/evidence/retrieval.py) |
| 下一步使用了哪条证据？ | [resolve_subject、analyze](../../riskapp/qa/analysis.py) 与 [association_evidence、rank_positions](../../riskapp/qa/planning/dependencies.py) |
| 回放能看到什么？ | [public_timeline](../../riskapp/qa/records/timeline.py) 和 [public_row](../../riskapp/qa/records/execution.py) 只公开允许的步骤、计数和原因。[任务详情页](../../riskapp/static/records/records.js) 区分计划、实际执行、状态与耗时。 |

问答可复用原报告实际加载、版本一致的专业规则。专业规则的引用不会授予正式工具的调用权。查看[技能分工](../05_Agent与Skill/技能分工.md)及[报告问答示例](../07_报告问答/报告问答示例.md)可对照所加载的 Skill。

[继续查目录与文件功能索引](项目目录与文件功能索引.md) · [返回项目首页](../../README.md)
