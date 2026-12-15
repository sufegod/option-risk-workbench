"""同一份技能文件供网页、规划与专业解读使用。网页只公开结构化字段。"""
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ROOT = Path(__file__).resolve().parents[1] / "skills"
NAMES = ("comprehensive", "surface", "greeks", "portfolio", "case_review", "report")
MARKET, RISK, CASE, REPORT = ("market__get_iv_surface", "risk__assess_market",
                              "case__search_cases", "report__save_report")
DEFAULT_GOAL = ("全面评估所选50ETF期权市场的五项风险指标，解释异常位置、形成过程及分级依据，"
                "分析已导入的模拟持仓，按市场来源和正式等级决定是否回溯案例，生成可追溯的中文风险报告。")


class Skill(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    name: str
    title: str
    description: str
    inputs: list[str]
    tools: list[str]
    scenarios: list[str]
    steps: list[str]
    outputs: list[str]
    focus: list[str] = Field(min_length=1)
    examples: list[str]
    conditions: dict[str, str] = {}
    keywords: list[str] = []
    indicators: list[str] = []
    includes: list[str] = []
    defaults: list[str] = []
    planning: str = Field(min_length=1)
    interpretation: str = Field(min_length=1)

    def public(self):
        fields = self.model_dump(include={"description", "inputs", "tools", "scenarios", "steps", "outputs",
                                          "focus", "examples", "includes", "conditions"})
        return dict(fields, id=self.name, name=self.title)

    def prompt(self, root: Path = ROOT) -> str:
        """保留原规划接口。读取后沿用同一版本，不再二次访问目录。"""
        return "\n".join([self.title, self.description, self.planning, "输出重点为" + "、".join(self.focus)])

    def explanation(self) -> str:
        """只将选中技能的专业解读区提交给报告模型。"""
        return self.title + "\n" + self.interpretation


def _parse_skill(text: str) -> Skill:
    header, raw, body = text.split("---", 2)
    metadata = yaml.safe_load(raw)
    if header.strip() or not isinstance(metadata, dict) or not metadata.keys().isdisjoint({"planning", "interpretation"}):
        raise ValueError("技能元数据无效")
    if body.splitlines().count("## 调用规划") != 1 or body.splitlines().count("## 专业解读") != 1:
        raise ValueError("须各有一个调用规划与专业解读区")
    title, rest = body.strip().split("\n## 调用规划\n")
    planning, interpretation = rest.split("\n## 专业解读\n")
    if title.strip() != "# " + metadata.get("title", ""):
        raise ValueError("技能标题不一致")
    for part in (planning, interpretation):
        if not any(line.strip() and not line.lstrip().startswith("#") for line in part.splitlines()):
            raise ValueError("技能正文缺少规划或解读内容")
    return Skill.model_validate({**metadata, "planning": planning, "interpretation": interpretation})


def load_catalog(root=None):
    root = root or ROOT
    result = {}
    for name in NAMES:
        try:
            text = (root / name / "SKILL.md").read_text(encoding="utf-8-sig")
            item = _parse_skill(text)
        except (OSError, TypeError, ValueError, yaml.YAMLError, ValidationError):
            raise ValueError(f"技能配置无法读取或格式错误（{name}）") from None
        required = (item.inputs, item.scenarios, item.steps, item.outputs, item.focus, item.examples)
        if (item.name != name or not item.title or not item.description or not all(required)
                or not all(all(values) for values in required)
                or not all(item.keywords + item.indicators + list(item.conditions.values()))):
            raise ValueError(f"技能内容不完整（{name}）")
        # 权限与顺序约束独立于技能文本，目录配置只能在获准范围内组合。
        if (item.tools[:2] != [MARKET, RISK] or len(set(item.tools)) != len(item.tools)
                or not set(item.tools) <= {MARKET, RISK, CASE, REPORT}
                or (CASE in item.tools) != (name in ("comprehensive", "case_review"))
                or (REPORT in item.tools) != (name in ("comprehensive", "report"))
                or (REPORT in item.tools and item.tools[-1] != REPORT)
                or set(item.conditions) != ({CASE} if CASE in item.tools else set())):
            raise ValueError(f"技能工具依赖或执行顺序无效（{name}）")
        if name == "comprehensive":
            if (set(item.includes) != set(NAMES[1:]) or len(item.includes) != len(NAMES)-1
                    or not set(item.defaults) <= set(item.includes) or "report" not in item.defaults):
                raise ValueError("综合技能必须保留报告并声明可组合的专业技能")
        elif item.includes or item.defaults:
            raise ValueError("独立技能不允许嵌套")
        result[name] = item
    return result


TOOL_DETAILS = {
    MARKET: ("获取波动率曲面", ["交易日、数据来源和快照编号"], ["行情引用、标的价格、合约数及质量摘要"],
             ["校验日期和数据来源", "固定本次任务的快照引用"]),
    RISK: ("执行市场风险评估", ["行情引用", "分析范围（mode）", "快照内的可选模拟持仓与情景参数"], ["五项指标及正式分级", "模拟持仓影响与情景对照", "计算证据引用"],
           ["IV 节点使用此前 60 日，至少 40 个有效观测", "完整 500 日分位，每个序列至少 250 个有效值",
            "五项均可评级才取最高等级并列出并列触发项", "标准合约敏感度与模拟敞口分开计算",
            "交易日与模拟市场独立选择，真实 Vega 单位未确认时不估算金额损益"]),
    CASE: ("检索历史风险案例", ["同一任务、同一快照的量化证据"], ["相似案例日期、方向和分位距离"],
           ["工作台仅在真实市场正式等级大于 0 时自动检索", "仅使用早于分析日的同源历史，模拟市场不自动检索", "按触发指标和方向匹配，合并连续异常并选取至多三个案例"]),
    REPORT: ("生成并归档风险报告", ["量化证据与案例状态", "解读及模型记录"], ["同源 JSON 和 Markdown", "归档引用"],
             ["核对快照和正式分级", "保留质量标记与追溯依据", "模拟和降级数据显式标注，临时试算排除在标准回归之外"])
}


def tool_directory(discovered):
    from riskapp.service_plugins import BUSINESS_TOOLS

    # 网关仅提供可用名称。说明从本地业务注册表取，不透传任意描述、原始 schema 或元数据。
    available = {item["name"] for item in discovered if isinstance(item.get("name"), str)}
    skills = load_catalog()
    rows = []
    for tool, (title, inputs, outputs, features) in TOOL_DETAILS.items():
        if tool not in available:
            continue
        service, name = tool.split("__")
        rows.append(dict(name=tool, title=title, service=service, description=BUSINESS_TOOLS[service][name][0],
                         inputs=["任务编号（trace_id）"] + inputs, outputs=outputs, features=features,
                         skills=[s.name for s in skills.values() if tool in s.tools]))
    return rows
