"""采集并离线读取上交所 50ETF 未复权收盘价。"""
from riskapp import paths
import csv
import math
import os
import tempfile
from datetime import date
from functools import lru_cache
from pathlib import Path

CLOSE_FILE = paths.ROOT / "var" / "market" / "510050_close.csv"
CLOSE_SOURCE = "AKShare stock_zh_a_hist_tx，sh510050 日线，不复权"


@lru_cache(maxsize=1)
def _load_prices(filename: Path, mtime_ns: int) -> dict[str, float]:
    with filename.open(encoding="utf-8", newline="") as f:
        return {r["date"]: float(r["close"]) for r in csv.DictReader(f)}


def underlying_close(as_of: str) -> float | None:
    """只读取本地数据。缺少该日时保留空值。"""
    from riskapp.market.coverage import LAST
    if as_of > LAST:
        from riskapp.market.live_data import published
        return next((r["spot"] for r in published() if r["as_of"] == as_of), None)
    try:
        stamp = CLOSE_FILE.stat().st_mtime_ns
    except FileNotFoundError:
        return None
    return _load_prices(CLOSE_FILE, stamp).get(as_of)


def collect(*, first=date(2022, 1, 1), last=date(2026, 11, 30), output=CLOSE_FILE) -> int:
    import akshare as ak

    frame = ak.stock_zh_a_hist_tx(symbol="sh510050", adjust="",
                                  start_date=first.strftime("%Y%m%d"), end_date=last.strftime("%Y%m%d"))
    prices = {}
    for raw_day, raw_value in frame[["date", "close"]].itertuples(index=False, name=None):
        day = date.fromisoformat(str(raw_day)[:10])
        price = float(raw_value)
        if not (first <= day <= last and math.isfinite(price) and price > 0):
            raise ValueError(f"{day} 的未复权价格或日期异常")
        if day in prices:
            raise ValueError(f"{day} 存在重复行情")
        prices[day] = price
    if not prices:
        raise ValueError("AKShare 返回空序列")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, mode="w", encoding="utf-8",
                                     newline="", delete=False) as temp:
        writer = csv.writer(temp)
        writer.writerow(["date", "close"])
        writer.writerows(sorted(prices.items()))
    try:
        os.replace(temp.name, output)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return len(prices)


if __name__ == "__main__":
    print(f"{CLOSE_SOURCE}，保存 {collect()} 个交易日")
