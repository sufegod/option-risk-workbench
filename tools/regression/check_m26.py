"""检查独立模拟行情、全部持仓预设与未导入状态的报告，输出在本地隔离目录。"""

from pathlib import Path
import collections
import json
from riskapp.simulation.workspace import strengths, preview_simulation
from riskapp.runtime.workbench.inputs import Selection
from riskapp.reports.interpretation import assemble, prepare_reading, watch_items
from riskapp.reports.archive import as_markdown
from tools.support.report_samples import as_document
from riskapp.simulation.positions import _budget


def run():
    rows = []
    for n in range(1, 9):
        s = f"S{n:02d}"
        for v in strengths(s):
            levels = set()
            for k in range(9):
                pid = f"P{k:02d}" if k else None
                data = preview_simulation(
                    Selection(market="simulated", scenario=s, strength=v, portfolio=pid)
                )
                r = data["risk"]
                c = data["case"]
                p = r.get("portfolio") or {}
                r.update(provider="模拟数据", trace_id="隔离复核", evidence_ref="样例")
                body, evidence = prepare_reading(r, c, "", [])
                a = assemble(
                    r,
                    c,
                    body,
                    evidence,
                    json.dumps(
                        {"watch": "测试越界" * 100, "cases": "上次预警历史对照。"}
                    ),
                )
                doc = as_document(r, c, a)
                md = as_markdown(doc)
                assert a["version"] == "reading-v2" and "cases" not in [
                    t["id"] for t in a["sections"]
                ]
                w = watch_items(r)
                assert 0 <= len(w) <= 2 and all(
                    0 < len(t) <= 20 and "- " + t in md for t in w
                )
                assert ("重点核查事项" in md) == bool(w) and (
                    "持仓风险上，" in md
                ) == bool(pid)
                assert not any(
                    word in md
                    for word in [
                        "预算",
                        "自调张数",
                        "教学",
                        "历史案例对照",
                        "解读降级",
                        "【降级数据】",
                        "测试越界",
                        "上次预警历史对照",
                    ]
                )
                if pid:
                    item = p["limit_display"]
                    assert item["usage"] in a["summary"] and item["status"] in md
                else:
                    assert "限额" not in md
                levels.add(r["alert_level"])
                rows.append(
                    dict(
                        场景=s,
                        强度=v,
                        持仓=pid,
                        市场评级=r["alert_level"],
                        限额=p.get("limit_display"),
                        核查=w,
                    )
                )
            assert len(levels) == 1
    summary = dict(
        组合数=len(rows),
        单项最长=max(len(item) for row in rows for item in row["核查"]),
        条数=dict(collections.Counter(len(x["核查"]) for x in rows)),
        状态=dict(
            collections.Counter((x["限额"] or {}).get("status", "无持仓") for x in rows)
        ),
    )
    summary["临界值"] = {
        str(n): _budget(-n)["limit_display"]
        for n in (0, 79999.99, 80000, 99999.99, 99999.995, 100000, 100000.01)
    }
    print(summary)

    root = Path("var/checks")
    root.mkdir(parents=True, exist_ok=True)
    out = next(
        f
        for n in range(1, 1000)
        if not (f := root / f"M26_M27_情景组合_v{n}.json").exists()
    )
    with out.open("x", encoding="utf8") as f:
        json.dump({"结果": summary, "样本": rows}, f, ensure_ascii=False, indent=2)
    print(out)


if __name__ == "__main__":
    run()
