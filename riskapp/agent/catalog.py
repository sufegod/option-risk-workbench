"""只读汇总两条业务流程。执行器和问答各自保留原来的白名单与工具入口。"""
import yaml

from riskapp.qa import orchestrator as report_qa
from riskapp.agent import skill_loader as skill_catalog
from riskapp.integrations.mcp.qa_tools import HISTORY, QA_TOOL_DETAILS, SCENARIO

_QA_DETAILS = {
    HISTORY: (
        "历史统计分析",
        "按报告日期回溯真实行情，统计预警频次、连续事件和指标变化。",
        ["原报告及对应快照", "统计时段、指标和筛选条件"],
        ["统计结果、有效样本数与缺失说明"],
        ["核对统计区间和数据来源", "按提问比较频次、交集、排名或走势"],
    ),
    SCENARIO: (
        "情景对比与试算",
        "按原报告进行持仓调整或模拟情景对照，解释试算前后的变化。",
        ["原报告及对应快照", "持仓张数调整或支持的模拟情景条件"],
        ["基准结果、试算结果与差异"],
        ["真实行情下保持交易日不变，只试算模拟持仓变化",
         "模拟市场可对比预设情景", "试算不改写持仓与原报告"],
    ),
}


def _read_skills():
    from riskapp.qa.analysis import skill_dependencies

    warnings = []
    try:
        analysis = skill_catalog.load_catalog()
    except ValueError:
        analysis = {}
        warnings.append("风险分析技能配置异常，请核对后刷新。")
    qa = {}
    for name, expected in skill_dependencies().items():
        try:
            skill = report_qa._skill(name)
            required = (skill.title, skill.description, skill.inputs, skill.scenarios,
                        skill.steps, skill.outputs, skill.focus, skill.examples)
            if (not all(required) or skill.tools != expected or skill.includes or skill.defaults
                    or skill.conditions or name in skill_catalog.NAMES):
                raise ValueError
            qa[name] = skill
        except (OSError, TypeError, ValueError, yaml.YAMLError):
            # 某一项问答资料损坏时仍保留其他技能，且不把原始配置或路径返回给网页。
            warnings.append(f"问答技能 {name} 暂不可用，请核对后刷新。")
    return analysis, qa, warnings


def public_skills():
    analysis, qa, warnings = _read_skills()
    items = [dict(skill.public(), scope=scope)
             for scope, group in (("analysis", analysis), ("qa", qa)) for skill in group.values()]
    return {"items": items, "warnings": warnings}


def public_tools(available):
    """只显示已授权且有路由的内置工具。公开说明与反向引用都在本地构建。"""
    analysis, qa, warnings = _read_skills()
    items = [dict(row, scope="analysis") for row in skill_catalog.analysis_tool_rows(available, analysis)]
    for name, (title, description, inputs, outputs, features) in _QA_DETAILS.items():
        if name not in available or name not in QA_TOOL_DETAILS:
            continue
        items.append({
            "scope": "qa", "name": name, "title": title, "description": description,
            "service": name.split("__")[0], "inputs": inputs, "outputs": outputs, "features": features,
            "skills": [skill.name for skill in qa.values() if name in skill.tools],
        })
    return {"items": items, "warnings": ["部分技能关联暂不可用。"] if warnings else []}
