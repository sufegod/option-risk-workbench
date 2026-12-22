"""用本地快照复演报告正文，既不创建正式任务，也不向外部发送报告。"""

import json
from pathlib import Path

from riskapp.runtime.workbench.inputs import Selection, load_snapshot, preview, real_refs
from riskapp.simulation.workspace import preview_simulation
from riskapp.reports.interpretation import assemble, prepare_reading
from riskapp.reports.archive import as_markdown


def run():
    root = Path("var/checks")
    out = next(
        p for i in range(1, 1000) if not (p := root / f"m26-report-v{i}").exists()
    )
    out.mkdir(parents=True)
    refs = real_refs()
    results = {}
    for day, pid in (
        ("2024-11-01", "P01"),
        ("2026-11-30", "P01"),
        ("2024-08-06", "P02"),
        ("2024-10-10", "P05"),
        ("2025-11-28", None),
        ("S08", "P08"),
    ):
        if day.startswith("S"):
            selection = Selection(
                market="simulated", scenario=day, strength="strong", portfolio=pid
            )
            data = preview_simulation(selection)
        else:
            data = preview(load_snapshot(refs[day]), Selection(portfolio=pid))
        r, c = data["risk"], data["case"]
        sample = day + ("_" + pid if pid else "")
        body, evidence = prepare_reading(r, c, "本地样稿", [])
        reading = assemble(r, c, body, evidence, None, "本地复演，未请求模型")
        summary = reading["summary"]
        assert summary.startswith("市场风险上，") and "【" not in summary
        assert ("\n\n持仓风险上，" in summary) == bool(pid)
        if pid:
            assert "【模拟持仓】" + pid in reading["heading"] and pid not in summary
        assert ("【模拟市场】" in reading["heading"]) == (day == "S08")
        text = "\n".join(t["text"] for t in reading["sections"])
        for phrase in (
            "仍需关注组合自身",
            "不能据此",
            "尚不足以",
            "市场担忧",
            "不代表实盘",
        ):
            assert phrase not in text + summary
        probe = {
            "market": "仅依据本次变化，尚不足以判断市场对下行风险的担忧明显加剧。",
            "watch": "检查相邻行权价的报价是否同向变化。" * 10,
            "cases": "历史案例分析不应出现在报告中。",
        }
        mixed = assemble(r, c, body, evidence, json.dumps(probe))
        assert not mixed["model_sections"] and mixed["summary"] == summary
        assert all(bad not in str(mixed) for bad in probe.values())
        assert all(key not in evidence["需要字段"] for key in ("watch", "cases"))
        assert not any(t["id"] == "cases" for t in reading["sections"])
        watch = body["watch"].splitlines()
        assert len(watch) <= 2 and all(0 < len(t) <= 20 for t in watch)
        if day == "2024-11-01":
            assert r["alert_level"] == 2 and len(c["matches"]) == 3
            assert "直接影响较小" in summary and "同时承压" in summary
            assert len(watch) == 2 and "60天25Δ认购" in watch[-1]
        elif pid == "P01":
            assert r["alert_level"] == 2
            assert all(
                t in summary
                for t in ("98.48%", "6 份", "未参与", "2027-01", "2027-03", "同时承压")
            )
            assert all(
                t in text for t in ("下降 3.67", "上升 0.16", "-97,600", "+121,900")
            )
        elif pid == "P02":
            assert all(
                t in summary
                for t in ("60 天", "16.44%", "13.59%", "600 张", "33.67%", "可能承压")
            )
            assert "16.50%" in text and "16.20%" in text
        elif pid == "P05":
            assert len(r["triggers"]) == 3 and r["alert_level"] == 3
            assert all(
                t in summary
                for t in ("去重", "6 份", "70.46%", "-524,000", "+994,000", "方向相反")
            )
            assert "40.33%" in text
        elif not pid:
            assert "0 级" in summary and "4 项" in summary
            assert "RR25" in reading["limitations"]["text"] and "RR25" not in summary
        else:
            assert (
                "113,831.75" in summary
                and "113.83%" in summary
                and "一阶模拟" in summary
            )
            assert "237,393.58" in text
        meta = {
            "intent": "复算报告措辞与证据",
            "provider": "本地复演",
            "requested_model": "未调用",
            "tokens": 0,
            "latency_ms": 0,
            "model_calls": [],
            "skills": [],
            "skill_reasons": {},
        }
        doc = dict(
            r,
            case=c,
            narrative=summary,
            reading=reading,
            analysis=meta,
            trace_id="qa-" + sample,
            evidence_ref="本地复演 " + sample,
            provider=data["snapshot"].get("provider") or "本机快照",
        )
        md = as_markdown(doc)
        assert md.split("## 一、核心风险研判\n\n")[1].split("\n\n## 二、")[0] == summary
        assert reading["heading"] in md and all(
            t["text"].replace("\n", "\n\n") in md for t in reading["sections"] if t["id"] != "watch"
        )
        assert all("- " + s in md for s in watch)
        assert all(
            word not in md for word in ("教学", "预算", "降级数据", "历史案例对照", "自调张数")
        )
        (out / (sample + ".md")).write_text(md, encoding="utf8")
        (out / (sample + ".json")).write_text(
            json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf8"
        )
        results[sample] = {
            "level": r["alert_level"],
            "source": r["source"],
            "features": r["triggers"],
            "case": c["status"],
            "reading": reading,
            "rejection": mixed["fallback_details"]["market"],
        }
        print(sample, r["alert_level"], c["status"])
    (out / "实测.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8"
    )
    print(out)


if __name__ == "__main__":
    run()
