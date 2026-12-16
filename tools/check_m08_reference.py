"""只读复核模拟回归基准。独立列举冲击、教学 Vega 和预设张数，不调用被测量化或评估函数。"""
import json
import math
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

BASELINE = Path(__file__).resolve().parents[1] / "config" / "模拟回归基准_v2.json"
# 固定合约的到期日简码与相对期限。
DAYS = {"261127": 14, "261213": 30, "270112": 60, "270211": 90}
STRIKES = [2550, 2760, 2910, 3000, 3090, 3210, 3480]


def pnl(case, positions):
    total = Decimal(0)
    for cid, qty in positions:
        days = DAYS[cid[3:9]]
        strike = int(cid[10:])
        put = cid[9] == "P"
        shock = Decimal(0)
        if case in ("S04", "S08") and days < 60:
            shock += Decimal("0.16")
        if days == 30 and put and strike < 3000:
            shock += Decimal({"S02-light": "0.00265", "S02-medium": "0.00278",
                              "S02-strong": "0.12", "S08": "0.12", "S09": "0.12"}.get(case, "0"))
        if case == "S03" and days == 30 and not put and strike > 3000:
            shock += Decimal("0.12")
        if case == "S05" and days == 60 and not put and strike == 3000:
            shock += Decimal("0.18")
        if case == "S07":
            shock += Decimal("0.06")
        # S06 只改变 Greeks 分布，所有局部冲击均为 0。
        gap = abs(STRIKES.index(strike) - 3)
        vega = Decimal("0.169") + Decimal("0.0013") * days + Decimal("0.02925") * Decimal(str(math.exp(-gap)))
        total += qty * 10000 * vega * shock
    return float(total.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))


if __name__ == "__main__":
    data = json.loads(BASELINE.read_bytes())
    for case, expected in data["markets"].items():
        assert [pnl(case, legs) for legs in data["portfolios"].values()] == expected["pnl_yuan"], case
    print("独立十进制计算核对通过，共", len(data["portfolios"]) * len(data["markets"]), "组。")
