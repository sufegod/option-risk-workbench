"""独立核验并合并各段模型增量，保留本地事实和分项回退记录，生成同源报告结构。"""
import json
import re

from riskapp.analysis.portfolio_risk.interpretation import block_rejection, check_row, references

from .evidence import TITLES, _heading, limitations
from .validation import _rejection


def _portfolio_parts(risk, case, body, candidates, specs, failure, other):
    """不从未校验的文本推演事实。只拼入通过的独立解释，其他部分沿用原有量化正文。"""
    rows, adopted = [], []
    seen = re.sub(r"\s+", "", body["summary"] + body["portfolio"] + "".join(other))
    for key, spec in specs.items():
        block = candidates.get(key) if isinstance(candidates, dict) else None
        reason = None
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            reason = "未取得文本" if failure else "缺少对应解读"
        elif block.keys() != {"ref", "text"} or block["ref"] != spec["ref"]:
            reason = "证据引用不符"
        else:
            text = "".join(s.strip() for s in block["text"].splitlines())
            if not text or re.sub(r"\s+", "", text) in seen:
                reason = "空白或重复"
            else:
                reason = block_rejection(key, spec, text, risk) or _rejection("portfolio", text, risk, case)
                if reason == "超出本次有效指标的解释范围":
                    reason = "该段含未参评指标或越界概括"
                if not reason:
                    adopted.append(text if text.endswith(("。", "！", "？")) else text + "。")
                    seen += re.sub(r"\s+", "", text)
        rows.append(check_row(key, spec, reason))
    return "".join(adopted), rows


def assemble(risk, case, body, evidence, raw, failure=None):
    """解读只补充相应段落。单段失配时保留其本地核验内容，其他段各自独立。"""
    try:
        notes = json.loads(raw)
    except (TypeError, ValueError):
        notes = None
    if not isinstance(notes, dict):
        failure = failure or "解读格式不可用"
        notes = {}
    accepted = {}
    rejected = {}
    checks = []
    for name in evidence["需要字段"]:
        value = notes.get(name)
        # 仍可校验旧版整段文本。新版按本次原始证据重新确定允许的引用，独立处理每个子块。
        if name == "portfolio" and not isinstance(value, str) and (specs := references(risk)):
            text, checks = _portfolio_parts(risk, case, body, value, specs, failure, accepted.values())
            if text:
                accepted[name] = text
            else:
                rejected[name] = "、".join(dict.fromkeys(row["reason"] for row in checks))
            continue
        if not isinstance(value, str):
            rejected[name] = "未取得文本" if failure else "字段缺失或非文本"
            continue
        text = "".join(line.strip() for line in value.splitlines())
        if not text or text in accepted.values() or text in body[name]:
            rejected[name] = "空白或重复"
            continue
        for token, phrase in evidence["可引用短语"].items():
            text = text.replace(phrase, token)
        rejected[name] = "引用或事实不符"
        if any(t not in evidence["可引用短语"] for t in re.findall(r"\[[^\]]+\]", text)):
            continue
        if re.search(r"(?:未达|低于|高于|超过|升至|降至|调至|不是|不属于|并非|没有|变为|改判).{0,6}\[", text):
            continue
        reason = _rejection(name, text, risk, case)
        if reason:
            rejected[name] = reason
        else:
            for token, phrase in evidence["可引用短语"].items():
                text = text.replace(token, phrase)
            accepted[name] = text
            rejected.pop(name)
    missing = [name for name in evidence["需要字段"] if name not in accepted]
    partial = any(row["status"] == "local" for row in checks)
    mode = "local" if not accepted else "mixed" if missing or partial else "model"
    paragraphs = dict(body)
    for key, text in accepted.items():
        # 模型只能组织本段新增解读。固定事实、题头和跨段分隔始终由本地控制。
        base, sep, tail = paragraphs[key].partition("\n\n")
        seen = re.sub(r"\s+", "", body["summary"] + body[key])
        lines = [s for s in re.split(r"(?<=[。！？])", text) if s and re.sub(r"\s+", "", s) not in seen]
        extra = "".join(dict.fromkeys(lines))
        if extra:
            if key == "portfolio" and not extra.endswith(("。", "！", "？")):
                extra += "。"
            base = extra + base if key == "portfolio" else base + extra
        paragraphs[key] = base + sep + tail
    heading = _heading(risk)
    result = {
        "version": "reading-v2",
        "generation": mode,
        "heading": heading,
        "summary": paragraphs["summary"],
        "standalone_summary": heading + "\n\n" + paragraphs["summary"],
        "sections": [{"id": k, "title": title, "text": paragraphs[k]}
                     for k, title in TITLES.items() if paragraphs[k]],
        "model_sections": list(accepted),
        "fallback_sections": missing,
        "fallback_details": rejected,
        "fallback_reason": failure
        or (
            "模型解读均未通过校验，全部使用本地核验结果"
            if not accepted
            else "部分解读缺失或未通过事实校验"
            if missing or partial
            else None
        ),
    }
    if checks:
        result["portfolio_checks"] = checks
    if note := limitations(risk):
        result["limitations"] = note
    return result
