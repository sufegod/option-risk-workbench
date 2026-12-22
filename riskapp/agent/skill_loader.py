"""一份 SKILL.md 服务目录、规划和解读。参考附录仅供人阅读。"""
from riskapp import paths
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ROOT = paths.SKILLS
NAMES = ("comprehensive", "surface", "greeks", "portfolio", "case_review", "report")
SKILL_VERSION_PATTERN = r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$"
MODULES = (
    "01 角色定位与业务目标", "02 适用场景与职责边界", "03 输入要求与工具协作", "04 标准执行流程",
    "05 专业知识与分析方法", "06 风险判断与归因规则", "07 异常处理与分析限制", "08 输出规范与质量检查",
)
APPENDICES = ("A 计算公式与参数说明", "B 完整业务分析示例", "C 常见错误与纠正示例")
MARKET, RISK, CASE, REPORT = ("market__get_iv_surface", "risk__assess_market",
                              "case__search_cases", "report__save_report")
DEFAULT_GOAL = ("全面评估所选50ETF期权市场的五项风险指标，解释异常位置、形成过程及分级依据，"
                "分析已导入的模拟持仓，按市场来源和正式等级决定是否回溯案例，生成可追溯的中文风险报告。")

# 文档只可启用程序已实现的能力。每项有唯一主责，引用规则不会获得其工具权限。
_ANALYSIS_CONTRACTS = {
    "regional_gamma_top2": ("portfolio", {"gamma_peak_region", "position_gamma", "region_membership"}, {"greeks"}),
    "curvature_daily_split": ("surface", {"curvature_contracts", "same_contract_history"}, set()),
}
_INDICATORS = {"iv_deviation", "rr25_change", "term_spread", "curvature", "concentration"}


class AnalysisSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    id: str
    goal: str = Field(min_length=1, max_length=160, pattern=r"^[^\r\n]+$")
    requires: list[str] = Field(min_length=1)
    rules_refs: list[str] = []


class Skill(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    name: str
    title: str
    version: str = Field(pattern=SKILL_VERSION_PATTERN)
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
    analyses: list[AnalysisSpec] = []
    includes: list[str] = []
    defaults: list[str] = []
    planning: str = Field(min_length=1)
    interpretation: str = Field(min_length=1)

    def public(self):
        fields = self.model_dump(include={"version", "description", "inputs", "tools", "scenarios", "steps", "outputs",
                                          "focus", "examples", "includes", "conditions", "analyses"})
        return dict(fields, id=self.name, name=self.title)

    def prompt(self, root: Path = ROOT) -> str:
        """保留原规划接口。读取后沿用同一版本，不再二次访问目录。"""
        return "\n".join([self.title, self.description, self.planning, "输出重点为" + "、".join(self.focus)])

    def explanation(self) -> str:
        """只将选中技能的专业解读区提交给报告模型。"""
        return self.title + "\n" + self.interpretation


class _MetadataLoader(yaml.SafeLoader):
    """拒绝同名字段相互覆盖，尤其是版本、工具和条件。"""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError("技能元数据存在重名字段")
        return mapping


def _check_sections(part: str, expected: tuple[str, ...], *, appendix=False):
    sections = re.split(r"^### (.+)$", part, flags=re.MULTILINE)
    headings = tuple(sections[1::2])
    if appendix:
        # A、C 按职责选用。B 必须包含完整示例，并始终留在模型上下文以外。
        if APPENDICES[1] not in headings:
            raise ValueError("缺少完整业务分析示例")
        expected = tuple(h for h in expected if h in headings)
    if sections[0].strip() or headings != expected:
        raise ValueError("技能模块缺失、重复或顺序错误")
    for content in sections[2::2]:
        if not any(line.strip() and not line.lstrip().startswith("#") for line in content.splitlines()):
            raise ValueError("技能模块缺少内容")


def _parse_skill(text: str) -> Skill:
    header, raw, body = re.split(r"^---[ \t]*$", text, maxsplit=2, flags=re.MULTILINE)
    metadata = yaml.load(raw, Loader=_MetadataLoader)
    if header.strip() or not isinstance(metadata, dict) or not metadata.keys().isdisjoint({"planning", "interpretation"}):
        raise ValueError("技能元数据无效")
    parts = re.split(r"^## (.+)$", body, flags=re.MULTILINE)
    if parts[0].strip() != "# " + metadata.get("title", "") or parts[1::2] != ["调用规划", "专业解读", "参考附录"]:
        raise ValueError("技能标题或分区无效")
    planning, interpretation, appendix = parts[2::2]
    _check_sections(planning, MODULES[:4])
    _check_sections(interpretation, MODULES[4:])
    _check_sections(appendix, APPENDICES, appendix=True)
    # 不保存附录，阻止通用序列化、网页目录、规划及解读意外引用示例数字。
    item = Skill.model_validate({**metadata, "planning": planning, "interpretation": interpretation})
    if (not set(item.indicators) <= _INDICATORS or len(item.indicators) != len(set(item.indicators))
            or (item.indicators and item.name not in NAMES)):
        raise ValueError("技能指标配置无效")
    analysis_catalog({item.name: item})
    return item


def analysis_catalog(specs: dict[str, Skill]) -> dict[str, dict]:
    """校验主责、依赖和引用范围，保留 Skill 文件的启用状态和业务说明。"""
    result = {}
    for name, item in specs.items():
        for row in item.analyses:
            expected = _ANALYSIS_CONTRACTS.get(row.id)
            if (not expected or name != item.name or row.id in result or RISK not in item.tools
                    or (name, set(row.requires), set(row.rules_refs)) != expected
                    or len(row.requires) != len(set(row.requires)) or len(row.rules_refs) != len(set(row.rules_refs))):
                raise ValueError("补充分析未登记、重复或超出技能范围")
            result[row.id] = dict(owner=name, **row.model_dump())
    return result


def capture_rules(specs: dict[str, Skill], loaded) -> dict[str, dict]:
    """从本任务实际使用的版本提取专业正文，隔离规划、权限、输出模板与附录。"""
    result = {}
    for name in dict.fromkeys(loaded):
        if name in NAMES and name in specs:
            skill = specs[name]
            text = skill.interpretation.partition("### " + MODULES[7])[0].strip()
            result[name] = dict(title=skill.title, version=skill.version,
                                indicators=tuple(skill.indicators), text=text)
    return result


def rule_owners(rules, metrics):
    """直接取证、批量补读与历史核算共用。RR25 水平沿用偏斜规则，综合等级不新增指标。"""
    keys = {"rr25_change" if key == "rr25" else key for key in metrics}
    return [name for name in NAMES if name in rules and (
        (name == "comprehensive" and "alert_level" in keys) or keys.intersection(rules[name]["indicators"])
    )]


QA_NAMES = ("report_qa", "historical_statistics", "scenario_analysis")


def skill_path(name: str, root: Path | None = None) -> Path:
    """两个目录只共享定位规则。权限、解析和版本核验由各调用方独立完成。"""
    if name in NAMES:
        category = "analysis"
    elif name in QA_NAMES:
        category = "qa"
    else:
        raise ValueError("未知技能名称")
    return (root or ROOT) / category / name / "SKILL.md"


def load_catalog(root=None):
    root = root or ROOT
    result = {}
    for name in NAMES:
        try:
            text = skill_path(name, root).read_text(encoding="utf-8-sig")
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
            "取有效指标最高等级并保留并列触发项，全部无效才留空", "标准合约敏感度与模拟敞口分开计算",
            "交易日与模拟市场独立选择，真实 Vega 单位未确认时不估算金额损益"]),
    CASE: ("检索历史风险案例", ["同一任务、同一快照的量化证据"], ["相似案例日期、方向和分位距离"],
           ["工作台仅在真实市场正式等级大于 0 时自动检索", "仅使用早于分析日的同源历史，模拟市场不自动检索", "按触发指标和方向匹配，合并连续异常并选取至多三个案例"]),
    REPORT: ("生成并归档风险报告", ["量化证据与案例状态", "解读及模型记录"], ["同源 JSON 和 Markdown", "归档引用"],
             ["核对快照和正式分级", "保留质量标记与追溯依据，文末列明缺项原因和分析局限", "标明模拟数据、参评范围和缺失项，临时试算排除在标准回归之外"])
}


def tool_directory(discovered):
    available = {item["name"] for item in discovered if isinstance(item.get("name"), str)}
    return analysis_tool_rows(available, load_catalog())


def analysis_tool_rows(available, skills):
    from riskapp.integrations.mcp.plugins import BUSINESS_TOOLS

    # 网关仅提供可用名称。说明从本地业务注册表取，不透传任意描述、原始 schema 或元数据。
    rows = []
    for tool, (title, inputs, outputs, features) in TOOL_DETAILS.items():
        if tool not in available:
            continue
        service, name = tool.split("__")
        rows.append({
            "name": tool, "title": title, "service": service, "description": BUSINESS_TOOLS[service][name][0],
            "inputs": ["任务编号（trace_id）"] + inputs, "outputs": outputs, "features": features,
            "skills": [s.name for s in skills.values() if tool in s.tools],
        })
    return rows
