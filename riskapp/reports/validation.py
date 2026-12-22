"""按报告证据逐段核验模型解读的范围、数值、敏感度主语、方向及情景口径。"""
import re

from riskapp.analysis.portfolio_risk.interpretation import sign as _sign, term_pair

from .evidence import _impact, _node_relation, _rr_leg


# 数字与对象作为整体留在本地。模型可复用下列专名及原样的证据短语，禁止把同一数字移到其他指标。
_TERMS = re.compile(
    r"RR25|50ETF|25Δ|25[ ]?Delta|一阶|二阶|第一步|第二步|一侧|一项|一端|两侧|两翼|两端|两者|两项|单一|进一步|一致|一起|同一|一并|一旦|另一|一个|一部分|一段|一笔|一腿|一次|一组|一份|一般",
    re.I,
)
_UNSUPPORTED = re.compile(
    r"必然|必将|将会|预计|明日|大概率|未来将|后市将|买入建议|建议(?:立即)?(?:买入|卖出|减仓|加仓|平仓|做多|做空)|"
    r"政策|央行|新闻|利空|利好|恐慌|投资者|资金流|避险需求|市场情绪|机构|庄家|交易意图|获利了结|"
    r"导致股价|价格将|风险为零|没有风险|绝对安全|已实现|实际亏损|已亏损|人民币|元钱|[￥¥$]|"
    r"提示词|作为模型|按要求|本地程序|我(?:们|将)|原始数据如下|证据摘要|[<>{}#\x00-\x08]|https?://|"
    r"综合等级|整体评级|综合预警|正式等级|综合评级|市场评级|[无未]预警|触发了?预警|历史新高|刷新纪录|百分之|千分之|"
    r"(?:关注|警告|危险|正常)级|[零〇三四五六七八九十百千万亿]级|风险解除|风险消失|安全无虞|"
    r"无(?:任何)?风险|没有(?:任何)?风险|不存在.{0,4}风险|风险全无|肯定|必定|操作建议|立即平仓|必须(?:减仓|加仓|平仓)|[\[\(]https?|[|*\x60\\]"
)
_DIRECTION = {
    "上升": "下降",
    "下降": "上升",
    "上行": "下降",
    "下行": "上升",
    "上涨": "下降",
    "下跌": "上升",
    "抬升": "下降",
    "回落": "上升",
    "走高": "下降",
    "走低": "上升",
    "升高": "下降",
    "降低": "上升",
}
_UNRATED_TERMS = {
    "iv_deviation": r"(?:IV|隐含波动率).{0,6}(?:历史偏离|偏离历史|稳健偏离)|稳健[ ]?Z",
    "rr25_change": r"RR25|偏斜|两翼差距|风险逆转",
    "term_spread": r"利差|期限结构|倒挂|远期升水",
    "curvature": r"曲率|局部(?:凸起|凹陷|下凹|隆起)",
    "concentration": r"截面集中|市场集中度|标准合约.{0,10}集中",
}


def unsupported_scope(text, risk):
    """新旧解读共用术语与参评边界校验，不改写已归档文本。"""
    if re.search(r"降级数据|数据降级|自调张数|已自调|解读降级|教学|预算", re.sub(r"\s+", "", text)):
        return True
    if not risk.get("missing_indicators"):
        return False
    # “全部持仓”限定组合范围，不能由此放开“所有市场指标均正常”这类概括。
    text = re.sub(r"(?:全部|所有|全数|全体)\s*(?:的)?(?=(?:非零|模拟|关联)?(?:持仓|头寸|仓位|持仓合约|到期期限))"
                  r"|(?<=持仓)(?:全部|全数)(?=为|是|已匹配|落在|属于)", "", text)
    if re.search(
        r"所有|各项|全部|全数|全体|全市场|全覆盖|五项|每项|每一项|均正常|均未触发|均未达|"
        r"(?:市场|整体|总体|风险|指标).{0,8}(?:平稳|正常|稳定|安全|可控|无虞|无异常|没有异常)|"
        r"无风险|没有风险|不存在.{0,4}风险|风险已排除|排除风险|未见异常|未发现异常|无需核查|无须核查|"
        r"数据完整|证据齐全|数据齐全|缺项|缺失|未参与评级|不参与评级|不可评|无法评|等级留空",
        text,
    ):
        return True
    return any(re.search(_UNRATED_TERMS[item["name"]], text, re.IGNORECASE) for item in risk["missing_indicators"])


_GREEK = r"(?:delta|gamma|vega)"
_POLARITY = r"(?:小于零|大于零|等于零|[正负零](?!确|常|好|在|相关|担|面|责))"
_SIGN_SUFFIX = (
    r"\s*(?:的)?(?:净)?(?:敞口|暴露|敏感度|头寸|值|额)?(?:的)?(?:方向|符号)?\s*"
    rf"(?:也|仍|则|却|均|都|仍然)?(?:为|呈|偏|是|处于)?\s*(?P<sign>{_POLARITY})"
)
_GREEK_SIGN = re.compile(
    rf"(?:净\s*)?(?P<first>{_GREEK})(?:\s*[与和及、/]\s*(?:净\s*)?(?P<second>{_GREEK}))?"
    + _SIGN_SUFFIX + rf"|(?P<reverse>[正负])\s*(?:的)?净?\s*(?P<last>{_GREEK})",
    re.I,
)
_WHOLE = ("全仓", "整个组合", "全组合", "整体组合", "组合整体", "组合", "整体", "全部持仓", "所有持仓")
_SUBJECT = re.compile(
    r"(?:其中|但是?|而|且|同时|本次|当前|若|如果|即使|尽管|虽然|从|看|再看|相比之下|对应的|反观|就|在|与|和|相较于)*\s*"
    r"(?P<scope>组合(?:中|的|中的)?关联|" + "|".join(_WHOLE) + r"|直接关联|区域关联|关联|相关|重合|命中|"
    r"(?:落在|位于|处于)?(?:预警|异常|峰值)区(?:域)?(?:内)?(?:的?关联)?|[近远][月端期]|(?P<days>[1-9][0-9]{0,3})\s*天)"
    r"\s*(?:的)?(?:持仓|合约|头寸|部分|敞口)?(?:的)?\s*"
)
_IMPLICIT = re.compile(_SUBJECT.pattern + _SIGN_SUFFIX + rf"(?!\s*的?净?\s*{_GREEK})", re.I)
_UNBOUND_SIGN = re.compile(
    rf"(?:{_GREEK}|{_SUBJECT.pattern}|局部|持仓|头寸|仓位|敞口|该组|另一组|该部分|其余部分|另一端)"
    rf"[^，。；、]{{0,14}}?(?:为|方向|符号|呈|偏|是|小于|大于|等于)\s*{_POLARITY}", re.I
)
_LOCAL_SCOPE = re.compile(r"直接关联|区域关联|关联|相关(?:持仓|合约|头寸)|预警区|异常区|峰值区|区域|局部")
_BOOK_SCOPE = re.compile("|".join(_WHOLE))
_RELATION = re.compile(
    r"(?P<neg>并不是|并非|并不|不是|并未|并无|未|非|不)?(?:方向|符号)?(?:完全)?"
    r"(?P<kind>一致|相同|同向|相反|反向|相异|(?<=不)同(?=$|[，。；]))"
)


def _comparison_error(text, portfolio, impact):
    """每个比较词分别绑定本分句的敏感度。泛指局部与全仓时，Gamma、Vega 都必须支持结论。"""
    for sentence in re.split(r"[。！？；;\n]", text):
        context = ""
        for clause in re.split(r"[，,]|、(?!\s*净?\s*(?i:vega|gamma|delta))", sentence):
            start = 0
            for match in _RELATION.finditer(clause):
                subject = clause[start:match.start()]
                start = match.end()
                scope = context + clause[:match.start()]
                local = _LOCAL_SCOPE.search(scope)
                if not local or not _BOOK_SCOPE.search(scope):
                    continue
                # “近远端波动率反向变动”未比较全仓与关联持仓。
                if re.search(r"[近远][端期月]|两端|跨期", subject) and not _LOCAL_SCOPE.search(subject):
                    continue
                if not impact or not impact["complete"]:
                    return "该范围缺少净敏感度证据"
                region = re.search(r"区域|预警区|异常区|峰值区", scope)
                key = "direct" if "直接关联" in scope else "regional" if region else "overall"
                group = impact[key]
                # 峰值区名称中的 Gamma 只指区域依据，不能替代本句实际比较的 Vega。
                refs = context + subject if re.search(r"两者|二者", subject) else subject
                refs = re.sub(rf"{_GREEK}\s*(?:峰值|预警)区", "", refs, flags=re.I)
                names = set(re.findall(_GREEK, refs.lower()))
                if re.search(r"波动率(?:净额|敞口|敏感度|暴露)|净波动率", refs):
                    names.add("vega")
                if re.search(r"二阶(?:敞口|敏感度|暴露)", refs):
                    names.add("gamma")
                opposite = (match["kind"] in ("相反", "反向", "相异")) != bool(match["neg"])
                for greek in names or ("gamma", "vega"):
                    a, b = portfolio.get(greek), group.get(greek)
                    if not group.get("count") or not a or not b:
                        return "该范围缺少净敏感度证据"
                    if (a * b < 0) != opposite:
                        return "敏感度方向比较不符"
            context += clause + "，"
    return None


def _direction_group(scope, days, portfolio, impact):
    if scope in _WHOLE:
        return portfolio
    if not impact or not impact["complete"]:
        return None
    if days:
        rows = [t for t in impact["terms"] if t["days"] == int(days)]
        return rows[0] if len(rows) == 1 else None
    if scope.startswith(("近", "远")):
        terms = term_pair(impact)
        return terms[0 if scope.startswith("近") else 1] if terms else None
    key = "regional" if "区" in scope else "direct" if scope == "直接关联" else "overall"
    return impact[key] if impact[key]["count"] else None


def _check_directions(text, risk):
    """逐个核对主语和净额。跨分句仅允许并列的另一敏感度或有明示主语的省略。"""
    portfolio = risk.get("portfolio") or {}
    impact = _impact(risk)
    checked = []
    last_scope = last_greek = None
    for part in re.split(r"([。！？；，,;\n]|、(?!\s*净?\s*(?i:vega|gamma|delta)))", text):
        if not part:
            continue
        if part in "。！？；;\n":
            last_scope = last_greek = None
        lead = re.fullmatch(r"从(.+?)(?:来看|看)|就(.+?)而言", part)
        if lead:
            last_scope = _SUBJECT.fullmatch(lead[1] or lead[2])
            last_greek = None
        # 省略名称时照用显式主语和方向的完整语法。仅从紧邻的单一指标继承名称。
        if implicit := _IMPLICIT.match(part.strip()):
            if not last_greek:
                return None, "净敏感度主语不明确"
            part = part.strip()
            insert = implicit.end("scope")
            # 将省略句还原为标准表述后复用实际分组及方向校验。
            part = part[:insert] + "净" + last_greek + "为" + implicit["sign"] + part[implicit.end():]
        start = 0
        for match in _GREEK_SIGN.finditer(part):
            subject = part[start:match.start()]
            spec = _SUBJECT.fullmatch(subject.strip())
            greeks = [g.lower() for g in (match["first"], match["second"], match["last"]) if g]
            if not subject.strip() and last_scope and last_greek not in greeks:
                spec = last_scope
            if spec is None:
                return None, "净敏感度主语不明确"
            group = _direction_group(spec["scope"], spec["days"], portfolio, impact)
            direction = match["sign"] or match["reverse"]
            expected = {"小于零": "负", "大于零": "正", "等于零": "零"}.get(direction, direction)
            for greek in greeks:
                if not group or group.get(greek) is None:
                    return None, "该范围缺少净敏感度证据"
                if _sign(group[greek]) != expected:
                    return None, "净敏感度方向不符"
            last_scope, last_greek = spec, greeks[0] if len(greeks) == 1 else None
            checked.append("该期限" if spec["days"] else subject)
            checked.append(match[0])
            start = match.end()
        # 情景损益属单独校验的量，不借用前一个 Greeks 主语。
        remaining = re.sub(rf"(?:净)?损益(?:为|是)\s*{_POLARITY}", "", part[start:])
        if _UNBOUND_SIGN.search(remaining):
            return None, "净敏感度主语不明确"
        if not start and not lead and part.strip("，、, "):
            last_scope = last_greek = None
        checked.append(part[start:])
    return "".join(checked), _comparison_error(text, portfolio, impact)


def _rejection(name, value, risk, case):
    if not isinstance(value, str):
        return "解读必须为文本"
    if re.search(
        r"尚不足以|不足以判断|难以据此|仅凭.{0,16}(?:无法|不能)|不能据此|无法据此|不能排除|"
        r"可能性仍|仍需关注(?:组合)?自身|需持续关注风险|定价层面|单侧重定价|市场担忧|担忧|"
        r"情绪|风险偏好|风险厌恶|下行保护需求|建议谨慎|仅供参考|仅作参考|免责|不构成投资建议|"
        r"未受影响|不受影响|整体安全|毫无影响|市场风险上|持仓风险上|【|】", value
    ):
        return "重复题头、推测动机或未提供具体证据的泛化表述"
    if re.search(r"限额|预算|超限|提示线|教学|"
                 r"(?:风险|影响|压力)(?:程度|水平)?(?:很|相对|较|偏|可|非常)?(?:低|小|大|高|轻微|严重|控|有限)|"
                 r"对冲充分|没有风险|安全无虞", value):
        return "该段包含未经核实的判断或重复了程序已给出的结论"
    if name == "portfolio" and (impact := _impact(risk)):
        if impact["status"] in ("unlinked", "no_alert", "unknown") and re.search(
            r"(?:合约|头寸|持仓|组合)(?:均|直接|已|参与了?|明确|与.{1,10}){0,3}(?:命中|重合|关联|参与计算|受到直接影响)", value
        ):
            return "缺少已核实的持仓关联"
        if impact["status"] == "linked" and re.search(r"未发现关联|均未参与|没有关联|均无关联|未与.{0,10}重合", value):
            return "与已核实的持仓关联冲突"
    if name == "summary" and re.search(r"持仓|组合|头寸|净敞口|空头|多头|预算|损益|盈亏", value):
        return "持仓解读应放在持仓段"
    if not re.search("[一-龥]", value) or _UNSUPPORTED.search(value):
        return "含无依据的结论、来源或不支持的表述"
    if unsupported_scope(value, risk):
        return "超出本次有效指标的解释范围"
    # 允许多句、有数字的专业名词和持仓解读。可核验的数值句统一由本地绑定到同一段。
    checked, reason = _check_directions(value, risk)
    if reason:
        return reason
    clean = _TERMS.sub("", checked.replace("前一日", "前日"))
    if re.search(
        r"\d|[%％]|[零〇壹贰叁肆伍陆柒捌玖拾一二三四五六七八九十百千万亿两]+[点成倍级元张年月日]|[“”]?[A-Z_]{3,}_[A-Z_]",
        clean,
    ):
        return "存在未绑定到证据的数值"
    sim = bool(risk.get("simulation"))
    p = risk.get("portfolio") or {}
    if re.search(r"真实(?:行情|市场|交易日)|实盘|实证", value) and sim:
        return "混用市场来源"
    if not sim and re.search("模拟(?:市场|行情|情景|场景)|仿真|冲击后|假设市场", value):
        return "混用模拟与真实市场口径"
    if re.search(
        r"实盘(?:头寸|持仓|组合)|真实(?:头寸|组合|持仓)|实际持仓(?:集中|占比)|实际亏|净赚|赚取|建议.{0,3}(清仓|调仓|卖出|买入)",
        value,
    ):
        return "持仓性质或建议超出证据"
    if re.search("未导入|没有持仓|空仓", value) and p.get("positions"):
        return "持仓状态不符"
    if re.search(r"持仓|组合|头寸|盈亏|损益|净敞口|预算|空头|多头", value) and not p.get("positions"):
        return "缺少模拟持仓"
    if re.search(r"保护腿|对冲腿|保险腿|兜底", value):
        return "未核实独立保护头寸"
    if re.search(r"历史(?:事件|对照)|案例|此前事件|代表日|相似事件|上次预警|同向事件|核查事项", value):
        return "历史检索结果与核查事项由程序单列"
    if not sim and re.search(r"亏损|净损失|盈利|获利|已[经]?(?:受损|损失|产生损益)", value):
        return "真实市场缺少盈亏依据"
    for clause in re.split(r"[。！？；\n]", value):
        # 平值期限利差和同期限两翼偏斜是不同的序列，不允许串用归因。
        if re.search(
            r"(?:近远月|期限结构|利差).{0,18}(?:来自|源于|主因|由于|受|由).{0,12}(?:两翼|偏斜|认购|认沽|25Δ|RR25)",
            clause,
        ):
            return "期限利差与偏斜归因混用"
        if re.search(
            r"RR25.{0,4}(?:日变化|日变动|变化量).{0,5}(?:为|是|等于).{0,4}认购(?:端)?(?:IV|波动率|隐含波动率)?(?:减|[-－])",
            clause,
            re.I,
        ):
            return "混用偏斜水平与日变化"
        if re.search(r"两翼变动绝对值|两侧变动绝对值|偏斜变化.{0,4}等于.{0,4}认沽端变动", clause):
            return "偏斜公式口径不符"
        greeks = set(re.findall(r"delta|gamma|vega", clause.lower().replace("25delta", "")))
        if len(greeks) > 1 and re.search("抵销|抵消|相抵|冲抵|对冲掉", clause):
            return "跨敏感度抵销依据不足"
        if re.search(r"(?:抵销|抵消|冲抵|相抵).{0,5}(?:净\s*)?(?:Delta|Vega|Gamma)", clause, re.I):
            return "抵销口径未核实"
    if sim and p.get("scenario_pnl") is not None:
        pnl = p["scenario_pnl"]
        if (
            pnl <= 0
            and re.search("组合.{0,6}(?:盈利|收益为正|净收益|获利)|净盈利|净获利|净损益为正", value)
            or pnl >= 0
            and re.search("组合.{0,6}(?:亏损|损失|净亏)|净亏损|净损益为负", value)
        ):
            return "模拟损益方向不符"
    f = risk["features"]
    level = risk["alert_level"]
    if level != 0 and re.search(
        "各项.{0,8}正常|市场.{0,6}平稳|整体.{0,4}正常|无需核查|无须核查|均未达|全部正常", value
    ):
        return "风险状态不符"
    if level is None and re.search(r"均正常|无异常|全部正常|未见异常|无可核验|未发现异常|均未触发", value):
        return "综合证据不足"
    if level and re.search(r"均正常|未见异常|无异常|无风险|未发现异常|没有异常", value):
        return "与已有单项预警冲突"
    if level == 0 and re.search("已触发|达到预警|突破阈值|高危|危险|发出警告|发出预警|触发警报", value):
        return "当日未触发预警"
    rr = f["rr25_change"]
    loc = rr.get("location") or {}
    if p.get("positions") and not sim and rr.get("level"):
        sample = _rr_leg(risk)
        if sample:
            relation = _node_relation(sample, rr)
            for sentence in re.split(r"[。！？；\n]", value):
                if not re.search("合约|持仓|卖出|买入|重合|这笔|该腿|自身", sentence):
                    continue
                if relation == "反向" and re.search(
                    r"方向.{0,10}同侧|同向|方向一致|同步(?:走|抬|回|下|上)|走势一致", sentence
                ):
                    return "合约与同侧节点方向相反"
                if relation == "同向" and re.search(r"方向相反|合约.{0,15}反向", sentence):
                    return "合约与同侧节点方向一致"
    # “净额为零并不代表完全对冲”是风险提示，不能作为对冲达成的断言处理。
    claims = re.sub(
        r"(?:不代表|不意味着|不等于|不能证明|不能说明|不足以证明)(?:组合|风险|持仓)?(?:已经|已)?"
        r"(?:完全|全面|充分)(?:抵[销消]|对冲)", "", value,
    )
    if re.search(r"缺乏(?:内部)?抵销|不存在抵销|抵[销消]率|完全抵[销消]|(?:已|充分|全面|完全)对冲", claims):
        return "抵销程度无法核实"
    if not loc and re.search(r"(?:偏斜|RR25).{0,6}(上升|下行|走强|扩大|收窄|上涨|下降)", value):
        return "缺少偏斜变化依据"
    if "previous_rr25" in loc:
        prev, now = loc["previous_rr25"], loc["current_rr25"]
        if (
            not (prev >= 0 > now)
            and re.search(r"(?:偏斜|RR25).{0,6}(?:转负|由正转负)", value, re.I)
            or not (prev <= 0 < now)
            and re.search(r"(?:偏斜|RR25).{0,6}(?:转正|由负转正)", value, re.I)
        ):
            return "偏斜符号变化不符"
        if (
            abs(now) < abs(prev)
            and re.search(r"(偏斜|两翼差距|两侧差距|RR25).{0,4}(扩大|拉大|走阔)", value, re.I)
        ) or (
            abs(now) > abs(prev)
            and re.search(r"(偏斜|两翼差距|两侧差距|RR25).{0,4}(收窄|缩小|缩窄)", value, re.I)
        ):
            return "偏斜幅度变化不符"
        for word, key in (("认沽", "put_iv"), ("认购", "call_iv"), ("RR25", "rr25")):
            diff = loc[key if key != "rr25" else "current_rr25"] - loc["previous_" + key]
            denied = "抬升|上升|走高|上涨|上行" if diff > 0 else "回落|下降|下跌|下行|走低"
            if diff and re.search(
                r"(?:并非|不是|并未|没有)"
                + word
                + r"(?:端|翼|侧|的|绝对水平|隐含波动率|IV|\s)*(?:"
                + denied
                + r")",
                value,
                re.I,
            ):
                return "与两翼实测变化方向不符"
            for verb, opposite in _DIRECTION.items():
                if re.search(
                    word
                    + r"(?:期权|翼|一侧|侧|端|的|隐含波动率|波动率|IV|\s|明显|显著|大幅|小幅|快速|略有|有所){0,9}"
                    + verb,
                    value,
                    re.I,
                ):
                    if diff == 0 or (diff > 0) == (opposite == "上升"):
                        return "与两翼实测变化方向不符"
        wrong = "认购" if rr["value"] < 0 else "认沽"
        if re.search(
            wrong + r"(?:端|侧|翼)?(?:的)?(?:隐含波动率)?相对(?:认购|认沽)?(?:端|侧|翼)?(?:走强|抬升|上升)", value
        ):
            return "相对强弱方向不符"
    return None
