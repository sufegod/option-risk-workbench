"""枚举当前 AKShare 安装包公开的期权接口，核对历史合约持仓及乘数的来源。"""
import argparse
import ast
import inspect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.market.coverage import study_dir, write_json
from riskapp.market.snapshots import load_snapshot


SCOPES = {
    "option_contract_info_ctp": "快照合约主表含乘数，无历史截面参数",
    "option_current_day_sse": "上交所当日合约表含合约单位，无历史截面参数",
    "option_daily_stats_sse": "按日期与标的汇总的持仓，未分合约",
    "option_finance_board": "当前交易日期权链，月份参数为到期月份",
    "option_finance_min_sina": "近五日分钟行情，输出列丢弃持仓，无历史交易日参数",
    "option_finance_underlying_sse": "标的当日行情",
    "option_lhb_em": "按日期、标的与机构汇总排名，未分合约",
    "option_min_em": "当日分钟行情，无历史日参数",
    "option_realtime_em": "实时期权行情，无历史日参数",
    "option_risk_indicator_sse": "合约日风险原值、简称及编码，无持仓或合约单位",
    "option_sse_codes_sina": "按合约到期月份查询代码，无当日 OI 或合约乘数",
    "option_sse_daily_sina": "合约日 OHLC 和成交量，无持仓或合约单位",
    "option_sse_expire_day_sina": "到期时间，无持仓或合约单位",
    "option_sse_greeks_sina": "当期风险字段，无历史日参数或合约乘数",
    "option_sse_list_sina": "可用到期月份清单",
    "option_sse_min_sina": "当日分钟持仓，历史到期合约实测空表",
    "option_sse_realtime_sina": "实时持仓，无历史日参数或合约乘数",
    "option_sse_underlying_realtime_sina": "标的实时行情",
    "futures_comex_inventory": "COMEX 库存，因介绍提及期货期权纳入排查",
}


def scope(name):
    if name in SCOPES:
        return SCOPES[name]
    if name.startswith("index_option_"):
        return "指数及其分时序列，非逐合约数据"
    if name.startswith("option_cffex_"):
        return "中金所股指期权，非上交所 510050"
    if name.startswith(("option_hist_", "option_vol_", "option_margin", "option_fee_", "option_commodity_")):
        return "商品期权或商品交易所，非上交所 510050"
    if name.endswith("_szse"):
        return "深圳证券交易所，非上交所 510050"
    if name in {"option_premium_analysis_em", "option_risk_analysis_em", "option_value_analysis_em"}:
        return "当前行情分析，无历史日参数"
    raise ValueError(f"公开接口发生变化，需重新检查 {name}")


def enumerate_public(ak):
    public = set(dir(ak))
    root = Path(ak.__file__).parent
    found = {}
    for file in root.rglob("*.py"):
        tree = ast.parse(file.read_text(encoding="utf-8-sig"))
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef) or fn.name not in public:
                continue
            note = ast.get_docstring(fn) or ""
            if "option" in fn.name.lower() or "期权" in note:
                obj = getattr(ak, fn.name)
                found[fn.name] = {"name": fn.name, "signature": str(inspect.signature(obj)),
                                  "source": file.relative_to(root).as_posix(),
                                  "line": fn.lineno, "doc": note.splitlines()[0], "scope": scope(fn.name)}
    named = {n for n in public if "option" in n.lower() and callable(getattr(ak, n))}
    if not named <= set(found):
        raise ValueError(f"未覆盖公开期权函数 {named-set(found)}")
    return {"version": ak.__version__, "public_named": len(named), "named_or_doc": len(found),
            "functions": [found[k] for k in sorted(found)]}


def probe_multipliers(ak):
    candidates = json.loads((study_dir() / "cases.json").read_bytes())
    ids = {c["as_of"]: {r["contract_id"] for r in load_snapshot(c["data_id"])["rows"]
                        if r["multiplier"] is None} for c in candidates}
    ak.set_timeout((8, 20))
    out = {}
    for fn, params in [(ak.option_current_day_sse, {}), (ak.option_contract_info_ctp, {}),
                       (ak.option_lhb_em, {"symbol": "510050", "indicator": "期权持仓情况-认沽持仓量",
                                           "date": "20220506"})]:
        df = fn(**params)
        item = {"rows": len(df), "columns": list(df.columns), "params": params}
        if fn is ak.option_current_day_sse:
            selected = df[df["合约交易代码"].astype(str).str.startswith("510050")]
            item.update(contracts=len(selected), min_expiry=str(selected["到期日"].min()),
                        max_expiry=str(selected["到期日"].max()),
                        example=selected[["合约编码", "合约交易代码", "合约单位", "到期日"]].iloc[0].to_dict())
            available = set(selected["合约编码"].astype(str))
        elif fn is ak.option_contract_info_ctp:
            selected = df[df["标的合约ID"].astype(str).str.contains("510050", regex=False)]
            item.update(contracts=len(selected), example=selected[["交易所ID", "合约ID", "标的合约ID",
                                                                   "合约乘数", "最后交易日"]].iloc[0].to_dict())
            available = set(selected["合约ID"].astype(str))
        else:
            item["example"] = df.head(1).to_dict("records")
            out[fn.__name__] = item
            continue
        item["adjusted_case_matches"] = {day: {"requested": len(want), "found": len(available & want)}
                                         for day, want in ids.items()}
        out[fn.__name__] = item
    return json.loads(json.dumps(out, ensure_ascii=False, default=str))


if __name__ == "__main__":
    import akshare
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", help="在线探测两类合约主表及按机构排名的数据")
    args = parser.parse_args()
    archive = enumerate_public(akshare)
    write_json(study_dir() / "akshare_options.json", archive)
    print("AKShare", archive["version"], "函数名含 option", archive["public_named"],
          "加上文档命中期权", archive["named_or_doc"])
    if args.probe:
        probe = probe_multipliers(akshare)
        write_json(study_dir() / "multiplier_probe.json", probe)
        print(json.dumps(probe, ensure_ascii=False))
