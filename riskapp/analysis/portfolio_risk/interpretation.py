"""持仓解读只引用本次 Risk 结果。模型只写解读，证据和校验日志均由程序生成。"""
import re

from riskapp.analysis.portfolio_risk.impact import opposing_terms


def sign(value):
    return "未知" if value is None else "正" if value > 0 else "负" if value < 0 else "零"


def term_pair(impact):
    """近远端专指当前报告比较的两组期限，不把正负 Vega 当作期限顺序。"""
    if not impact or not impact.get("complete"):
        return None
    terms = impact["terms"]
    pair = opposing_terms(terms) or (terms if len(terms) == 2 else None)
    return sorted(pair, key=lambda t: t["days"]) if pair else None


def references(risk):
    """只生成可解释的范围。保留相对方向，不外发合约编号、张数、金额或原始敞口。"""
    p = risk.get("portfolio") or {}
    impact = p.get("impact") if p.get("market_source") == risk["source"] else None
    if (not impact or not impact["complete"] or p.get("degraded") or impact["status"] == "unknown"
            or not any(t.get("quantity") for t in p.get("positions", []))):
        return {}
    result = {}

    def add(key, ref, title, goal, *facts):
        result[key] = {"ref": ref, "标题": title, "解读重点": goal, "依据": list(facts)}

    sim = risk.get("simulation")
    linked = impact["overall"]
    if linked["count"]:
        direct, regional = impact["direct"]["count"], impact["regional"]["count"]
        relation = ("合约与预警存在直接和区域关联。" if direct and regional else
                    "合约仅与预警区域重合。" if regional else "合约参与了预警指标计算。")
        facts = [relation]
        for g in ("gamma", "vega"):
            if linked.get(g) is not None and p.get(g) is not None:
                facts.append(f"关联持仓净 {g.title()} 为{sign(linked[g])}，全仓净 {g.title()} 为{sign(p[g])}。")
        add("impact", "linked_" + impact["primary"], "异常关联与全仓",
            "结合关联方式和主要敞口说明局部变化为何值得关注，区分局部与全仓。", *facts)
    elif not sim:
        facts = ["可评级项无预警。" if impact["status"] == "no_alert" else "持仓未与已识别的预警位置重合。"]
        facts += [f"全仓净 {g.title()} 为{sign(p[g])}。" for g in ("gamma", "vega") if p.get(g) is not None]
        add("impact", "whole_book", "组合自身敞口",
            "只解释全仓自身对标的价格或波动率变化的敏感性。", *facts)
    if sim and p.get("scenario_pnl") is not None:
        pnl = p["scenario_pnl"]
        zero_shock = sim.get("scenario") == "S06" and pnl == 0
        facts = [f"全仓一阶模拟损益为{sign(pnl)}。"]
        if zero_shock:
            facts.append("只调整敏感度分布，未改变隐含波动率。")
        else:
            moved = [t for t in p["positions"] if t.get("quantity") and t.get("scenario_pnl")]
            if moved:
                top = max(moved, key=lambda t: abs(t["scenario_pnl"]))
                side = ("认购" if top["side"] == "C" else "认沽") + ("空头" if top["quantity"] < 0 else "多头")
                facts.append(f"一阶模拟损益绝对值最大的合约为{side}，贡献为{sign(top['scenario_pnl'])}。")
        add("contract", "unchanged_iv" if zero_shock else "scenario_pnl", "情景影响",
            "解释本次冲击为何产生该结果，区分波动率影响和标的变动。", *facts)
    elif not sim and impact["show_terms"] and (pair := term_pair(impact)) and opposing_terms(pair):
        near, far = pair
        up, down = ("上升", "下降") if near["vega"] < 0 else ("下降", "上升")
        add("term", "spread_vega", "跨期敞口", "说明不同期限的波动率变化如何影响净额的解释。",
            f"近端为 {near['days']} 天，净 Vega 为{sign(near['vega'])}。"
            f"远端为 {far['days']} 天，净 Vega 为{sign(far['vega'])}。",
            f"若近端 IV {up}、远端 IV {down}，两组持仓可能同时承压。")
    elif not sim and impact["direct"]["count"] and linked.get("top_vega"):
        leg = next((t for t in p["positions"] if t.get("contract_id") == linked["top_vega"]), None)
        if leg and leg["contract_id"] in impact["direct"]["contracts"] and leg.get("iv_change") is not None:
            direction = "上升" if leg["iv_change"] > 0 else "下降" if leg["iv_change"] < 0 else "持平"
            add("contract", "own_iv", "关联合约", "区别合约自身日变与标准化指标的变化。",
                f"关联绝对 Vega 主要贡献合约为{'空头' if leg['quantity'] < 0 else '多头'}，自身 IV 较前日{direction}。")
    return result


ACCEPTED = "引用与持仓证据一致"
_REASONS = {
    "重复题头、推测动机或未提供具体证据的泛化表述", "该段包含未经核实的判断或重复了程序已给出的结论",
    "含无依据的结论、来源或不支持的表述", "混用市场来源", "混用模拟与真实市场口径",
    "持仓性质或建议超出证据", "持仓状态不符", "缺少模拟持仓", "未核实独立保护头寸",
    "历史检索结果与核查事项由程序单列", "真实市场缺少盈亏依据", "跨敏感度抵销依据不足",
    "抵销口径未核实", "风险状态不符", "综合证据不足", "与已有单项预警冲突", "当日未触发预警",
    "合约与同侧节点方向相反", "合约与同侧节点方向一致", "抵销程度无法核实", "缺少偏斜变化依据",
    "未取得文本", "缺少对应解读", "证据引用不符", "空白或重复", "解读范围与引用不符",
    "缺少已核实的持仓关联", "与已核实的持仓关联冲突", "净敏感度方向不符",
    "净敏感度主语不明确", "该范围缺少净敏感度证据", "敏感度方向比较不符",
    "该段含未参评指标或越界概括", "存在未绑定到证据的数值", "模拟损益方向不符",
    "与情景冲击不符", "承压条件与敞口不符", "持仓解读未通过事实校验", "合约自身变动方向不符",
}


def check_row(key, spec, reason):
    return {"id": key, "title": spec["标题"], "evidence": spec["依据"],
            "status": "local" if reason else "model",
            "reason": (reason if reason in _REASONS else "持仓解读未通过事实校验") if reason else ACCEPTED}


def valid_checks(reading, record):
    rows = reading.get("portfolio_checks")
    specs = references(record)
    if not specs or not isinstance(rows, list) or len(rows) != len(specs):
        return False
    for row, (key, spec) in zip(rows, specs.items()):
        if not isinstance(row, dict) or not isinstance(row.get("reason"), str):
            return False
        reason = row["reason"] if row.get("status") == "local" else None
        if row != check_row(key, spec, reason):
            return False
    adopted = any(row["status"] == "model" for row in rows)
    return (("portfolio" in reading["model_sections"]) == adopted
            and ("portfolio" in reading["fallback_sections"]) != adopted)


def block_rejection(key, spec, text, risk):
    """先核对子块的归属，通用的交易建议、数字、市场来源等限制仍由正文校验处理。"""
    if re.search(r"[\[\]【】]|(?:linked_|whole_book|spread_|scenario_|unchanged_|own_iv)", text):
        return "证据引用不符"
    p = risk["portfolio"]
    impact = p["impact"]
    if not impact["direct"]["count"] and re.search(
        r"(?:持仓|头寸|合约)(?:均|已|与预警|均已|直接|全部){0,3}(?:参与(?:了)?(?:指标|节点|曲率)|直接关联|命中节点)", text
    ):
        return "缺少已核实的持仓关联"
    facts = "，".join(clause for clause in re.split(r"[。！？；，、,;\n]", text)
                     if not re.search(r"若|假如|如果|假设|一旦|并未|没有|未曾|不会|未产生|未出现", clause))
    if (risk.get("simulation") or {}).get("scenario") == "S06" and p.get("scenario_pnl") == 0 and re.search(
        r"(?:波动率|IV).{0,5}(?:上升|下降|抬升|上涨|下跌|走高|回落)|"
        r"(?:产生|出现|造成|带来)(?:了)?(?:亏损|损失|收益)|(?:模拟|情景|组合|净)损益为[正负]", facts, re.I
    ):
        return "与情景冲击不符"
    if spec["ref"] == "own_iv":
        leg = next(t for t in p["positions"] if t.get("contract_id") == impact["overall"]["top_vega"])
        own = leg["iv_change"]
        for direction, valid in (("上升|上行|上涨|抬升", own > 0), ("下降|下行|下跌|回落", own < 0),
                                 ("持平|不变", own == 0)):
            if not valid and re.search(r"(?:合约|自身)(?:自身|的|\s)*(?:IV|隐含波动率)"
                                       r"(?:较前日|较昨日|实际|已|当日|\s)*(?:" + direction + ")", facts, re.I):
                return "合约自身变动方向不符"
    if key == "term":
        if not re.search("期限|跨期|到期|近[月端期]|远[端月期]|两端|Vega|波动率|IV", text, re.I):
            return "解读范围与引用不符"
        near, far = term_pair(impact)
        # 一个期限只匹配自己的变动。“近端上升而远端下降”中，后半句不修饰近端。
        for clause in re.split(r"[。！？；\n]", text):
            if not re.search(r"承压|不利|压力", clause):
                continue
            for move in re.finditer(
                r"([近远])[月端期](?:合约|的|隐含波动率|波动率|IV|报价|若|出现|明显|继续|进一步|\s)*"
                r"(下降|下行|走低|回落|下跌|上升|上行|走高|抬升|上涨)", clause, re.I
            ):
                group = near if move[1] == "近" else far
                down = move[2] in ("下降", "下行", "走低", "回落", "下跌")
                if down != (group["vega"] > 0):
                    return "承压条件与敞口不符"
    elif key == "impact":
        if not re.search("持仓|头寸|全仓|敞口|合约|组合|局部|区域|标的|敏感度|关联|节点|Gamma|Vega|Delta", text, re.I):
            return "解读范围与引用不符"
        if spec["ref"] == "whole_book" and re.search(r"关联持仓|命中合约|已重合", text):
            return "缺少已核实的持仓关联"
    elif not re.search("情景|冲击|波动率|IV|合约|估值|Vega|损益|标的|多头|空头|敏感度", text, re.I):
        return "解读范围与引用不符"
    return None
