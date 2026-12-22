"""工作台增量行情的只读来源。发布快照和推进可选交易日由同步任务统一处理。"""

import json
import math
import time
from contextlib import contextmanager
from datetime import date
from functools import lru_cache
from threading import Lock

import httpx

from riskapp.market import snapshots as market
from riskapp.market.coverage import CALENDAR_SOURCE, LAST, study_dir
from riskapp.market.underlying import CLOSE_SOURCE

_AK_LOCK = Lock()
_SSE = "https://query.sse.com.cn/commonQuery.do"
_FIELDS = {
    "SECURITY_ID": "合约编码", "CONTRACT_ID": "合约交易代码", "CONTRACT_SYMBOL": "合约简称",
    "DELTA_VALUE": "Delta", "THETA_VALUE": "Theta", "GAMMA_VALUE": "Gamma",
    "VEGA_VALUE": "Vega", "RHO_VALUE": "Rho", "IMPLC_VOLATLTY": "隐含波动率",
}


class PendingData(Exception):
    """交易日历、标的收盘或合约日截面暂未发布完整。"""


@contextmanager
def _ak_source():
    # AKShare 1.20 的请求超时为进程级，串行调整并恢复，避免影响后续请求。
    import akshare as ak

    with _AK_LOCK:
        previous = ak.get_timeout()
        try:
            ak.set_timeout((6, 15))
            yield ak
        finally:
            ak.set_timeout(previous)


@lru_cache(maxsize=2)
def _cached_calendar(path, stamp):
    saved = json.loads(path.read_bytes())
    days = tuple(date.fromisoformat(d) for d in saved["days"])
    if saved["source"] != CALENDAR_SOURCE or not days or tuple(sorted(set(days))) != days:
        raise ValueError("本地到期日历的来源或日期序列异常")
    return days


@lru_cache(maxsize=1)
def _extended_calendar():
    with _ak_source() as ak:
        days = tuple(ak.calendar_trade_date_hist_sina()["trade_date"])
    if tuple(sorted(set(days))) != days:
        raise ValueError("最新交易日历出现乱序或重复日期")
    return days


def _covering_calendar(end):
    # 一次补采可能涉及许多交易日，只请求一份扩展日历。跨年时若旧缓存已过期则重新请求。
    cached = _extended_calendar.cache_info().currsize
    days = _extended_calendar()
    if cached and (not days or days[-1] < end):
        _extended_calendar.cache_clear()
        days = _extended_calendar()
    if not days or days[-1] < end:
        _extended_calendar.cache_clear()
        raise PendingData("交易日历尚未覆盖待同步日期")
    return days


def _calendar(end):
    path = study_dir() / "expiry_calendar.json"
    if not path.exists():
        return _covering_calendar(end)
    days = _cached_calendar(path, path.stat().st_mtime_ns)
    if end <= days[-1]:
        return days
    fresh = _covering_calendar(end)
    # 锚定两份日历的衔接日期。不可按工作日推断跨年交易日，亦不修改研究期日历。
    if days[-1] not in fresh:
        raise ValueError("更新日历与本地交易日历无法衔接")
    return days + tuple(d for d in fresh if d > days[-1])


def trading_days(start: str, end: str) -> list[str]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        return []
    calendar = _calendar(last)
    if first < calendar[0]:
        raise ValueError("所需日期早于交易日历起点")
    return [d.isoformat() for d in calendar if first <= d <= last]


def close_prices(start: str, end: str) -> dict[str, float]:
    """保留真实日期。遇到某天无收盘价时由调用方在该交易日截断。"""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        return {}
    with _ak_source() as ak:
        frame = ak.stock_zh_a_hist_tx(symbol="sh510050", adjust="", start_date=first.strftime("%Y%m%d"),
                                      end_date=last.strftime("%Y%m%d"))
    if frame.empty:
        raise PendingData("50ETF 未复权收盘价尚未发布")
    prices = {}
    for raw_day, raw_close in frame[["date", "close"]].itertuples(index=False, name=None):
        day = date.fromisoformat(str(raw_day)[:10])
        close = market._number(raw_close)
        if not first <= day <= last or day.isoformat() in prices or close is None or close <= 0:
            raise ValueError("50ETF 日线存在日期越界、重复或无效收盘价")
        prices[day.isoformat()] = close
    return prices


def _options(day: date):
    # 与 AKShare option_risk_indicator_sse 同一上交所查询及字段，直接用 HTTPS 读取。
    params = {"isPagination": "false", "trade_date": day.strftime("%Y%m%d"),
              "sqlId": "SSE_ZQPZ_YSP_GGQQZSXT_YSHQ_QQFXZB_DATE_L", "contractSymbol": ""}
    headers = {"Referer": "https://www.sse.com.cn/assortment/options/risk/", "User-Agent": "Mozilla/5.0"}
    try:
        response = httpx.get(_SSE, params=params, headers=headers, timeout=httpx.Timeout(12, connect=5))
    except httpx.TransportError:
        time.sleep(.5)
        response = httpx.get(_SSE, params=params, headers=headers, timeout=httpx.Timeout(18, connect=6))
    records = response.raise_for_status().json()["result"]
    if not isinstance(records, list):
        raise TypeError("上交所返回的期权数据格式异常")
    return [r for r in records if str(r["CONTRACT_ID"]).strip().startswith("510050")]


@lru_cache(maxsize=4)
def _known_expiries(folder):
    """研究末日已核验过的跨年合约到期日可直接复用，与调整合约的行权价无关。"""
    result = {}
    snapshots = market.list_snapshots(as_of=LAST, source="real")
    if snapshots:
        for row in market.load_snapshot(snapshots[-1]["data_id"])["rows"]:
            if row.get("expiry") and row.get("expiry_basis"):
                result[row["expiry_month"]] = (row["expiry"], row["expiry_basis"])
    return result


def _expiry(month, calendar):
    year, number = map(int, month.split("-"))
    expiry = market._calendar_expiry(year, number, calendar)
    if expiry:
        return expiry, "sse_rule_akshare_trade_calendar"
    known = _known_expiries(market._storage()).get(month)
    if known:
        return known
    with _ak_source():
        expiry, basis = market._resolve_expiry(year, number, calendar)
        if not expiry:
            # 上游未提供有效到期日时，下次增量重试应能重新核对。
            market._provider_expiry.cache_clear()
            raise PendingData(f"{month} 期权到期日暂不可核验")
    return expiry, basis


def market_document(day: str, spot: float) -> dict:
    """只构建经同日与基本完整性校验的行情，缺失 IV 仍沿用原规则，不补零。"""
    trade_date = date.fromisoformat(day)
    if not math.isfinite(spot) or spot <= 0:
        raise ValueError("标的未复权收盘价无效")
    calendar = _calendar(trade_date)
    if trade_date not in calendar:
        raise ValueError("期权截面日期不在交易日历中")
    rows, seen, codes, expiries = [], set(), set(), {}
    for record in _options(trade_date):
        if record["TRADE_DATE"] != day:
            raise ValueError("上交所返回了其他交易日的合约")
        raw = {field: record[k] for k, field in _FIELDS.items()}
        code = str(raw["合约交易代码"]).strip()
        cid = str(raw["合约编码"]).strip()
        parsed = market.CODE.fullmatch(code)
        if not parsed or not cid.isdigit() or cid in seen or code in codes:
            raise ValueError("期权交易代码或合约编码异常")
        seen.add(cid)
        codes.add(code)
        month = f"20{parsed[2]}-{parsed[3]}"
        if month not in expiries:
            expiry, basis = _expiry(month, calendar)
            if expiry < day or expiry[:7] != month:
                raise ValueError("期权到期日与交易日期或合约月份不符")
            expiries[month] = (expiry, basis)
        row = market._normalize_row(raw, *expiries[month])
        if not row["strike"] or row["strike"] <= 0:
            raise ValueError("合约行权价无法核验")
        rows.append(row)
    # 标准合约须有四个到期月份，同月同行权价认购和认沽应配对，避免接受截断的响应。
    standard = [r for r in rows if r["version"] == "M"]
    pairs = {}
    for row in standard:
        pairs.setdefault((row["expiry_month"], row["strike"]), set()).add(row["side"])
    if len(expiries) != 4 or {m for m, _ in pairs} != set(expiries):
        raise PendingData("上交所 50ETF 期权到期月份尚未完整发布")
    if any(sides != {"C", "P"} for sides in pairs.values()):
        raise PendingData("上交所 50ETF 标准合约的认购和认沽尚未配齐")
    for field in ("iv", "delta", "gamma", "vega"):
        if all(row[field] is None for row in standard):
            raise PendingData(f"上交所 50ETF 标准合约缺少 {field} 指标")
    rows.sort(key=lambda row: row["contract_id"])
    return market.build_document(day, "real", rows, spot, CLOSE_SOURCE,
                                 "上交所期权风险指标 HTTPS（AKShare option_risk_indicator_sse 同源）")
