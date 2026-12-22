"""构造离线分级报告和标准归档结构，供解释边界、报告导出和问答回归使用。"""
METRICS = ("iv_deviation", "rr25_change", "term_spread", "curvature", "concentration")


def report(missing=()):
    features = {
        name: (
            {"level": None, "percentile": None}
            if name in missing
            else {"level": 0, "percentile": 0.8, "baseline_count": 500, "below_count": 400}
        )
        for name in METRICS
    }
    valid = len(features) - len(missing)
    return {
        "as_of": "2025-11-03",
        "source": "real",
        "analysis": {},
        "model": "原模型",
        "triggers": [],
        "alert_level": 0 if valid else None,
        "valid_indicator_count": valid,
        "features": features,
        "calibration": {"window": 500, "rank_comparison": "<", "percentiles": [0.9, 0.95, 0.99]},
        "missing_indicators": [{"name": n, "reason": "样本不足"} for n in missing],
    }


def as_document(risk, case, reading):
    analysis = {
        "intent": "综合分析",
        "provider": "测试",
        "requested_model": "测试",
        "tokens": 0,
        "latency_ms": 0,
        "model_calls": [],
        "skills": [],
        "skill_reasons": {},
    }
    return dict(risk, reading=reading, case=case, analysis=analysis, narrative=reading["summary"])
