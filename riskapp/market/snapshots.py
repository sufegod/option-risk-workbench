"""50ETF 期权快照：AKShare 按日采集，Market 按不可变引用离线读取。"""

from riskapp import paths
import hashlib
import json
import math
import os
import re
import tempfile
from bisect import bisect_left
from calendar import WEDNESDAY
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

PROJECT = paths.ROOT
REF = re.compile(r"mkt-(real|simulated)-(\d{8})-([0-9a-f]{64})")
CODE = re.compile(r"510050([CP])(\d{2})(0[1-9]|1[0-2])([A-Z])(\d{5})")
NAME = re.compile(r"(?:XD)?50ETF[购沽]\d{1,2}月(\d+)[A-Z]?")
TERMS = "https://www.sse.com.cn/lawandrules/sselawsrules2025/option/c/c_20250611_10781552.shtml"
UNITS = {
    "iv": "年化波动率小数，0.20 表示 20%",
    "delta": "每份期权价格对每份标的价格（元）的第一阶敏感度，接口原值",
    "gamma": "每份期权 Delta 对每份标的价格（元）的敏感度，接口原值",
    "vega": "AKShare／上交所原值；接口文档未明示波动率冲击单位",
    "theta": "AKShare／上交所原值；接口文档未明示时间单位（日或年）",
    "rho": "AKShare／上交所原值；接口文档未明示利率冲击单位",
    "strike": "元/份", "spot": "元/份", "open_interest": "张", "multiplier": "份/张",
}
SIMULATED_UNITS = {
    "iv": "模拟年化波动率小数，0.20 表示 20%",
    "delta": "模拟每份期权价格对每份标的价格（元）的一阶敏感度",
    "gamma": "模拟每份期权 Delta 对每份标的价格（元）的敏感度",
    "vega": "模拟每份期权对波动率小数变动 1.0 的敏感度",
    "theta": "模拟每份期权对一天时间变动的敏感度，未指定时为空",
    "rho": "模拟每份期权对利率小数变动 1.0 的敏感度，未指定时为空",
    "strike": "元/份", "spot": "元/份", "open_interest": "张", "multiplier": "份/张",
}


def _storage() -> Path:
    return paths.data_dir() / "market"


def _bytes(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
                      allow_nan=False).encode("utf-8")


def _write_once(path: Path, data: bytes) -> None:
    """原子发布完整文件；并发写同一内容地址时复用已成功写入者。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.link(temp, path)
    except FileExistsError:
        pass
    finally:
        temp.unlink(missing_ok=True)


def save_snapshot(document: dict, *, index: bool = True) -> str:
    """将业务数据写入 var/market。相同数据生成相同引用。"""
    source = document["source"]
    as_of = date.fromisoformat(document["as_of"])
    if source not in {"real", "simulated"} or document["underlying"] != "510050":
        raise ValueError("快照来源或标的不符合 50ETF 数据约定")
    if not isinstance(document["rows"], list) or not document["rows"] or "data_id" in document:
        raise ValueError("快照需要非空合约记录，引用由存储层生成")
    for field in ("units", "quality", "provider"):
        if not document.get(field):
            raise ValueError(f"快照缺少元信息 {field}")
    raw = _bytes(document)
    digest = hashlib.sha256(raw).hexdigest()
    data_id = f"mkt-{source}-{as_of:%Y%m%d}-{digest}"
    directory = _storage()
    _write_once(directory / (data_id + ".json"), raw)
    # 工作台输入只供当前任务、回放及证据下载，不得进入真实行情日期和滚动基线。
    if not index or "workbench" in document or document.get("simulation", {}).get("version") == "SIM-DESK-V2":
        return data_id
    info = {"data_id": data_id, "source": source, "as_of": as_of.isoformat(),
            "underlying": "510050", "row_count": len(document["rows"]),
            "provider": document["provider"], "stored_at": datetime.now(timezone.utc).isoformat()}
    _write_once(directory / "index" / (data_id + ".json"), _bytes(info))
    return data_id


def load_snapshot(data_id: str) -> dict:
    match = REF.fullmatch(data_id)
    if match is None:
        raise ValueError("无效的市场快照引用")
    raw = (_storage() / (data_id + ".json")).read_bytes()
    if hashlib.sha256(raw).hexdigest() != match[3]:
        raise ValueError("市场快照哈希不匹配")
    snapshot = json.loads(raw)
    if snapshot["source"] != match[1] or snapshot["as_of"].replace("-", "") != match[2]:
        raise ValueError("快照标识与来源或日期不一致")
    return {"data_id": data_id, **snapshot}


def list_snapshots(as_of: str | None = None, source: str | None = None) -> list[dict]:
    ds = date.fromisoformat(as_of).strftime("%Y%m%d") if as_of else "*"
    if source is not None and source not in {"real", "simulated"}:
        raise ValueError("未知的市场来源")
    pattern = f"mkt-{source or '*'}-{ds}-*.json"
    items = [json.loads(p.read_bytes()) for p in (_storage() / "index").glob(pattern)]
    if source != "simulated":
        from riskapp.market.live_data import published
        items.extend(row.copy() for row in published() if not as_of or row["as_of"] == as_of)
    return sorted(items, key=lambda item: (item["as_of"], item["stored_at"], item["data_id"]))


def _number(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


@lru_cache(maxsize=1)
def trading_calendar() -> tuple[date, ...]:
    import akshare as ak

    return tuple(sorted(set(ak.calendar_trade_date_hist_sina()["trade_date"])))


def _calendar_expiry(year: int, month: int, calendar: tuple[date, ...]) -> str | None:
    first = date(year, month, 1)
    nominal = first + timedelta(days=(WEDNESDAY - first.weekday()) % 7 + 21)
    pos = bisect_left(calendar, nominal)
    if not calendar or nominal < calendar[0] or pos >= len(calendar):
        return None
    return calendar[pos].isoformat()


@lru_cache(maxsize=128)
def _provider_expiry(year: int, month: int) -> str | None:
    import akshare as ak

    df = ak.option_sse_expire_day_sina(trade_date=f"{year:04}{month:02}", symbol="50ETF")
    if df.empty:
        return None
    text = str(df.iloc[0]["到期日"])
    try:
        val = date.fromisoformat(text)
    except ValueError:
        return None
    return text if (val.year, val.month) == (year, month) else None


def _resolve_expiry(year: int, month: int, calendar: tuple[date, ...]) -> tuple[str | None, str | None]:
    expiry = _calendar_expiry(year, month, calendar)
    if expiry:
        return expiry, "sse_rule_akshare_trade_calendar"
    try:
        expiry = _provider_expiry(year, month)
    except (ValueError, KeyError, OSError, TypeError):
        expiry = None
    return expiry, "akshare_option_sse_expire_day_sina" if expiry else None


def _normalize_row(raw: dict, expiry: str | None, expiry_basis: str | None) -> dict:
    code = str(raw["合约交易代码"]).strip()
    parsed = CODE.fullmatch(code)
    if parsed is None:
        raise ValueError(f"未知 50ETF 合约交易代码格式 {code}")
    side, yy, mm, version, initial_strike = parsed.groups()
    name = str(raw["合约简称"]).strip()
    name_parts = NAME.fullmatch(name)
    # 调整合约的交易代码保留原行权价，简称反映调整后行权价。
    strike = int(initial_strike) / 1000 if version == "M" else None
    strike_basis = "standard_trading_code" if strike is not None else None
    if version != "M" and name_parts is not None and name.endswith(version):
        strike = int(name_parts[1]) / 1000
        strike_basis = "as_of_contract_name"
    raw_iv = _number(raw["隐含波动率"])
    return {
        "contract_id": str(raw["合约编码"]).strip(), "trading_code": code, "name": name,
        "side": side, "version": version, "expiry_month": f"20{yy}-{mm}",
        "expiry": expiry, "expiry_basis": expiry_basis, "strike": strike, "strike_basis": strike_basis,
        "iv_raw": raw_iv, "iv": raw_iv if raw_iv is not None and raw_iv > 0 else None,
        "delta": _number(raw["Delta"]), "gamma": _number(raw["Gamma"]),
        "vega": _number(raw["Vega"]), "theta": _number(raw["Theta"]), "rho": _number(raw["Rho"]),
        "open_interest": None, "multiplier": 10000 if version == "M" else None,
        "multiplier_basis": "sse_standard_terms_M" if version == "M" else None,
    }


def collect_real(as_of: str, *, spot: float | None = None, spot_basis: str | None = None,
                 calendar: tuple[date, ...] | None = None) -> str:
    """按日获取 AKShare 风险因子。期权字段、标的收盘及合约条款分别列出来源。"""
    import akshare as ak

    day = date.fromisoformat(as_of)
    if spot is not None and (not spot_basis or not math.isfinite(spot) or spot <= 0):
        raise ValueError("标的价格需为正值并提供来源")
    frame = ak.option_risk_indicator_sse(date=day.strftime("%Y%m%d"))
    records = frame.loc[frame["合约交易代码"].astype(str).str.startswith("510050")].to_dict("records")
    if not records or any(str(raw["交易日期"]) != as_of for raw in records):
        raise ValueError(f"{as_of} 未返回同日的 510050 合约")
    if len({str(raw["合约编码"]) for raw in records}) != len(records):
        raise ValueError(f"{as_of} 合约编码不唯一")
    if calendar is None:
        calendar = trading_calendar()
    expiry_by_month = {}
    for key in {str(raw["合约交易代码"])[7:11] for raw in records}:
        year, month = 2000 + int(key[:2]), int(key[2:])
        expiry_by_month[key] = _resolve_expiry(year, month, calendar)
    rows = [_normalize_row(raw, *expiry_by_month[str(raw["合约交易代码"])[7:11]]) for raw in records]
    rows.sort(key=lambda row: row["contract_id"])
    return save_snapshot(build_document(as_of, "real", rows, spot, spot_basis, f"AKShare {ak.__version__} option_risk_indicator_sse"))


def build_document(as_of: str, source: str, rows: list[dict], spot: float | None,
                   spot_basis: str | None, provider: str) -> dict:
    fields = ("iv", "delta", "gamma", "vega", "theta", "rho", "expiry", "strike", "open_interest", "multiplier")
    quality = {
        "missing_counts": {f: sum(row.get(f) is None for row in rows) for f in fields},
        "version_counts": dict(Counter(row["version"] for row in rows)),
        "expiry_month_counts": dict(Counter(row["expiry_month"] for row in rows)),
        "expiry_basis_counts": dict(Counter(row.get("expiry_basis") or "missing" for row in rows)),
        "iv_nonpositive_count": sum(r.get("iv_raw") is not None and r["iv_raw"] <= 0 for r in rows),
        "baseline": "当前快照仅为当日截面，滚动基线须关联此前交易日",
        "spot_missing": spot is None,
    }
    return {"as_of": as_of, "underlying": "510050", "source": source, "provider": provider,
            "spot": spot, "spot_basis": spot_basis, "terms_reference": TERMS,
            "units": SIMULATED_UNITS if source == "simulated" else UNITS,
            "rows": rows, "quality": quality}
