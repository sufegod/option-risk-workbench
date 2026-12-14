"""可重复的模拟曲面与历史基线。所有数据均标记为模拟，不参与真实市场统计。"""
import json
import math
import os
from datetime import date, timedelta
from pathlib import Path

from riskapp.market import build_document, save_snapshot
from riskapp.quant import HISTORY_DAYS


SCENARIOS = {
    "normal": "常态对照", "left": "左翼抬升", "term": "近端倒挂",
    "right": "右翼镜像", "missing": "标准合约 Gamma 缺失", "kink": "局部凸起",
    "concentrated": "Greeks 集中",
}
STRIKES = (2.55, 2.76, 2.91, 3.00, 3.09, 3.21, 3.48)
CALL_DELTAS = (.92, .75, .61, .50, .38, .25, .10)


def simulated_day(day: date, phase: float, scenario: str, *, history_ids=None):
    rows = []
    for days in (14, 30, 60, 90):
        expiry = day + timedelta(days=days)
        for side in ("C", "P"):
            for j, (strike, call_delta) in enumerate(zip(STRIKES, CALL_DELTAS)):
                delta = call_delta if side == "C" else call_delta - 1
                wave = .003 * math.sin(phase) + .002 * math.cos(.6 * phase + j)
                iv = .192 + .00026 * days + .08 * (strike - 3)**2 + wave
                iv += .0015 * math.sin(phase + days / 35 + (0.4 if side == "P" else 0))
                oi = int((140 + 20 * math.cos(j - phase)) * (1.1 if side == "C" else 1))
                if scenario in {"left", "missing"} and side == "P" and j <= 2 and days == 30:
                    iv += .12
                if scenario == "right" and side == "C" and j >= 4 and days == 30:
                    iv += .12
                if scenario == "term" and days <= 30:
                    iv += .16
                if scenario == "kink" and side == "C" and j == 3 and days == 60:
                    iv += .18
                gamma = .8 + .6*math.exp(-abs(j-3))
                vega = .65 * (.26 + .002*days + .045*math.exp(-abs(j-3)))
                if scenario == "concentrated":
                    # 保留近月 ATM 的对照敏感度，降低其它区域的敏感度，改变截面分布。
                    if not (j == 3 and days == 30):
                        gamma *= .12
                        vega *= .45
                if scenario == "missing" and side == "P" and j == 0 and days == 14:
                    gamma = None
                contract_id = f"SIM{expiry:%y%m%d}{side}{int(strike*1000):04}"
                rows.append(dict(contract_id=contract_id, trading_code=contract_id, name=contract_id,
                                 version="M", side=side, expiry=expiry.isoformat(), expiry_month=expiry.strftime("%Y-%m"),
                                 expiry_basis="simulated", strike=strike, strike_basis="simulated",
                                 delta=round(delta, 4), iv_raw=iv, iv=iv, gamma=gamma, vega=vega,
                                 theta=None, rho=None, multiplier=10000, multiplier_basis="simulated",
                                 open_interest=oi))
    doc = build_document(day.isoformat(), "simulated", rows, 3.0, "模拟固定标的价格", "确定性 50ETF 教学场景")
    doc.update(scenario=scenario, label=SCENARIOS.get(scenario, "模拟基线"), vega_iv_step=1.0,
               vega_unit="per_iv_decimal")
    doc["units"] = {**doc["units"], "vega": "模拟：IV 小数变动 1.0（100 个百分点）的每份价格变化（元）"}
    if history_ids is not None:
        target_expiry = (day + timedelta(days=30)).isoformat()
        doc["positions"] = [
            {"contract_id": row["contract_id"], "quantity": qty, "iv_shock": .01}
            for side, strike, qty in (("C", 3.0, 2), ("P", 2.76, -1))
            for row in rows if row["expiry"] == target_expiry and row["side"] == side and row["strike"] == strike
        ]
    if history_ids is not None:
        doc["history_ids"] = list(history_ids)
    return doc


def prepare_scenarios():
    as_of = date(2026, 11, 13)
    # 这是测试用观测序列，使用工作日生成确定性的先后顺序。
    days = []
    cursor = as_of - timedelta(days=1)
    while len(days) < HISTORY_DAYS:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    history_ids = []
    for i, day in enumerate(reversed(days)):
        phase_index = i - HISTORY_DAYS + 70
        event = {41: "left", 42: "left", 52: "term", 56: "left"}.get(phase_index, "baseline")
        history_ids.append(save_snapshot(simulated_day(day, .61*phase_index, event)))
    result = {}
    for key in SCENARIOS:
        result[key] = save_snapshot(simulated_day(as_of, .61*70, key, history_ids=history_ids))
    from riskapp.coverage import write_json
    path = Path(os.environ.get("RISKAPP_DATA_DIR", Path(__file__).resolve().parents[1] / "var")) / "scenarios_v4.json"
    write_json(path, result)
    return result


if __name__ == "__main__":
    for name, data_id in prepare_scenarios().items():
        print(SCENARIOS[name], data_id)
