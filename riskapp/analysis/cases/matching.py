"""按同源、同指标和同方向匹配较早预警，合并连续交易日并选择代表事件。"""


def similar_cases(risk: dict, history: list[dict], trading_days: list[str]) -> list[dict]:
    """合并同指标同方向的连续交易日，按分位距离、最近日期、指标名选三个不同事件。"""
    source = risk.get("source")
    if source not in ("real", "simulated") or risk["alert_level"] is None or risk["alert_level"] == 0:
        return []
    positions = {day: i for i, day in enumerate(sorted(set(trading_days)))}
    groups = {}
    for item in sorted(history, key=lambda r: r["as_of"]):
        if item.get("source") != source or item["as_of"] >= risk["as_of"] or not item.get("alert_level"):
            continue
        for name in sorted(set(item["triggers"]) & set(risk["triggers"])):
            previous = item["features"][name]
            current = risk["features"][name]
            if previous["direction"] != current["direction"] or None in (previous["percentile"], current["percentile"]):
                continue
            bucket = groups.setdefault((name, current["direction"]), [])
            entry = {"as_of": item["as_of"], "data_id": item["data_id"], "indicator": name,
                     "direction": previous["direction"], "level": item["alert_level"], "value": previous["value"],
                     "location": previous.get("location"), "percentile": previous["percentile"],
                     # 经验分位相减的二进制尾差不应打破同距；本项目分位精度远低于 12 位。
                     "distance": round(abs(previous["percentile"] - current["percentile"]), 12)}
            pos = positions.get(entry["as_of"])
            if bucket and pos is not None and positions.get(bucket[-1][-1]["as_of"]) == pos-1:
                bucket[-1].append(entry)
            else:
                bucket.append([entry])
    def rank(entry):
        return (entry["distance"], -int(entry["as_of"].replace("-", "")), entry["indicator"])

    candidates = []
    for intervals in groups.values():
        for interval in intervals:
            best = min(interval, key=rank)
            candidates.append({**best, "start": interval[0]["as_of"], "end": interval[-1]["as_of"]})
    # 多个指标可指向同一段市场异常；选取证据最接近的代表项。
    chosen = []
    for entry in sorted(candidates, key=rank):
        if not any(entry["start"] <= old["end"] and old["start"] <= entry["end"] for old in chosen):
            chosen.append(entry)
        if len(chosen) == 3:
            break
    return chosen
