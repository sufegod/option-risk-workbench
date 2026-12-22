"""网页与归档共用的风险名称、单位、模型和技能标识格式。"""
import json
import re


FEATURE_NAMES = {"iv_deviation":"IV 历史偏离", "rr25_change":"RR25 偏斜变化", "term_spread":"期限结构",
                 "curvature":"局部曲率", "concentration":"Gamma／Vega 截面集中度"}
CASE_NAMES = {"matched":"已匹配", "no_match":"无相似案例", "no_alert":"无预警，跳过检索",
              "disabled":"案例服务已停用，未自动检索", "unauthorized":"案例检索工具未授权，未自动检索",
              "unavailable":"案例服务不可用", "unevaluable":"缺少正式等级", "not_requested":"未请求"}
V1_TITLES = {"market": "市场风险分析", "portfolio": "持仓风险分析",
             "cases": "历史案例对照", "watch": "重点核查事项"}
POSITION_STATUS = {"normal": "正常", "notice": "提示", "breach": "超限", "unavailable": "无法评估"}
STRENGTH_NAMES = {"standard": "标准", "light": "轻度", "medium": "中度", "strong": "重度"}


def display(v):
    if v is None:
        return "缺失"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, allow_nan=False)
    if isinstance(v, float):
        return format(v, ".6g")
    return str(v)


def model_identity(analysis):
    """仅使用归档时的显示名称和原始编号，旧报告保留原格式。"""
    def label(name, identifier):
        if not name or name == identifier:
            return identifier
        # 用户可自定义账户名，避免将展示文字渲染成链接或图片。
        text = re.sub(r"([\\`*_\[\]<>|])", r"\\\1", " ".join(name.splitlines()))
        return f"{text}（{identifier}）"

    provider = label(analysis.get("provider_name"), analysis["provider"])
    model = label(analysis.get("model_name"), analysis["requested_model"])
    title = "账户" if analysis.get("provider_name") else "厂商"
    return f"{title} {provider}，请求模型 {model}"


def skill_records(analysis):
    """沿用归档的加载顺序和版本。旧报告不从当前目录推断历史版本。"""
    versions = analysis.get("skill_versions", {})
    for name in analysis["skills"]:
        version = f" v{versions[name]}" if name in versions else ""
        yield f"- {name}{version} · {analysis['skill_reasons'][name]}"
