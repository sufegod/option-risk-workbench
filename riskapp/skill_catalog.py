"""网页目录与执行器共享经校验的技能配置。只公开结构化字段，正文和附件按需读取。"""
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ROOT = Path(__file__).resolve().parents[1] / "skills"
NAMES = ("comprehensive", "surface", "greeks", "portfolio", "case_review", "report")
MARKET, RISK, CASE, REPORT = ("market__get_iv_surface", "risk__assess_market",
                              "case__search_cases", "report__save_report")
DEFAULT_GOAL = ("全面评估指定交易日的50ETF期权市场风险，计算各项风险指标，识别主要异常及其触发依据，"
                "按已选输入分析模拟持仓及叠加场景，仅按正式预警检索历史案例，并生成可追溯的中文风险报告。")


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
    reference: str | None = None
    body: str

    def public(self):
        fields = self.model_dump(include={"description", "inputs", "tools", "scenarios", "steps", "outputs",
                                          "focus", "examples", "includes", "conditions"})
        return dict(fields, id=self.name, name=self.title)

    def prompt(self, root: Path):
        appendix = ""
        if self.reference:
            base = (root / self.name / "references").resolve()
            source = (base / self.reference).resolve()
            if source.parent != base or source.suffix != ".md" or not source.is_relative_to(root.resolve()):
                raise ValueError("技能参考资料路径无效")
            try:
                appendix = source.read_text(encoding="utf-8").strip()
            except OSError:
                raise ValueError(f"{self.title}缺少参考资料") from None
            if not appendix:
                raise ValueError(f"{self.title}参考资料为空")
        return "\n".join([self.title, self.description, self.body, "输出重点为" + "、".join(self.focus), appendix])


def load_catalog(root=None):
    root = root or ROOT
    result = {}
    for name in NAMES:
        try:
            text = (root / name / "SKILL.md").read_text(encoding="utf-8-sig")
            _, raw, body = text.split("---", 2)
            item = Skill.model_validate({**yaml.safe_load(raw), "body": body.strip()})
        except (OSError, TypeError, ValueError, yaml.YAMLError, ValidationError):
            raise ValueError(f"技能配置无法读取或格式错误（{name}）") from None
        if (item.name != name or not item.body or not item.title or not item.description
                or any(not value for value in item.keywords + item.indicators + item.focus)):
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
        elif item.includes or item.defaults or not item.reference:
            raise ValueError("独立技能不允许嵌套且必须引用专业资料")
        result[name] = item
    return result


TOOL_DETAILS = {
    MARKET: ("获取波动率曲面", ["交易日、数据来源和快照编号"], ["行情引用、标的价格、合约数及质量摘要"],
             ["校验日期和数据来源", "固定本次任务的快照引用"]),
    RISK: ("执行市场风险评估", ["行情引用", "分析范围（mode）", "快照内的可选模拟持仓与情景参数"], ["五项指标及正式分级", "模拟持仓影响与情景对照", "计算证据引用"],
           ["IV 节点使用此前 60 日，至少 40 个有效观测", "完整 500 日分位，每个序列至少 250 个有效值",
            "五项均可评级才取最高等级并列出并列触发项", "标准合约敏感度与模拟敞口分开计算",
            "情景与真实基准分列，真实 Vega 单位未确认时不估算损益"]),
    CASE: ("检索历史风险案例", ["同一任务、同一快照的量化证据"], ["相似案例日期、方向和分位距离"],
           ["只在正式等级大于 0 时检索", "仅使用早于分析日的同源历史，叠加场景不触发检索", "按触发指标和方向匹配，合并连续异常并选取至多三个案例"]),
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
