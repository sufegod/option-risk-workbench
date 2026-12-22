"""按任务实际加载记录取用同版专业规则。"""
import yaml

from riskapp.agent import skill_loader as skill_catalog
from riskapp.qa.records import timeline


def _skill(name):
    path = skill_catalog.skill_path(name)
    skill = skill_catalog._parse_skill(path.read_text(encoding="utf-8-sig"))
    if skill.name != name:
        raise ValueError
    return skill


def _rules(report, names, versions=None, *, metrics=(), captured=None):
    # 只引用任务确实加载过的同版专业解读，不发送执行规划、工具权限或附录示例。
    if not names and not metrics:
        return {}
    analysis = report.get("analysis") or {}
    loaded = analysis.get("skills") or []
    expected = analysis.get("skill_versions") or {}
    if captured is None:
        # 兼容没有网页会话的离线调用，仍须精确匹配版本。已冻结的会话不再回读当前文件。
        specs = {}
        for name in skill_catalog.NAMES:
            if name not in loaded or not expected.get(name) or not (metrics or name in names):
                continue
            try:
                specs[name] = _skill(name)
            except (OSError, TypeError, ValueError, yaml.YAMLError):
                continue
        captured = skill_catalog.capture_rules(specs, specs)
    selected = [*skill_catalog.rule_owners(captured, metrics), *names]
    output = {}
    for name in dict.fromkeys(selected):
        rule = captured.get(name)
        if (name not in skill_catalog.NAMES or name not in loaded or not rule
                or expected.get(name) != rule["version"]):
            continue
        output[f"{rule['title']} v{rule['version']}"] = rule["text"]
        if versions is not None and name not in versions:
            timeline.skill(name, rule["version"], rule=True)
            versions[name] = rule["version"]
    return output
