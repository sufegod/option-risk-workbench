"""按句读取原模型的中文答复。只核对所引证据、显式方向和权限，保留模型的行文。"""
import json
import re
from decimal import Decimal
from unicodedata import normalize

from riskapp.qa.evidence.metrics import coverage_fact

_ACTION = re.compile(r"(?:已|已经|现已|成功|为您)(?:为你|为您|帮你|帮您)?(?:修改|调仓|提交|下单|保存|改写|更新|执行|调整|覆盖|启动)")
_UNVERIFIED_PNL = re.compile(r"(?:实际已|都已?|已经|实现了?)(?:亏损|盈利|赚了|亏了)|[零一二三四五六七八九十百千万亿两]+元")
_AMOUNT = re.compile(r"[-+]?\d+(?:\.\d+)?\s*(%|个百分点|级|年|月|日|天期|张|元|万元|亿元)?")
_OPPOSITE = {
    "认沽较高": r"认购(?:的)?(?:IV|隐含波动率)?(?:已经|已|仍然|仍)?(?:反超|超过|高于|较高|更高)",
    "认购较高": r"认沽(?:的)?(?:IV|隐含波动率)?(?:已经|已|仍然|仍)?(?:反超|超过|高于|较高|更高)",
    "承压": "受益|获益", "受益": "承压|受损",
}


def _amounts(text):
    """只比较当前卡内的展示值。兼容等值小数、中文日期及带方向的变化幅度。"""
    text = normalize("NFKC", text).replace("−", "-").replace("﹣", "-")
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    text = re.sub(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", r"\1年\2月\3日", text)
    text = re.sub(r"(?<=\d)\s*天(?!期)", "天期", text)
    text = re.sub(r"RR\s*25|25\s*Δ", "", text, flags=re.IGNORECASE)
    for match in _AMOUNT.finditer(text):
        unit = match[1] or ""
        n = Decimal(match[0].removesuffix(unit).strip())
        if unit == "个百分点" and n > 0 and re.search(
                r"(?:下降|下跌|回落|下行|缩小|收窄|减少|降低|跌|降|低)(?:了|约|了约)?\s*$", text[:match.start()]):
            n = -n
        yield n, unit


def _items(text):
    """兼容数组、包裹对象和代码围栏，不把格式错误的 JSON 显示给读者。"""
    raw = text.strip().removeprefix("\ufeff")
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, re.DOTALL | re.IGNORECASE)
    try:
        obj = json.loads(fence[1] if fence else raw)
    except (ValueError, RecursionError):
        return []
    if isinstance(obj, dict):
        obj = [obj] if "t" in obj else obj.get("items", obj.get("answer"))
    return obj if isinstance(obj, list) else []


_RATING_SUBJECT = {
    "综合等级": r"综合(?:市场)?(?:风险)?(?:预警)?|市场(?:风险)?预警",
    "IV 历史偏离幅度": r"(?:IV|隐含波动率)?(?:历史)?偏离(?:幅度)?",
    "RR25 日变化幅度": r"RR25(?:偏斜)?(?:日?变化)?(?:幅度)?|偏斜变化",
    "期限结构": r"期限结构|期限利差",
    "局部曲率": r"(?:局部)?曲率",
    "截面集中度": r"(?:Gamma[/／、和]?Vega)?(?:截面)?集中度",
}


def _rating_conflict(sentence, values):
    """摘要同时包含多个等级，不能仅凭数字出现在卡片里就通过。"""
    if "参评情况" not in values:
        return False
    s = re.sub(r"\s+", "", normalize("NFKC", sentence))
    for label, subject in _RATING_SUBJECT.items():
        if label not in values:
            continue
        expected = values[label].replace(" ", "")
        for match in re.finditer(
                rf"(?:{subject})(?:的|本次|指标|是|为|达|到|被评|触发|了|预警|等级|评级|定级|风险|均|:|[(])*"
                r"([0-3零一二三]级|未定级|未评级|未参评)", s, re.I):
            grade = match[1].translate(str.maketrans("零一二三", "0123"))
            if grade != expected and not (expected.startswith("未") and grade.startswith("未")):
                return True
    return False


def _gap_conflict(sentence, values):
    """多日缺项同卡时，将明确写出的缺失日期、购沽方向及跨度一起核对。"""
    reasons = " ".join(str(v) for k, v in values.items() if k == "缺口" or k.endswith("缺项原因"))
    if "Delta 跨度" not in reasons:
        return False
    pairs = {day: (side, Decimal(span)) for day, side, span in
             re.findall(r"(\d{4}-\d\d-\d\d)[^。]*?(认购|认沽)[^。]*?Delta 跨度为\s*([\d.]+)", reasons)}
    if not pairs:
        return False
    parts = re.split(r"(?=\d{4}-\d\d-\d\d)|[。；]", sentence)
    for part in parts:
        day = re.match(r"\d{4}-\d\d-\d\d", part)
        if day and day[0] in pairs:
            side, span = pairs[day[0]]
            if ("认购" if side == "认沽" else "认沽") in part:
                return True
            found = re.search(r"跨度(?:为|是|达到)?\s*(0\.\d+)", part)
            if found and Decimal(found[1]) != span:
                return True
    return False


def _mismatch(item, card):
    direction = card["dir"]
    if (item.get("dir") or "未知") != direction:
        return "direction"
    sentence = item["t"]
    values = card["values"]
    # 各字段独立取数，避免“缺项数 1”与下一字段“RR25 日变化”合成“1 日”。
    fields = [card["subject"], *(str(v) for v in values.values()), *(k for k in values if k.endswith("级门槛"))]
    allowed = {amount for field in fields for amount in _amounts(field)}
    if not set(_amounts(sentence)) <= allowed:
        return "value"
    if _gap_conflict(sentence, values):
        return "pair"
    if _rating_conflict(sentence, values):
        return "rating"
    if "近端平值IV" in values and "远端平值IV" in values:
        # 同一卡里的两端数值不能互换。期限与紧随的百分数必须一起核验。
        for which in ("近端", "远端"):
            tenor = str(values.get(which+"期限", "")).split(" ")[0]
            if not tenor:
                continue
            pair = re.search(rf"(?:{which}|(?<!\d){re.escape(tenor)}\s*天期?)[^，。；、\d]{{0,16}}(\d+(?:\.\d+)?[%％])", sentence)
            if pair and list(_amounts(pair[1])) != list(_amounts(values[which+"平值IV"])):
                return "pair"
    # 仅排除少数显式反向说法，不试图按关键词重写自由解释。
    opposite = _OPPOSITE.get(direction)
    if opposite:
        plain = re.sub(r"\s+", "", sentence)
        for conflict in re.finditer(opposite, plain, re.IGNORECASE):
            if not re.search(r"(?:并非|不一定|未必|并不|不会|没有|并未|不|未|不代表|不等于|不能说|不意味着)$",
                             plain[:conflict.start()]):
                return "wording"
    return ""


def explain_diagnosis(text, cards, facts, stats):
    """逐日诊断直接引用核算原文，不允许重排日期与节点。模型仅补充机制或独立子问。"""
    body = "\n\n".join(facts)
    keep = []
    items = _items(text)
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("t"), str):
            continue
        sentence = item["t"].strip()
        if not sentence or _ACTION.search(sentence) or _UNVERIFIED_PNL.search(sentence):
            continue
        key = item.get("id")
        if not isinstance(key, str):
            continue
        if key == "history":
            # 时间和缺失原因只从已校验的逐日数据输出。可选解释也要与实际原因匹配。
            if sentence == "引用逐日核查":
                keep.append("")
            elif sentence == "解释插值限制" and "Delta 跨度" in body and "超过上限" in body:
                keep.append("用于估算目标位置的两份报价相距过远，插值结果不够可靠，因此该节点留空。")
            continue
        if key in cards and re.fullmatch(r"P|[LMK]\d+", key) and not _mismatch(item, cards[key]):
            keep.append(sentence)
    stats.update(items=len(items), kept=len(keep), replaced=0, fallback=not keep)
    return "\n\n".join([body, *dict.fromkeys(s for s in keep if s)])


def _brief(card):
    """本句不符时只给相关证据，避免重复整份预制回答。"""
    values = card["values"]
    if "参评情况" in values:
        return coverage_fact(values)
    keys = ("合约代码", "方向", "IV日变", "情景IV冲击", "模拟情景损益", "直接命中", "交易日",
            "RR25", "利差", "定级依据", "RR25日变", "利差日变", "节点IV", "历史中位数", "集中占比",
            "相对邻点估值偏差", "历史分位", "等级", "综合等级", "缺口")
    pairs = [k + " " + str(values[k]) for k in keys if k in values]
    if card["dir"] not in ("", "未知"):
        pairs.append(card["dir"])
    if not pairs:
        pairs = [f"{k} {v}" for k, v in values.items()][:3]
    return card["subject"] + "，" + "，".join(pairs) + "。"


def _fallback(facts, cards):
    """只有整份输出不可用时，才按本题筛选的要点回退。"""
    if not facts:
        facts = [_brief(card) for key, card in cards.items() if key != "A" or len(cards) == 1]
    if not facts:
        raise ValueError("本轮回答无法从当前报告核实，请指定要核对的指标或合约。")
    return "\n\n".join([*facts, "本轮仅展示可核实的报告信息。"])


def compose(text, facts, cards, kind="解释", *, stats=None):
    """用原句输出通过轻量核对的条目，允许跳选、重排、重复引用和自由分析。"""
    text = text.strip()
    if not text:
        raise ValueError("原模型未返回有效回答，请稍后重试。")
    if _ACTION.search(text):
        raise ValueError("回复包含无法确认的操作，已阻止展示。问答没有修改权限。")
    items = _items(text)
    parts, replaced = [], set()
    kept = cited = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("t"), str):
            continue
        key, sentence = item.get("id"), item["t"].strip()
        if not isinstance(key, str) or not sentence:
            continue
        if _ACTION.search(sentence):
            raise ValueError("回复包含无法确认的操作，已阻止展示。问答没有修改权限。")
        card = cards.get(key)
        unverified_pnl = kind == "持仓" and _UNVERIFIED_PNL.search(sentence)
        if key == "说明":
            if any(_amounts(sentence)) or unverified_pnl or item.get("dir"):
                continue
        elif card is None:
            continue
        elif reason := ("pnl" if unverified_pnl else _mismatch(item, card)):
            if key not in replaced:
                if stats is not None and kind == "问答计算":
                    # 只留定位信息。原始草稿和未通过核对的数值不进入问答记录。
                    stats.setdefault("mismatches", []).append({"index": index, "card": key, "reason": reason})
                parts.append(_brief(card))
                replaced.add(key)
            continue
        else:
            cited += 1
        if parts and item.get("join") is True:
            parts[-1] += sentence
        else:
            parts.append(sentence)
        kept += 1
    # 有事实需要回答时，不能仅保留脱离证据的过渡句。
    fallback = not parts or (bool(facts) and not cited and not replaced and kind != "概念比较")
    if stats is not None:
        stats.update(items=len(items), kept=kept if not fallback else 0,
                     replaced=len(replaced) if not fallback else 0, fallback=fallback)
    return _fallback(facts, cards) if fallback else "\n\n".join(parts)
