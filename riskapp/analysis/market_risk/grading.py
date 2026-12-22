"""逐项确定预警等级及缺项说明，汇总本日可评级指标的最高等级和并列触发项。"""
from .baseline import (
    IV_WINDOW, MIN_OBS, WINDOW, _consecutive, _iv_deviation, _rank_details, _term_and_rr,
)


LEVEL_CUTS = (0.90, 0.95, 0.99)
FEATURES = ("iv_deviation", "rr25_change", "term_spread", "curvature", "concentration")
UNIT = {"iv_deviation": "稳健标准差", "rr25_change": "IV 小数",
        "term_spread": "IV 小数", "curvature": "IV 小数", "concentration": "比例"}


_CONCENTRATION_ISSUES = {
    "invalid_spot": "标的价格缺失或无效", "invalid_gamma": "标准合约 Gamma 缺失或无效",
    "invalid_vega": "标准合约 Vega 缺失或无效", "invalid_strike": "标准合约行权价缺失或无效",
    "invalid_expiry": "标准合约到期日缺失或无效", "unknown_version": "合约版本不明",
    "missing_or_duplicate_id": "合约编号缺失或重复", "no_usable_standard": "没有可用标准合约",
    "zero_gamma_total": "绝对 Gamma 总和为零", "zero_vega_total": "绝对 Vega 总和为零",
}


def _missing_indicator(name, item, day, past):
    """只有未定级的指标退出综合评级。保留缺失环节和依据，供报告末尾按需引用。"""
    def gap(code, reason, details=()):
        return {"name": name, "code": code, "reason": reason, "details": list(details)}

    if day["data_id"] is None and not day["grid"] and not day.get("grid_gaps"):
        return gap("missing_snapshot", "当日没有可用行情快照。")
    if item["value"] is not None:
        if len(past) < WINDOW:
            return gap("incomplete_window", f"历史窗口仅有 {len(past)} 个交易日，未满 {WINDOW} 日。")
        return gap("insufficient_baseline",
                   f"此前 {WINDOW} 个交易日仅有 {item['baseline_count']} 个有效观测，少于 {MIN_OBS} 个。")
    if name == "rr25_change":
        details, parts = [], []
        prev = past[-1] if past and _consecutive(past[-1], day) else None
        for label, obs in (("当日", day), ("上一交易日", prev)):
            if obs is not None and obs["rr"] is not None:
                continue
            issues = [] if obs is None else [v for (term, node), v in obs["grid_gaps"].items()
                                             if term == 30 and node in ("put25", "call25")]
            if not issues:
                issues = [{"code": "missing_snapshot", "reason": "缺少相邻交易日行情。"}]
            stamp = obs["as_of"] if obs else day.get("previous_trading_day")
            causes = "".join(dict.fromkeys(i["reason"] for i in issues))
            parts.append(label + (f"（{stamp}）" if stamp else "") + "，" + causes)
            details.extend({"as_of": stamp, **issue} for issue in issues)
        if (len(details) == 2 and len(parts) == 2 and all(i["code"] == "delta_span" for i in details)
                and details[0]["node"] == details[1]["node"]):
            current, prior = details
            side = "认购" if current["node"] == "call25" else "认沽"
            parts = [f"当日和上一交易日（{prior['as_of']}）估算 25Δ {side}期权 IV 所需的 Delta 跨度"
                     f"分别为 {current['span']:g} 和 {prior['span']:g}，均超过上限 {current['limit']:g}。"]
        suffix = ("当日 RR25 水平可计算，但无法计算日变化。" if day["rr"] is not None
                  else "无法计算 30 天 RR25 日变化。")
        return gap(details[0]["code"], "".join(parts) + suffix, details)
    if name == "term_spread":
        issues = [v for (_, node), v in day["grid_gaps"].items() if node == "atm"]
        return gap(issues[0]["code"], "".join(dict.fromkeys(i["reason"] for i in issues))
                   + "无法计算 30 天与 60 天平值 IV 利差。", issues)
    if name == "iv_deviation":
        issues = item["excluded_nodes"]
        causes = "".join(dict.fromkeys(i["reason"] for i in issues))
        return gap("no_valid_iv_nodes", f"无可用的标准化 IV 节点。{causes}", issues)
    if name == "concentration":
        issues = item["coverage"]["issues"]
        return gap("invalid_concentration", "，".join(_CONCENTRATION_ISSUES[k] for k in issues) + "。",
                   ({"code": k, "count": n} for k, n in issues.items()))
    return gap("missing_neighbors", "同一到期日和购沽方向下，缺少连续三个具有有效 IV 的相邻行权价。")


def _score(day, past, earlier):
    past, earlier = past[-WINDOW:], earlier[-WINDOW:]
    if len(past) != len(earlier):
        raise ValueError("历史截面与指标时间轴长度不一致")
    term, rr = _term_and_rr(day, past[-1] if past else None)
    features = {"iv_deviation": _iv_deviation(day, past), "rr25_change": rr,
                "term_spread": term, "curvature": dict(day["curvature"]),
                "concentration": dict(day["concentration"])}
    flags = ["incomplete_500_day_window"] if len(earlier) < WINDOW else []
    for name, item in features.items():
        history_values = [e["features"][name]["value"] for e in earlier]
        rank, count, below = _rank_details(item["value"], history_values,
                                           magnitude=name in {"iv_deviation", "rr25_change"})
        if name == "term_spread" and item["value"] is not None:
            # 主值为短减长；倒挂看上尾，斜率突变看同一序列单日变化的双尾。
            rank = (rank if item["value"] > 0 else 0.0) if rank is not None else None
            if item["value"] <= 0:
                below = None  # 非倒挂按规则计零，不存在用于定级的严格低于日数。
            change_rank, change_count, change_below = _rank_details(
                term["change"], [e["features"][name]["change"] for e in earlier], magnitude=True)
            term["inversion_below_count"] = below
            term["change_below_count"] = change_below
            term["inversion_percentile"], term["change_percentile"] = rank, change_rank
            term["inversion_baseline_count"] = count
            term["change_baseline_count"] = change_count
            term["ranking_basis"] = "spread" if rank is not None else None
            if change_rank is not None and (rank is None or change_rank > rank):
                rank, count, below = change_rank, change_count, change_below
                term["ranking_basis"] = "change"
                term["direction"] = "slope_rise" if term["change"] > 0 else "slope_fall"
        item.update(unit=UNIT[name], percentile=rank, baseline_count=count, below_count=below)
        item["level"] = sum(rank >= cut for cut in LEVEL_CUTS) if rank is not None else None
        if item["value"] is None or rank is None:
            flags.append(("missing_" if item["value"] is None else "insufficient_baseline_") + name)
    valid = [item["level"] for item in features.values() if item["level"] is not None]
    level = max(valid, default=None)
    triggers = [k for k, v in features.items() if level and v["level"] == level]
    missing = [_missing_indicator(k, v, day, past) for k, v in features.items() if v["level"] is None]
    return {"as_of": day["as_of"], "data_id": day["data_id"], "source": day["source"],
            "alert_level": level, "features": features, "triggers": triggers, "quality_flags": flags,
            "valid_indicator_count": len(valid), "missing_indicators": missing,
            "baseline": {"start": past[0]["as_of"] if past else None,
                         "end": past[-1]["as_of"] if past else None, "count": len(past),
                         "iv_start": past[-IV_WINDOW:][0]["as_of"] if past else None,
                         "iv_count": min(len(past), IV_WINDOW)}}
