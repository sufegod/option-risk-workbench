# 50ETF 期权风险预警

**当前应用为 0.5.0。** 在[统一工作台](http://127.0.0.1:8765/)选择真实交易日或独立模拟场景，按需导入模拟持仓。报告先给出核心研判，再解释市场、持仓和历史案例。参见[启动与演示指南](README_v4.md)和[M12 至 M14 执行报告](../../../验收/02_功能调整与优化/M12-M14/M12_M13_M14_执行报告_v1.md)。

上一版的真实日叠加异常场景仅供历史回放。参见 [0.4.0 工作台说明](README_v3.md)和[M09 至 M11 执行报告](../../../验收/02_功能调整与优化/M09-M11/M09_M10_M11_执行报告_v1.md)。

早期记录见 [M08 模拟预警执行报告](../../../验收/02_功能调整与优化/M08/M08_执行报告_v1.md)和 [M01 至 M07 调整报告](../../../验收/02_功能调整与优化/M01-M07/项目调整执行报告_v1.md)。

以下为 0.1.0 版的历史说明。旧版演示日期、20 日窗口与分析模式选择仅用于核对早期归档。

这是一个本地 Python／FastAPI 应用。项目使用 Python 3.11 和 uv，依赖版本保存在 `uv.lock`。以下命令在项目根目录执行。

## 启动

```powershell
uv sync --locked --python 3.11
uv run --frozen python run_stack.py
```

统一启动器拉起网页、网关和四个独立业务服务。默认网页在 <http://127.0.0.1:8765/>，接口说明在 <http://127.0.0.1:8765/docs>，Ctrl+C 退出。只检查 Web 骨架时可运行 `uv run --frozen python run.py`。若使用本地配置文件，可运行 `uv run --env-file .env --frozen python run_stack.py`。启动器为本次运行生成网关凭证，网页无需登录。

## 在网页上演示

1. 打开工作台，选择 **2022-06-06 → 真实市场 → 综合预警**，或选择 **2026-11-13 → 模拟样本 · 左翼抬升**。两个日期分别用于查看真实期限结构变化和可重复的模拟曲面异常。
2. 选择已配置的 DeepSeek 或 Kimi，点击“运行分析”。执行记录显示所选 Skill、模型计划和实际工具调用；市场等级由本地五项量化指标共同确定。
3. 在“风险评估结果”查看达到最高等级的指标、历史案例及模拟组合影响。JSON 和 Markdown 来自同一归档。打开“历史任务”可再次查看结果，并用“查看任务快照”核对当时使用的行情。

真实样本的市场持仓量不可得。报告中的组合张数为模拟输入；真实 Vega 的冲击单位未核实时，模拟情景损益留空。[两个真实案例及其基线](../../../var/study/真实事件复盘_v1.md)

已归档的两份报告可离线打开。5 月 6 日由 Kimi 完成规划和解读，6 月 6 日由 DeepSeek 完成规划；数值事实均从 Risk 工具输出生成。[2022-05-06 偏斜与 Vega 集中度报告](../../../var/reports/62a0d9a86133cfb666ed5bde5f20c35ebceeab4da7897ab26a39fddd53c104c8/report.md) · [2022-06-06 期限结构报告](../../../var/reports/c083f50e7ae3066df79023dda3be406e6a59dd3f2b24031b58278158ed997ae0/report.md)

## 数据和模型接入

从 AKShare 采集未复权标的收盘价、三个期权真实截面和单列的模拟样例。首次运行需要联网，已有快照可按引用离线读回。真实期权风险接口未返回的逐合约持仓量会保留为空。

```powershell
uv run --frozen python -m riskapp.underlying
uv run --frozen python tools/check_t02.py --refresh
uv run --frozen python tools/check_t02.py
```

模型凭证可通过系统环境变量或项目根目录的 `.env` 设置，字段见 `.env.example`。指定一个或多个已配置的厂商可真实运行规划检查，例如以下命令会对两家官方 API 各发起一次规划请求。正式比较使用固定的任务和快照。

```powershell
uv run --frozen python tools/check_t04.py deepseek kimi
```

## T01 骨架检查

- `GET /api/health` 返回服务状态。
- `GET /api/contract-example` 返回经 Pydantic 校验的模拟工具请求及结果，与 `examples/contract.json` 对照。数据服务、网关和模型执行器使用 `riskapp/contracts.py` 中的同一组类型。

```powershell
uv run --frozen python -m unittest discover -s tests
uv run --frozen python tools/check_t01.py
```

## 复跑市场分析和智能体

综合分析依次读取快照、计算五项风险指标，在正式预警大于 0 时检索历史案例，最后生成中文报告。网关以 `market__`、`risk__`、`case__`、`report__` 区分四个服务。模型负责根据 Skill 规划任务和解释量化摘要。规则、完整曲面、模拟持仓和报告均保存在本机。

```powershell
uv run --frozen python -m riskapp.scenarios
uv run --frozen python -m tools.check_t05
uv run --frozen python -m tools.check_t06
```

第一条命令生成七个固定模拟场景和配套历史。第二条逐个核对五项指标、历史基线、案例及 JSON／Markdown 报告，摘要写入 `var/T05_实测摘要.json`。第三条用固定工具响应复查执行器分支。想检验 Kimi 实际规划与解释时，运行 `uv run --frozen python -m tools.check_t06_live`。

分级使用此前最多 20 个观测，至少需要 10 个有效值。有效观测恰为 20 个时，历史分位每档相差 5 个百分点，超过全部 20 个历史值就能触及 0.99 阈值。因此报告里的 3 级表示该窗口内的异常强度，不能直接解释成“发生概率为 1%”。

## 真实研究样本

研究期为 2022 年 1 月至 2026 年 11 月，覆盖表以交易日历为分母，分别统计标的收盘价、期权合约截面及有效字段。已有采集结果可直接离线复查。

```powershell
uv run --frozen python tools/check_t08.py
uv run --frozen python tools/check_t08.py --verify-cases
```

如需续取缺少的合约截面，运行 `uv run --frozen python tools/check_t08.py --collect`。研究期已保存 1,188 个交易日的 154,334 条合约日记录。第五项衡量标准 M 合约的敏感度在不同期限、行权价区域的分布。每个合约计一次，对 Gamma、Vega 分别计算桶内绝对值之和占全截面总和的比例。报告列出样本范围与两个峰值，用较大的峰值参与分级。该方法不需要市场持仓量；模拟持仓敞口另按带符号张数及有效乘数计算。历次分项裁决见[实施进度](../../../验收/01_初始课题实施/实施进度.md)。
