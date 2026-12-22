"""在原规划请求中独立辨认问题。模型只描述所问范围，不生成工具参数。"""
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

PLAN = """需要计算时，operations 数组列出要申请的操作键，每个键一次，仅限 history、scenario、local、rank。按依赖顺序排列，先做前置步骤。
rank 只在提供了排序范围时使用，按已核对的范围筛选排序，不带参数。需调整选中持仓时先 rank 后 scenario，
使用 operations=["rank","scenario"]，scenario.portfolio_mode 为 adjust。不要猜测持仓编号或张数。
从本轮问题独立提取所问范围。省略对象时才看相关前文，已排除部分不再请求。
local 是逐笔补算，只在 operations 中出现，例如 {"operations":["local"]}。没有对应操作时省略对应对象。
有 history 时另附 history 对象，包含 relation 和 outputs。relation 为 single（单项）、joint（联合）、
separate（各自统计）、union（任一）、mixed_threshold（不同门槛）或 unspecified（未说明）。
outputs 只列明确要求的 count（次数或天数）、dates（日期明细），仅问走势或排名可填 []。
例：同时预警有几天，分别是哪几天？返回 {"operations":["history"],"history":{"relation":"joint","outputs":["count","dates"]}}。
有 scenario 时另附 scenario 对象，必须有如下五个字段。
dimension 为 strength（同预设不同强度或指定一档）、scenario（不同预设）或 unspecified（只改持仓等）。
requested_count 是本轮明确要求的档数或场景数，没说用 null。explicit_levels 仅列本轮点名的 light、medium、strong、standard。
explicit_scenarios 仅列本轮点名的编号，如 ["S02"]。两个列表没点名时填 []，不要补入原报告基准。
portfolio_mode 为 without（不导入）、adjust（改张数）、unchanged（明确要求原持仓）或 unspecified（未说明）。
若原持仓是减仓基准，例如“把原持仓全部减少25%”，仍属 adjust。仅在明确沿用且不调整原仓时填 unchanged。
例：全部持仓减半返回 {"operations":["scenario"],"scenario":{"dimension":"unspecified","requested_count":null,
"explicit_levels":[],"explicit_scenarios":[],"portfolio_mode":"adjust"}}。
取证请求中不得包含工具名、可执行参数或计算结果。"""


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _History(_Strict):
    relation: Literal["single", "joint", "separate", "union", "mixed_threshold", "unspecified"]
    outputs: list[Literal["count", "dates"]] = Field(max_length=2)


class _Scenario(_Strict):
    dimension: Literal["strength", "scenario", "unspecified"]
    requested_count: int | None = Field(ge=1, le=500)
    explicit_levels: list[Literal["light", "medium", "strong", "standard"]] = Field(max_length=4)
    explicit_scenarios: list[Annotated[str, Field(pattern="^S0[1-8]$")]] = Field(max_length=8)
    portfolio_mode: Literal["without", "adjust", "unchanged", "unspecified"]


class _Proposal(_Strict):
    operations: list[Literal["history", "scenario", "local", "rank"]]
    history: _History | None = None
    scenario: _Scenario | None = None


def proposal(text, plans):
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)
    try:
        obj = _Proposal.model_validate(json.loads(raw))
        # 仅校验开放范围。下一步独立检查用户明确要求，允许选取部分候选及改变顺序。
        chosen = set(obj.operations)
        if not chosen or len(chosen) != len(obj.operations) or not chosen.issubset(plans):
            return None
        scoped = chosen & {"history", "scenario"}
        if obj.model_fields_set != {"operations", *scoped}:
            return None
        for key in scoped:
            scope = getattr(obj, key)
            if scope is None or any(isinstance(v, list) and len(v) != len(set(v))
                                    for v in scope.model_dump().values()):
                return None
        return obj.model_dump(exclude_unset=True)
    except (ValueError, TypeError, RecursionError):
        return None


def history_issue(demand, model, params):
    """日期明细和命中数由同一工具同时提供，不能因模型少报输出而删减。"""
    relation = demand["relation"]
    if relation in ("separate", "union", "mixed_threshold"):
        return "当前支持单项统计或多项同门槛联合预警，不能把分项、任一或不同门槛合并为同时预警。"
    if any(demand.get(k) is not None and demand[k] != params.get(k, 1 if k == "min_level" else None)
           for k in ("period", "count", "min_level")) or any(
               demand.get(k) != params.get(k) for k in ("window", "anchor")):
        return "统计时段或等级门槛与问题不一致，请确认统计条件。"
    names = params["metrics"]
    if demand.get("diagnose") and params["operation"] != "diagnose":
        return "问题需要核查逐日缺失原因，不能用趋势或预警次数替代。"
    if demand.get("metrics") and set(demand["metrics"]) != set(names):
        return "统计指标与所问范围不一致，请明确要统计的指标。"
    if params["operation"] in ("alerts", "similar"):
        expected = "single" if len(names) == 1 else "joint"
        if relation not in (expected, "unspecified"):
            return "统计关系与所问指标不一致，请确认要统计的条件。"
        if relation == "unspecified" and model["relation"] not in (expected, "unspecified"):
            return "请确认是统计多项同时预警的天数，还是只统计其中一项？当前不支持一次分项或任一预警统计。"
    elif params["operation"] != "diagnose" and "count" in demand["outputs"]:
        return "请明确要统计的预警条件，不能用走势或排名代替命中天数。"
    return ""


def scenario_issue(demand, model, params):
    """只比对请求项。基准由工具另行附加，不能计入本题要求的档数。"""
    if demand.get("clarify"):
        return demand["clarify"]
    mode = demand["portfolio_mode"]
    without, books = params["without_portfolio"], params["quantities"]
    if (mode == "without" and (not without or books) or mode == "unchanged" and (without or books)
            or mode == "adjust" and not (books or without)):
        return "试算持仓与要求不一致，请确认是沿用原仓、调整张数还是不导入持仓。"
    if model["portfolio_mode"] == "adjust" and not (books or without):
        return "本轮未执行持仓调整。请明确要调整的合约和目标张数，或确认是否只看原持仓。"
    if mode == "unspecified" and model["portfolio_mode"] == "without" and not (without or books):
        return "请确认试算是否带入持仓，以及是否调整张数。"
    if params["unsupported_shock"]:
        return ""
    actual = {(s["scenario"], s["strength"]) for s in params["scenarios"]}
    codes, levels = {s for s, _ in actual}, {v for _, v in actual}
    axis = demand["dimension"]
    count = demand["requested_count"]
    targets = set(demand["resolved_scenarios"])
    grades = set(demand["resolved_levels"])
    if (len(actual) != len(params["scenarios"]) or codes != targets or levels != grades
            or count is not None and count != len(actual)
            or axis == "strength" and len(codes) != 1 or axis == "scenario" and len(levels) != 1
            or not set(demand["explicit_scenarios"]) <= codes or not set(demand["explicit_levels"]) <= levels):
        return "待提交的预设或强度与所问范围不一致，请确认情景编号和档位。"
    # 当前明确条件或最近可唯一定位的组合优先。模型发现未获印证的要求时，不静默沿用默认口径。
    if (not demand["explicit_scenarios"] and model["explicit_scenarios"]
            and set(model["explicit_scenarios"]) != codes):
        return "请确认本次要比较的情景编号。"
    if (not demand["explicit_levels"] and count is None and model["explicit_levels"]
            and set(model["explicit_levels"]) != levels):
        return "请确认本次要比较的冲击强度。"
    if (axis == "unspecified" and model["dimension"] != "unspecified" and not actual
            or count is None and not demand["explicit_levels"] and not demand["explicit_scenarios"]
            and model["requested_count"] not in (None, len(actual))):
        return "请确认比较的是同一情景的哪些强度，还是不同情景的同一强度。"
    return ""
