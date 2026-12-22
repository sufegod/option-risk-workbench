"""按报告原始字段核对指标、分位、等级和位置，供单次问答取证。"""
import math
import re

METRICS = dict(RR="rr25_change", IV="iv_deviation", Term="term_spread", Curve="curvature", Conc="concentration")

_FEATURES = {
    "rr25_change": ("RR25 日变化幅度", r"rr\s*25|偏斜|两翼"),
    "iv_deviation": ("IV 历史偏离幅度", r"历史偏离|IV\s*偏离|稳健\s*Z"),
    "term_spread": ("期限结构", r"期限结构|倒挂|期限利差"),
    "curvature": ("局部曲率", r"曲率|不平滑"),
    "concentration": ("截面集中度", r"截面集中|敏感度集中"),
}


def _number(n):
    return type(n) in (int, float) and math.isfinite(n)


def _percent(n):
    return f"{n * 100:.2f}".rstrip("0").rstrip(".") + "%"


def _cutoffs(rule):
    cuts = rule.get("percentiles")
    if (isinstance(cuts, (list, tuple)) and len(cuts) == 3 and all(_number(c) for c in cuts)
            and 0 < cuts[0] < cuts[1] < cuts[2] <= 1):
        return cuts
    return ()


def _rank_fact(name, item, rule, question=""):
    """只根据原报告提供的计数和分级线复核，不从舍入后的百分数反推样本。"""
    title = _FEATURES[name][0]
    if name == "term_spread":
        title += {"change": "（利差日变幅度）", "spread": "（倒挂水平）"}.get(item.get("ranking_basis"), "")
    pct, level = item.get("percentile"), item.get("level")
    if not _number(pct) or not 0 <= pct <= 1 or type(level) is not int:
        return f"{title}缺少可核实的分位或等级，不能按零级处理。"
    cuts = _cutoffs(rule)
    if cuts and level != sum(pct >= t for t in cuts):
        return f"{title}的分位与归档分级线、等级有冲突，无法确认分级。"
    text = f"{title}的历史分位为 {_percent(pct)}"
    if cuts:
        if level:
            text += f"，达到 {level} 级门槛 {_percent(cuts[level-1])}"
        if level < len(cuts):
            text += f"，低于 {level+1} 级门槛 {_percent(cuts[level])}"
    else:
        text += "，缺少原分级线，无法复核门槛"
    text += f"。报告记录为 {level} 级。"
    below, count, window = item.get("below_count"), item.get("baseline_count"), rule.get("window")
    if (name == "term_spread" and item.get("ranking_basis") == "spread" and _number(item.get("value"))
            and item["value"] <= 0 and pct == 0 and below is None):
        return text + "未倒挂时该项按零分位处理，不能反推严格低于本次的样本数。"
    if not (type(window) is int and window > 0 and rule.get("rank_comparison") == "<"
            and type(count) is int and type(below) is int and 0 <= below <= count <= window and count):
        return text + "原始计数或比较口径不全，无法复原分位算式。"
    if not math.isclose(below / count, pct, abs_tol=1e-10):
        return f"{title}的归档计数与分位不一致，无法确认分位和分级依据。"
    equals = "=" if below * 10000 % count == 0 else "≈"
    formula = f"{below} ÷ {count} {equals} {_percent(pct)}"
    counts = (f"此前 {window} 个交易日是观察窗口，分母为 {count} 个有效样本，"
              f"其中 {below} 个严格小于本次。")
    if question and re.search("级|门槛", question) and not re.search("分[子母]|样本|个数|算|窗口", question):
        return text
    if question and re.search("算|怎么来|得出|求出|分[子母]|样本|个数", question) and "级" not in question:
        return (f"{formula}\n\n此前 {window} 个交易日有 {count} 个有效样本，其中 {below} 个样本的 "
                f"{title}严格小于本次。相等的样本不计入分子。")
    return text + "\n\n" + counts + "\n" + formula


_DEFINITIONS = {
    "iv_deviation": "IV 历史偏离看同一位置的隐含波动率（IV）与它自己的历史常态相差多远。",
    "rr25_change": "RR25 是同期限 25Δ 认购与认沽的 IV 之差。偏斜变化看这个差值比上个交易日变了多少。",
    "term_spread": "期限结构看近、远期平值 IV 的差异。分级时同时考虑倒挂水平和利差的日变化幅度。",
    "curvature": "局部曲率看中间行权价的 IV 与相邻两个行权价推算的水平相差多远。",
    "concentration": "截面集中度看敏感度有多大比例集中在同一个期限和行权价区域。",
}
_NODE_NAMES = {"call25": "25Δ 认购", "put25": "25Δ 认沽", "atm": "平值"}


def _location_fact(name, item, rule, *, named=False):
    """按归档中的原值计算差额。仅在展示时舍入，比例和百分点分开处理。"""
    loc = item.get("location") or {}
    days = loc.get("tenor_days")
    tenor = f"{days} 天期" if _number(days) else ""
    if name == "iv_deviation":
        iv, median = loc.get("iv"), loc.get("median")
        node = _NODE_NAMES.get(loc.get("node"))
        if node and _number(iv) and _number(median):
            window = rule.get("iv_window")
            baseline = f"此前 {window} 个交易日的" if window else "历史"
            label = "这个位置的 IV" if named else f"{tenor} {node}的隐含波动率（IV）".strip()
            return f"{label} 为 {_percent(iv)}，{baseline}中位数为 {_percent(median)}。"
    if name == "rr25_change":
        now, prev = item.get("current_rr25"), item.get("previous_rr25")
        if _number(now) and _number(prev):
            side = "认购" if now > 0 else "认沽"
            lead = f"{tenor}认购与认沽的 IV 差距"
            if math.isclose(abs(now), abs(prev), abs_tol=1e-10):
                return lead + "与上个交易日相同。"
            trend = "扩大" if abs(now) > abs(prev) else "缩小"
            tail = f"，当前{side}的 IV 较高" if now else ""
            return f"{lead}比上个交易日{trend}了约 {100 * abs(abs(now)-abs(prev)):.2f} 个百分点{tail}。"
    if name == "term_spread" and all(_number(loc.get(f"{key}_{attr}")) for key in ("short", "long")
                                     for attr in ("days", "atm_iv")):
        return (f"{loc['short_days']} 天和 {loc['long_days']} 天的平值 IV 分别为 "
                f"{_percent(loc['short_atm_iv'])} 和 {_percent(loc['long_atm_iv'])}。")
    if name == "curvature" and _number(loc.get("signed_residual")) and _number(loc.get("strike")):
        side = {"C": "认购", "P": "认沽"}.get(loc.get("side"), "")
        rel = "高" if loc["signed_residual"] > 0 else "低"
        if loc["signed_residual"]:
            return (f"{loc.get('expiry') or ''} 到期、行权价 {loc['strike']} 的{side}合约 IV "
                    f"比相邻报价推算的水平{rel} {abs(loc['signed_residual'])*100:.2f} 个百分点。")
    if name == "concentration" and loc.get("region") and loc.get("greek"):
        return f"{loc['greek']} 最集中的区域是 {loc['region']}。"
    return ""


def _graded(name, item, rule):
    rank = _rank_fact(name, item, rule, "几级")
    return "级门槛" in rank and "无法" not in rank


def _overview(report, names):
    items, rule = report.get("features") or {}, report.get("calibration") or {}
    top = [n for n in report.get("triggers", []) if n in _FEATURES]
    level = report.get("alert_level")
    if level is None:
        return ["这份报告没有可用的综合等级，不能按零级处理。"]
    if level == 0:
        return ["综合预警为 0 级。有效指标均未达到预警线。"]
    if not top or any(not _graded(n, items.get(n, {}), rule) or items[n]["level"] != level for n in top):
        return [f"报告记录的综合预警为 {level} 级，现有证据不足以复核主因。"]
    titles = "、".join(_FEATURES[n][0] for n in top)
    other = [n for n in names if n not in top]
    lead = f"本次 {level} 级预警的主因是 {titles}。"
    named = False
    if top == ["iv_deviation"] and not other:
        loc = items[top[0]].get("location") or {}
        if (_number(loc.get("tenor_days")) and _number(loc.get("iv")) and _number(loc.get("median"))
                and loc.get("node") in _NODE_NAMES and loc['iv'] != loc['median']):
            side = "高" if loc["iv"] > loc["median"] else "低"
            named = True
            lead = (f"今天是 {level} 级预警，主因是 {loc['tenor_days']} 天期 "
                    f"{_NODE_NAMES[loc['node']]}的隐含波动率（IV）明显偏{side}。")
    details = []
    for name in dict.fromkeys(top + other):
        item = items.get(name, {})
        title = _FEATURES[name][0]
        if not _graded(name, item, rule):
            details.append(_rank_fact(name, item, rule, "几级"))
            continue
        if name in other:
            lead += f"{title}为 {item['level']} 级。"
        if len(top) + len(other) == 1:
            rank = _rank_fact(name, item, rule, "几级").split("。报告记录")[0]
            details.append(rank + "。")
        else:
            details.append(f"{title}的历史分位为 {_percent(item['percentile'])}。")
    where = [_location_fact(n, items.get(n, {}), rule, named=named) for n in (other or top)]
    if other or len(top) > 1:
        details.append(f"{level} 级门槛为 {_percent(rule['percentiles'][level-1])}。")
    if not other:
        count = report.get("valid_indicator_count")
        details.append(f"综合等级取 {count} 项有效指标中的最高等级。" if count else "综合等级取有效指标中的最高等级。")
    order = [lead, "".join(details), "".join(where)] if other else [lead, "".join(where), "".join(details)]
    return [s for s in order if s]


def metric_blocks(report, names, question, quote, *, concept, overview, rank):
    items, rule = report.get("features") or {}, report.get("calibration") or {}
    if concept and names:
        blocks = [_DEFINITIONS[n] for n in names]
        compare = []
        for name in names:
            item = items.get(name) or {}
            if _graded(name, item, rule):
                days = (item.get("location") or {}).get("tenor_days")
                tenor = f"{days} 天期 " if _number(days) else ""
                compare.append(f"{tenor}{_FEATURES[name][0]}为 {item['level']} 级")
        if len(names) == len(compare) and len(compare) > 1:
            blocks.append("本次报告中，" + "，".join(compare) + "。")
        return blocks
    if overview:
        return _overview(report, names)
    blocks = []
    for name in names:
        item = items.get(name) or {}
        if not rank:
            if re.search("怎么变|为何|为什么|位置|报价|方向|哪里|升|降|涨|跌|变化|哪一侧|哪边", question):
                fact = _location_fact(name, item, rule)
                if fact:
                    blocks.append(fact)
            continue
        fact = _rank_fact(name, item, rule, question)
        if "级门槛" in fact and len(names) == 1:
            source = question + quote
            claimed = [int(n) for n in re.findall(r"([0-3])\s*级", source)]
            denom = re.search(r"分母\s*(?:是|为|等于|用)?\s*(\d+)", source)
            wrong = []
            if claimed and item.get("level") not in claimed:
                wrong.append("等级")
            if denom and item.get("baseline_count") != int(denom[1]):
                wrong.append("分母")
            if wrong:
                fact = "需要纠正" + "和".join(wrong) + "的理解。" + fact
        blocks.extend(fact.split("\n\n"))
        if (name == "iv_deviation" and len(names) == 1 and "÷" in fact and rule.get("iv_window")
                and not re.search("级|门槛", question)):
            blocks.append(f"每天先用各位置此前 {rule['iv_window']} 个交易日的 IV 衡量各自偏离常态的程度，"
                          "再取标准化后绝对偏离最大的一项，和历史上每天的最大值比较。")
    return blocks


def _points(value):
    """只在展示时从 IV 小数换到百分点，保留差值正负号。"""
    if not _number(value):
        return None
    if math.isclose(value, 0, abs_tol=1e-12):
        return "0 个百分点"
    places = 2 if abs(value * 100) >= .005 else 10
    return f"{value * 100:+.{places}f}".rstrip("0").rstrip(".") + " 个百分点"


def _direction(value, positive="上升", negative="下降"):
    if not _number(value):
        return "未知"
    if math.isclose(value, 0, abs_tol=1e-12):
        return "持平"
    return positive if value > 0 else negative


def _metric_card(subject, fields, direction="未知"):
    return {"subject": subject, "values": {k: str(v) for k, v in fields.items() if v is not None},
            "dir": direction}


def coverage_card(report, *, reasons=False):
    """没有具体指标时独立核对综合评级。空触发名单无法区分零级与未评级。"""
    items = report.get("features") or {}
    valid, level = report.get("valid_indicator_count"), report.get("alert_level")
    rated = type(level) is int and level in range(4)
    values = {"交易日": report.get("as_of"), "参评情况": "归档明细不足"}
    if rated:
        values["综合等级"] = f"{level} 级"

    def card():
        return _metric_card("综合预警", values)

    # 只有原报告记录的完整指标集合、逐项等级与有效数一致时才回答参评范围。
    if (set(items) != set(_FEATURES) or type(valid) is not int or
            any(not isinstance(row, dict) or "level" not in row for row in items.values())):
        return card()
    levels = [row["level"] for row in items.values() if row["level"] is not None]
    missing = [key for key in _FEATURES if items[key]["level"] is None]
    gaps = {g["name"]: g.get("reason") for g in report.get("missing_indicators") or []
            if isinstance(g, dict) and "name" in g}
    if (len(levels) != valid or any(type(x) is not int or x not in range(4) for x in levels)
            or "alert_level" not in report or (level is not None and not rated)
            or level != max(levels, default=None)
            or (report.get("missing_indicators") is not None and set(gaps) != set(missing))):
        return card()
    cuts = _cutoffs(report.get("calibration") or {})
    if cuts and any(_number(row.get("percentile")) and row["level"] is not None
                    and sum(row["percentile"] >= t for t in cuts) != row["level"] for row in items.values()):
        return card()
    values.update({"指标总数": len(items), "有效指标数": valid, "缺项数": len(missing),
                   "参评情况": "全部参评" if not missing else "部分参评" if valid else "无有效指标"})
    if not valid:
        values["综合等级"] = "未评级"
    if missing:
        values["未参评指标"] = "、".join(_FEATURES[k][0] for k in missing)
        if reasons:
            for key in missing:
                if gaps.get(key):
                    values[_FEATURES[key][0] + "缺项原因"] = gaps[key]
    if valid and cuts:
        values["预警起点"] = _percent(cuts[0])
    elif valid:
        values["缺口"] = "归档分级线不可核实"
    return card()


def coverage_fact(values):
    """单句核对失败和整份格式损坏时共用同一句可核实的评级事实。"""
    grade = values.get("综合等级")
    if values["参评情况"] == "归档明细不足":
        prefix = f"报告记录的综合等级为 {grade}，" if grade else ""
        return prefix + "归档评级明细不足，无法核实参评情况及原因。"
    if values["参评情况"] == "无有效指标":
        return "当日没有有效指标，综合预警未评级。"
    total, valid = values["指标总数"], values["有效指标数"]
    scope = f"{total} 项指标全部参评"
    if valid != total:
        scope = f"{values['未参评指标']}未参评，{total} 项中有 {valid} 项有效"
    if grade == "0 级":
        start = values.get("预警起点")
        scope += "，均未达到" + (f" {start} 的预警线" if start else "预警线")
    return f"{scope}，综合为 {grade}。"


def _ranking(item, rule, missing):
    rank, level = item.get("percentile"), item.get("level")
    if not _number(rank) or not 0 <= rank <= 1 or type(level) is not int or level not in range(4):
        return {"缺口": missing or "没有可核实的分位或等级"}
    cuts = rule.get("percentiles") or []
    if (isinstance(cuts, (list, tuple)) and len(cuts) == 3 and all(_number(x) for x in cuts)
            and sum(rank >= x for x in cuts) != level):
        return {"缺口": "分位与等级不符"}
    values = {"历史分位": _percent(rank), "等级": f"{level} 级"}
    window, count, below = rule.get("window"), item.get("baseline_count"), item.get("below_count")
    if (item.get("ranking_basis") == "spread" and _number(item.get("value"))
            and item["value"] <= 0 and rank == 0 and below is None):
        return {**values, "分位口径": "未倒挂按零分位处理"}
    if (rule.get("rank_comparison") != "<" or not all(type(n) is int for n in (window, count, below))
            or not 0 < count <= window or not 0 <= below <= count):
        return {**values, "缺口": "原始样本数或比较口径不完整"}
    if not math.isclose(below / count, rank, abs_tol=1e-10):
        return {"缺口": "样本计数与分位不符"}
    return {**values, "观察窗口": f"{window} 个交易日", "有效样本": f"{count} 个", "严格小于": f"{below} 个"}


def _rr_cards(item, values):
    loc = item.get("location") or {}
    days = loc.get("tenor_days")
    now, prev = item.get("current_rr25"), item.get("previous_rr25")
    cards = {}
    for key, field, value in (("RR", "", now), ("RRprev", "previous_", prev)):
        if field and not _number(value):
            continue
        fields = {"交易日": loc.get("previous_day")} if field else values
        if days:
            fields.update({"期限": f"{days} 天期", "两翼": "25Δ"})
        fields["RR25"] = _points(value)
        for side, name in (("call", "认购"), ("put", "认沽")):
            wing = loc.get(field + side + "_iv")
            if _number(wing):
                fields[name + "IV"] = _percent(wing)
        cards[key] = _metric_card("前一交易日 RR25" if field else "当日 RR25（日变幅度定级）",
                                  fields, _direction(value, "认购较高", "认沽较高"))
    if _number(now) and _number(prev):
        diff = {"RR25日变": _points(now - prev), "绝对差距变化": _points(abs(now) - abs(prev))}
        for side, name in (("call_iv", "认购"), ("put_iv", "认沽")):
            current, earlier = loc.get(side), loc.get("previous_" + side)
            if _number(current) and _number(earlier):
                diff[name + "IV日变"] = _points(current - earlier)
        cards["RRdiff"] = _metric_card("RR25 与两翼日变（当日减前日）", diff, _direction(now - prev))
    elif _number(item.get("value")):
        cards["RRdiff"] = _metric_card("RR25 日变", {"RR25日变": _points(item["value"])}, _direction(item["value"]))
    return cards


def _term_cards(item, values):
    loc = item.get("location") or {}
    now, prev = item.get("value"), item.get("previous_spread")
    values["定级依据"] = {"spread": "倒挂水平", "change": "利差日变幅度"}.get(item.get("ranking_basis"))
    values["利差"] = _points(now)
    for field, name in (("inversion_percentile", "倒挂水平分位"), ("change_percentile", "利差日变幅度分位")):
        if _number(item.get(field)):
            values[name] = _percent(item[field])
    for field, name in (("short", "近端"), ("long", "远端")):
        days, iv = loc.get(field + "_days"), loc.get(field + "_atm_iv")
        if _number(days) and _number(iv):
            values[name + "期限"] = f"{days} 天期"
            values[name + "平值IV"] = _percent(iv)
    cards = {"Term": _metric_card("期限结构（近端减远端）", values, _direction(now, "倒挂", "未倒挂"))}
    if _number(prev):
        cards["Termprev"] = _metric_card("前一交易日利差", {"交易日": item.get("previous_day"), "利差": _points(prev)},
                                         _direction(prev, "倒挂", "未倒挂"))
        if _number(now):
            cards["Termdiff"] = _metric_card("期限利差日变", {"利差日变": _points(now - prev)}, _direction(now - prev))
    return cards


def metric_cards(report, names, *, include_contracts=False) -> dict[str, dict]:
    """只取本轮所选的指标，不向模型发送成品段落、历史底稿或整张报价表。"""
    selected = [name for name in dict.fromkeys(names) if name in _FEATURES]
    if not selected:
        return {}
    rule = report.get("calibration") or {}
    gaps = {g["name"]: g.get("reason") for g in report.get("missing_indicators") or []
            if isinstance(g, dict) and "name" in g}
    level, day = report.get("alert_level"), report.get("as_of")
    summary = {"交易日": day, "综合等级": f"{level} 级" if type(level) is int else "未评级",
               "有效指标数": report.get("valid_indicator_count"), "取值规则": "取有效指标最高等级，保留并列项"}
    cuts = _cutoffs(rule)
    if cuts:
        for index, cut in enumerate(cuts, 1):
            summary[f"{index}级门槛"] = _percent(cut)
    else:
        summary["缺口"] = "原分级线不可核实"
    for index, key in enumerate(report.get("triggers") or [], 1):
        if key in _FEATURES:
            summary[f"主因{index}"] = _FEATURES[key][0]
    cards = {"A": _metric_card("综合预警", summary)}
    for name in selected:
        item = (report.get("features") or {}).get(name) or {}
        loc, value = item.get("location") or {}, item.get("value")
        values = {"交易日": day, **_ranking(item, rule, gaps.get(name))}
        if "等级" in values:
            # 允许同一句直接对照指标分位和相邻分级线。
            for index in (item["level"], item["level"] + 1):
                label = f"{index}级门槛"
                if label in summary:
                    values[label] = summary[label]
        if include_contracts:
            for key, label in (("contracts", "计算所用合约"), ("call_contracts", "认购翼合约"), ("put_contracts", "认沽翼合约")):
                if loc.get(key):
                    values[label] = "、".join(map(str, loc[key]))
        title = _FEATURES[name][0]
        if name == "rr25_change":
            cards.update(_rr_cards(item, values))
        elif name == "term_spread":
            cards.update(_term_cards(item, values))
        elif name == "iv_deviation":
            values["位置"] = _NODE_NAMES.get(loc.get("node"))
            if loc.get("tenor_days"):
                values["期限"] = f"{loc['tenor_days']} 天期"
            if rule.get("iv_window"):
                values["常态窗口"] = f"{rule['iv_window']} 个交易日"
            if _number(rule.get("mad_scale")):
                values["MAD缩放系数"] = rule["mad_scale"]
            values["该节点历史有效观测数"] = loc.get("grid_observations")
            for field, label in (("iv", "节点IV"), ("median", "历史中位数"), ("mad", "绝对中位差")):
                if _number(loc.get(field)):
                    values[label] = _percent(loc[field])
            if _number(value):
                values["偏离"] = f"{value:+.2f} 个稳健标准差"
            cards["IV"] = _metric_card(title, values, _direction(value, "高于常态", "低于常态"))
        elif name == "curvature":
            diff = loc.get("signed_residual")
            values.update({"到期日": loc.get("expiry"), "类型": {"C": "认购", "P": "认沽"}.get(loc.get("side")),
                           "行权价": loc.get("strike"), "相对邻点估值偏差": _points(diff)})
            cards["Curve"] = _metric_card(title, values, _direction(diff, "高于邻点估值", "低于邻点估值"))
        elif name == "concentration":
            values.update({"区域": loc.get("region"), "敏感度": loc.get("greek"),
                           "集中占比": _percent(value) if _number(value) else None})
            cards["Conc"] = _metric_card(title, values)
    return cards
