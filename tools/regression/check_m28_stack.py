"""在独立目录、随机端口核对四个托管进程与网关接入、授权的解耦。"""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from tools.regression.check_m22 import CONFIG, ROOT, listeners, sandbox, wait


def _request(view):
    rows = {}
    for s in view["services"]:
        item = dict(
            enabled=s["enabled"],
            timeout=s["timeout"],
            allowed=[t["name"] for t in s["tools"] if t["allowed"]],
        )
        if s["external"]:
            item.update(url=s["url"], label=s["label"], auth=s["auth"])
        rows[s["name"]] = item
    return {"revision": view["revision"], "services": rows}


def _verify(ports):
    from riskapp.runtime.launcher.stack import DesktopStack
    from riskapp.agent.skill_loader import TOOL_DETAILS, CASE, RISK
    from run_stack import LocalStack

    # 预置不可达的独立服务，使用本机无监听端口，测试重启时不依赖外部进程。
    with socket.socket() as offline:
        offline.bind(("127.0.0.1", 0))
        ext = f"http://127.0.0.1:{offline.getsockname()[1]}/mcp"
        path = Path(CONFIG).parent / "local" / "gateway.yaml.external.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "ext_offline": {
                        "label": "外部离线夹具",
                        "url": ext,
                        "timeout": 2.0,
                        "enabled": True,
                        "auth": "none",
                        "allowed": ["ext_offline__example"],
                    }
                }
            ),
            encoding="utf8",
        )
        log = []
        api = "http://127.0.0.1:" + str(ports[5]) + "/api/gateway/"
        with httpx.Client(
            base_url=api,
            trust_env=False,
            timeout=20,
            headers={"X-Workbench-Action": "manage", "Connection": "close"},
        ) as client:

            def view():
                return client.get("status").raise_for_status().json()

            def save(body):
                return client.put("config", json=body).raise_for_status().json()

            def verify(stage, target):
                stack.inspect(first=True)
                current = view()
                ids = listeners(ports)
                assert ids == before and len(set(ids)) == 6 and all(ids)
                rows = {s["name"]: s["status"] for s in current["services"]}
                assert rows["ext_offline"] == "unavailable"
                assert all(
                    s["name"] != "ext_offline"
                    for s in client.get("status?builtin=1")
                    .raise_for_status()
                    .json()["services"]
                )
                names = {
                    t["name"] for t in client.get("tools").raise_for_status().json()
                }
                assert stack.expected == names == target
                assert sorted(
                    LocalStack(CONFIG, ports[4], ports[5]).service_ports().values()
                ) == sorted(ports[:4])
                log.append(
                    dict(
                        阶段=stage,
                        监听进程=ids,
                        服务=rows,
                        业务工具=sorted(names),
                        启动器=dict(notices),
                    )
                )
                print(stage, len(names), rows, flush=True)

            for cycle in range(3):
                notices = {}
                stack = DesktopStack(
                    CONFIG, ports[4], ports[5], notices.__setitem__, threading.Event()
                )
                stack.start()
                try:
                    before = listeners(ports)
                    if cycle == 0:
                        verify("首次启动", set(TOOL_DETAILS))
                        ch = _request(view())
                        ch["services"]["case"]["enabled"] = False
                        ch["services"]["risk"]["allowed"] = []
                        saved = save(ch)
                        revision = saved["revision"]
                        verify(
                            "停用 Case 并撤销 Risk 授权",
                            set(TOOL_DETAILS) - {CASE, RISK},
                        )
                    elif cycle == 1:
                        assert revision == view()["revision"]
                        verify("重启后保留配置", set(TOOL_DETAILS) - {CASE, RISK})
                        assert (
                            notices["case"] == "未接入" and notices["risk"] == "未授权"
                        )
                        ch = _request(view())
                        assert ch["services"]["case"]["allowed"] == [CASE]
                        ch["services"]["case"]["enabled"] = True
                        ch["services"]["risk"]["allowed"] = [RISK]
                        save(ch)
                        verify("不重启恢复四项业务", set(TOOL_DETAILS))
                        ch = _request(view())
                        for key in ("market", "risk", "case", "report"):
                            ch["services"][key]["enabled"] = False
                        revision = save(ch)["revision"]
                        verify("内置全部停用", set())
                    else:
                        assert revision == view()["revision"]
                        verify("内置全部停用后重启", set())
                        ch = _request(view())
                        for key in ("market", "risk", "case", "report"):
                            ch["services"][key]["enabled"] = True
                        save(ch)
                        verify("再次接入", set(TOOL_DETAILS))
                finally:
                    stack.close()
                wait(lambda: not any(listeners(ports)), 10)
        return log


def run():
    with TemporaryDirectory() as folder:
        work = Path(folder)
        ports, hashes = sandbox(work)
        shutil.copyfile(__file__, work / "tools/regression/check_m28_stack.py")
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.endswith(("_KEY", "_TOKEN", "_PROXY"))
            and not k.startswith(("RISK", "GATEWAY_", "OPENAI_", "PYTHONPATH"))
        }
        env.update(PYTHONDONTWRITEBYTECODE="1", OPENAI_AGENTS_DISABLE_TRACING="1")
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-m",
                "tools.regression.check_m28_stack",
                *map(str, ports),
            ],
            env=env,
            cwd=work,
            check=True,
            timeout=240,
        )
        result = json.loads((work / "check.json").read_text("utf8"))
        assert not any(listeners(ports))
        checks = ROOT / "var/checks"
        checks.mkdir(exist_ok=True, parents=True)
        target = next(
            f
            for i in range(1, 1000)
            if not (f := checks / f"M28_启动与接入_v{i}.json").exists()
        )
        with target.open("x", encoding="utf8") as f:
            json.dump(
                dict(检查=result, 释放隔离端口=True, 版本=hashes),
                f,
                ensure_ascii=False,
                indent=2,
            )
        print(target)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        run()
    elif len(sys.argv) == 7 and ROOT == Path.cwd() and not (ROOT / ".git").exists():
        Path("check.json").write_text(
            json.dumps(_verify(list(map(int, sys.argv[1:])))), encoding="utf8"
        )
    else:
        raise RuntimeError("只能在独立检查目录内执行端口复演")
