"""Q16。只在临时副本切换工作台，保留配置、归档和问答，在 Windows 上复核三次启动。"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
from contextlib import ExitStack, closing
from datetime import datetime
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECKS = ROOT / "var/checks"
BASE = CHECKS / "qa_baseline_v1/基线_v2.json"
OLD = CHECKS / "qa_rollback_v1/原版"
SAMPLE = CHECKS / "qa_run_v6"
CORE = {"market__get_iv_surface", "risk__assess_market", "case__search_cases", "report__save_report"}
QA = {"case__history_stats", "risk__scenario_compare"}
STAGES = ("问答启用", "退回原版", "重新启用")
# Q16 第五轮的启动入口未放进原版程序清单。仅在隔离目录复原，按当时的字节摘要验真。
LEGACY_ENTRIES = {
    "run.py": "01322adfe16bcd3500de0b773bf390f15e7099c6c61015b7b96e33bd9d53fe81",
    "run_stack.py": "ac3fd27868947c646e573462fe98ce85e3f156e984a7c98bf0b318f9bcf585cc",
}
TABLES = {
    "tasks.sqlite3": {"tasks": 2, "trace_events": 44},
    "report_qa.sqlite3": {"qa_messages": 14, "qa_seen": 14},
    "qa_audit.sqlite3": {"qa_tool_events": 9},
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def fingerprint(data):
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=False).encode())


def write_json(path, obj):
    with path.open("x", encoding="utf-8") as file:
        json.dump(obj, file, ensure_ascii=False, indent=2)


def files(root, *patterns):
    return {p.relative_to(root).as_posix(): digest(p.read_bytes())
            for pattern in patterns for p in sorted(root.glob(pattern)) if p.is_file()}


def copy_one(source, target, relative):
    src = (source / relative).resolve(strict=True)
    dst = (target / relative).resolve()
    assert src.is_relative_to(source) and dst.is_relative_to(target) and not dst.exists()
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    assert digest(src.read_bytes()) == digest(dst.read_bytes())


def stopped_db(path):
    # 样本已经停机。若有未合入主库的事务，拒绝按单文件复制或校验。
    for suffix in ("-wal", "-journal"):
        log = path.with_name(path.name + suffix)
        assert not log.exists() or not log.stat().st_size, f"须先核对 {log.name} 中的事务"
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


def data_receipt(folder):
    counts = {}
    for name, tables in TABLES.items():
        with stopped_db(folder / name) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            for table, expected in tables.items():
                counts[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                assert counts[table] == expected
    hashes = files(folder, "**/*")
    return {"记录数": counts, "文件": {k: v for k, v in hashes.items() if not k.endswith(("-shm", "-wal"))}}


def seed_reports(folder):
    for db in TABLES:
        with stopped_db(SAMPLE / db):
            copy_one(SAMPLE, folder, db)
    with stopped_db(folder / "tasks.sqlite3") as db:
        for task in db.execute("SELECT * FROM tasks"):
            assert task["status"] == "completed"
            risk = json.loads(task["result"])["risk"]
            for suffix in ("json", "md"):
                copy_one(SAMPLE, folder, Path(task["report_path"]).with_suffix("." + suffix))
            copy_one(SAMPLE, folder, f"market/{risk['data_id']}.json")
            copy_one(SAMPLE, folder, f"assessments/{risk['evidence_ref']}.json")


def prepare_tasks(folder):
    """旧样本早于防重复提交表。在副本初始化此空表，逐行核对原有记录，再冻结三阶段基准。"""
    from riskapp.runtime.records.tracing import TraceStore

    path = folder / "tasks.sqlite3"

    def original_rows(db):
        return {table: fingerprint([tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")])
                for table in TABLES[path.name]}

    with stopped_db(path) as db:
        before = original_rows(db)
    TraceStore(path)
    with stopped_db(path) as db:
        assert before == original_rows(db)
        assert not db.execute("SELECT 1 FROM web_submissions LIMIT 1").fetchone()
    return before


def prepare_legacy_entries(work):
    """只逆转入口的模块路径，旧版两个启动脚本须与冻结清单逐字节一致。"""
    for name, expected in LEGACY_ENTRIES.items():
        source = (work / name).read_text(encoding="utf8")
        source = source.replace("from riskapp.integrations.models import storage as model_store",
                                "from riskapp import model_store")
        source = source.replace("riskapp.integrations.mcp.client", "riskapp.gateway_client")
        source = source.replace("riskapp.integrations.mcp.", "riskapp.")
        if name == "run_stack.py":
            source = source.replace("\n", "\r\n")
        raw = source.encode("utf8")
        assert digest(raw) == expected, f"{name} 与 Q16 冻结版本不一致，请核对历史入口"
        with (work / "待回退" / name).open("xb") as stream:
            stream.write(raw)


def seed_config(work):
    # 只使用已校验的旧版公开模板，加入两项新授权、非默认超时及一项停用的测试登记。
    cfg = yaml.safe_load((OLD / "config/gateway.yaml").read_bytes())
    assert set(cfg["allowlist"]) == CORE
    with ExitStack() as sockets:
        ports = []
        for _ in range(7):
            sock = sockets.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
    assert min(ports) > 10000 and len(set(ports)) == 7
    for item, port in zip(cfg["services"].values(), ports[:4], strict=True):
        item["url"] = f"http://127.0.0.1:{port}/mcp"
    cfg["services"]["case"]["timeout"] = 17
    cfg["allowlist"].extend(sorted(QA))
    copy_one(OLD, work, "config/models.yaml")
    (work / "config/gateway.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf8")
    (work / "config/local").mkdir()
    write_json(work / "config/local/gateway.yaml.external.json", {
        "ext_archived": {"label": "回退测试", "url": f"http://127.0.0.1:{ports[-1]}/mcp",
                         "timeout": 3, "enabled": False, "auth": "none", "allowed": []}
    })
    return ports[:6]


def check_history(client, enabled):
    data = ROOT / "var"
    tasks = client.get("/api/tasks").raise_for_status().json()
    assert len(tasks) == 2
    result = {}
    for task in tasks:
        trace = task["trace_id"]
        path = f"/api/tasks/{trace}"
        row = client.get(path).raise_for_status().json()
        risk = row["result"]["risk"]
        assert row["status"] == "completed" and trace == risk["trace_id"]
        events = client.get(path + "/timeline").raise_for_status().json()
        assert events and all(item["trace_id"] == trace for item in events)
        snapshot = client.get("/api/snapshots/" + risk["data_id"]).raise_for_status().json()
        assert snapshot["data_id"] == risk["data_id"]
        downloads = {}
        for suffix in ("json", "md"):
            raw = client.get(path + "/report." + suffix).raise_for_status().content
            assert raw == (data / row["report_path"]).with_suffix("." + suffix).read_bytes()
            downloads[suffix] = digest(raw)
        history = client.get(f"/api/report-qa/{trace}", headers={"X-Report-QA": "local"})
        assert history.status_code == (200 if enabled else 404)
        turns = []
        if enabled:
            view = history.json()
            assert not any(view[k] for k in ("active", "unsaved", "busy", "notice"))
            turns = view["rows"]
            with stopped_db(data / "report_qa.sqlite3") as db:
                saved = db.execute("SELECT * FROM qa_messages WHERE trace_id=? ORDER BY sequence", (trace,))
                for item, source in zip(turns, saved, strict=True):
                    assert item["status"] == "answered" and item["answer"]
                    for field in ("request_id", "question", "quote", "answer", "status", "detail"):
                        assert item[field] == source[field]
                    # 接口省略空展示数组。对非空表图和执行步骤逐项比较。
                    usage = json.loads(source["usage"] or "{}")
                    for field in ("display", "steps"):
                        if usage.get(field):
                            assert item[field] == usage[field]
                        else:
                            assert field not in item
        result[trace] = {
            "快照": risk["data_id"], "规则": risk["rule_version"], "原模型": row["inputs"]["model"],
            "事件": len(events), "下载摘要": downloads, "问答读取状态码": history.status_code,
            "可读轮数": len(turns), "问答摘要": fingerprint(turns) if enabled else None,
        }
    assert sum(t["事件"] for t in result.values()) == 44
    assert sum(t["可读轮数"] for t in result.values()) == (14 if enabled else 0)
    return result


def check_web(client, enabled):
    assert client.get("/api/health").raise_for_status().json()["status"] == "ok"
    assert not client.get("/api/models").raise_for_status().json()
    page = client.get("/").raise_for_status().text
    for token in ('id="qa-toggle"', "/static/qa/report_qa.js", "/static/qa/report_qa.css"):
        assert (token in page) == enabled
    assert client.get("/static/qa/report_qa.js").status_code == (200 if enabled else 404)
    skills = sorted(item["id"] for item in client.get("/api/skills").raise_for_status().json())
    assert skills == ["case_review", "comprehensive", "greeks", "portfolio", "report", "surface"]
    formal = {item["name"] for item in client.get("/api/gateway/tools").raise_for_status().json()}
    assert formal == CORE
    services = client.get("/api/gateway/status").raise_for_status().json()["services"]
    available = {tool["name"] for svc in services for tool in svc["tools"] if tool["available"]}
    assert available == (CORE | QA if enabled else CORE)
    assert next(svc for svc in services if svc["name"] == "case")["timeout"] == 17
    assert next(svc for svc in services if svc["name"] == "ext_archived")["status"] == "disabled"
    selection = {"market": "simulated", "scenario": "S02", "portfolio": "P02", "strength": "strong"}
    trial = client.post("/api/desk/preview", json=selection).raise_for_status().json()["risk"]
    pnl = round(trial["portfolio"]["scenario_pnl"], 2)
    assert trial["alert_level"] == 3 and pnl == -285583.50
    return {
        "问答入口": enabled, "正式技能": skills, "正式工具": sorted(formal), "可用工具": sorted(available),
        "Case超时秒": 17, "外部测试登记": "停用", "本地试算": selection | {"等级": 3, "模拟损益元": pnl},
        "历史任务": check_history(client, enabled),
    }


def child(stage, ports):
    assert ROOT == Path.cwd() == Path(os.environ["Q16_WORK"])
    assert ROOT.name.startswith("副本_") and re.fullmatch("qa_rollback_v[0-9]+", ROOT.parent.name)
    assert not (ROOT / ".env").exists() and not (ROOT / ".git").exists()
    assert len(ports) == 6 and min(ports) > 10000
    enabled = stage != STAGES[1]
    if enabled:
        from riskapp.integrations.models import storage as model_store
        from riskapp.integrations.models import client as models
        from riskapp.integrations.mcp.client import discover
        from riskapp.runtime.launcher.stack import DesktopStack
    else:
        # 此子进程只安装了通过摘要核验的旧版，旧配置必须由当时的代码实际读取。
        assert files(ROOT, *LEGACY_ENTRIES) == LEGACY_ENTRIES
        model_store = import_module("riskapp.model_store")
        DesktopStack = import_module("riskapp.launcher_stack").DesktopStack
    from tools.regression.check_m22 import listeners, wait

    assert model_store.directory().resolve() == ROOT / "config/local"
    if stage == STAGES[0]:
        assert not model_store.active()
        account = model_store.Account(name="回退演练", kind="gemini", enabled=False, models=[])
        with models.model_update():
            model_store.save(model_store.Snapshot(model_store.State(accounts={"gemini": account}), {}))
    account = model_store.read().state.accounts["gemini"]
    assert account.name == "回退演练" and not account.enabled and not account.key_version
    config_before = files(ROOT, "config/**/*")
    states = {}
    assert not any(listeners(ports))
    stack = DesktopStack("config/gateway.yaml", ports[4], ports[5], states.__setitem__, threading.Event())
    try:
        stack.start()
        pids = listeners(ports)
        assert stack.job and not stack.external and all(pids) and len(set(pids)) == 6
        with httpx.Client(base_url=f"http://127.0.0.1:{ports[5]}", timeout=45, trust_env=False) as client:
            report = check_web(client, enabled)
        qa_url = f"http://127.0.0.1:{ports[4]}/qa/mcp"
        headers = {"Authorization": "Bearer " + stack.env["GATEWAY_API_KEY"]}
        if enabled:
            published = {item.name for item in asyncio.run(discover(qa_url, headers=headers))}
            assert published == QA
            report["问答MCP"] = sorted(published)
        else:
            assert httpx.get(qa_url, headers=headers, trust_env=False).status_code == 404
            report["问答MCP"] = "HTTP 404"
        stack.inspect(first=True)
        assert stack.expected == CORE and listeners(ports) == pids
    finally:
        stack.close()
        wait(lambda: not any(listeners(ports)), 10)
    assert config_before == files(ROOT, "config/**/*")
    write_json(ROOT / (stage + ".json"), {
        "进程": pids, "启动状态": states, "六端口已释放": True, "配置摘要": config_before, **report,
    })


def exercise(work, current, baseline, out):
    templates = {"run.py", "run_stack.py", "pyproject.toml", "tools/regression/check_m22.py",
                 "tools/validation/check_qa_rollback.py", "examples/contract.json"}
    for name in templates | current.keys():
        copy_one(ROOT, work, name)
    for name in baseline:
        if not name.startswith("config/"):
            copy_one(OLD, work / "待回退", name)
    prepare_legacy_entries(work)
    ports = seed_config(work)
    seed_reports(work / "var")
    original = data_receipt(work / "var")
    rows = prepare_tasks(work / "var")
    state = data_receipt(work / "var")
    assert state["记录数"] == original["记录数"]
    changes = {k for k in original["文件"].keys() | state["文件"].keys()
               if original["文件"].get(k) != state["文件"].get(k)}
    assert changes <= {"tasks.sqlite3"}
    write_json(out / "旧样本初始化.json", {"原样本": original, "原表逐行摘要": rows,
                                           "初始化变动": sorted(changes), "新增提交记录": 0})
    write_json(out / "初始数据.json", state)
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "WINDIR", "SYSTEMROOT", "USERPROFILE", "TEMP", "TMP", "COMSPEC", "LOCALAPPDATA", "APPDATA"
    }}
    env.update(Q16_WORK=str(work), RISKAPP_DATA_DIR=str(work / "var"), RISK_DB_PATH=str(work / "var/tasks.sqlite3"),
               PYTHONDONTWRITEBYTECODE="1", OPENAI_AGENTS_DISABLE_TRACING="1", RISKAPP_MARKET_SYNC="0")
    results = []
    for index, stage in enumerate(STAGES):
        if index:
            source, backup = ("待回退", "保留问答") if index == 1 else ("保留问答", "保留原版")
            (work / backup).mkdir()
            for folder in ("riskapp", "skills", *LEGACY_ENTRIES):
                live, replacement, saved = work / folder, work / source / folder, work / backup / folder
                for path in (live, replacement, saved):
                    assert path.resolve() == path and path.is_relative_to(work)
                live.rename(saved)
                replacement.rename(live)
        installed = files(work, "riskapp/**/*", "skills/**/*")
        expected = current if index != 1 else {k: v for k, v in baseline.items() if not k.startswith("config/")}
        assert installed == expected
        assert files(work, *LEGACY_ENTRIES) == (LEGACY_ENTRIES if index == 1 else files(ROOT, *LEGACY_ENTRIES))
        print(f"{stage}，核对 {len(installed)} 个程序文件并启动独立服务", flush=True)
        check = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "tools.validation.check_qa_rollback", stage, *map(str, ports)],
            cwd=work, env=env, timeout=240, check=False, creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf8", errors="replace",
        )
        if check.returncode:
            print(check.stdout, file=sys.stderr)
            check.check_returncode()
        result = json.loads((work / (stage + ".json")).read_bytes())
        snapshot = data_receipt(work / "var")
        write_json(out / (stage + ".json"), result | {"数据校验": snapshot, "程序摘要": fingerprint(installed)})
        assert snapshot == state, f"{stage}后数据发生变化"
        if results:
            assert result["配置摘要"] == results[0]["配置摘要"]
        results.append(result)
    assert results[0]["历史任务"] == results[2]["历史任务"]
    return ports


def main():
    baseline = json.loads(BASE.read_bytes())
    assert digest(BASE.read_bytes()) == "58899ecb50542c105a13e9a5c9998e72368a26efd9766a599302e41d6cbaa3a4"
    assert files(OLD, "**/*") == baseline
    out = next(p for i in range(2, 1000) if not (p := CHECKS / f"qa_rollback_v{i}").exists())
    assert out.resolve() == out and out.is_relative_to(ROOT)
    out.mkdir()
    patterns = ("riskapp/**/*.py", "riskapp/static/**/*.js", "riskapp/static/**/*.css", "riskapp/static/**/*.html",
                "skills/*/*/SKILL.md")
    current = files(ROOT, *patterns)
    write_json(out / "本轮版本.json", {
        "时间": datetime.now().astimezone().isoformat(), "基线校验数": len(baseline),
        "历史样本": SAMPLE.relative_to(ROOT).as_posix(), "问答版": current,
        "原版启动入口": LEGACY_ENTRIES,
        "启动与测试程序": files(ROOT, "run.py", "run_stack.py", "pyproject.toml", "tools/regression/check_m22.py",
                            "tools/validation/check_qa_rollback.py"),
    })
    print(out, flush=True)
    with TemporaryDirectory(prefix="副本_", dir=out) as tmp:
        ports = exercise(Path(tmp), current, baseline, out)
    write_json(out / "结果.json", {
        "阶段": STAGES, "隔离端口": ports, "原版清单逐项一致": len(baseline),
        "配置和数据摘要三次一致": True, "启用前后问答回放一致": True, "任务及问答计数": TABLES,
        "测试期间源码未变": files(ROOT, *patterns) == current,
    })
    print("回退与重新启用完成。配置、归档、问答和审计一致。")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("验收脚本必须启用断言。")
    if len(sys.argv) == 1:
        main()
    elif len(sys.argv) == 8 and sys.argv[1] in STAGES:
        child(sys.argv[1], list(map(int, sys.argv[2:])))
    else:
        raise SystemExit("请在项目目录运行 python -B -X utf8 -m tools.validation.check_qa_rollback")
