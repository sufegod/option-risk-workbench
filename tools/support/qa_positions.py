"""问答核算用模拟持仓与提问，按次创建独立的合约明细。"""
_SHARE = "1 月和 3 月的绝对 Vega 占全仓多少？"
_HISTORY = "过去一年 RR25 和期限结构同时预警有几天？"
_JOINT = {"relation": "joint", "outputs": ["count"]}
_LEGS = [
    (10012640, "2026-12-23", 10, 2500, "P", 2.65, .211),
    (10011433, "2026-12-23", 10, 4600, "C", 3.2, .269),
    (10012870, "2027-01-27", -20, -49200, "P", 2.75, .186),
    (10012949, "2027-01-27", -20, -48400, "C", 3.2, .147),
    (10012173, "2027-03-24", 10, 62600, "P", 2.75, .218),
    (10012167, "2027-03-24", 10, 59300, "C", 3.1, .118),
]


def fixture():
    keys = ("contract_id", "expiry", "quantity", "vega", "side", "strike", "iv")
    legs = [dict(zip(keys, items, strict=True)) for items in _LEGS]
    return {"source": "real", "as_of": "2026-11-30", "analysis": {}, "data_id": "bound",
            "portfolio": {"positions": legs, "id": "P01"}}
