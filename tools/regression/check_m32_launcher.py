"""Windows 六服务隔离复演。用匿名管道代替 Tk，不打开网页，不接入正式账户或数据。"""

import ctypes
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
FORMAL = {8765, *range(8770, 8775)}
MODULE = "tools.regression.check_m32_launcher"


def wait(check, timeout=45):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(.1)
    raise TimeoutError(check.__code__.co_firstlineno)


def listeners(ports):
    """只返回本轮随机端口上的回环监听 PID。"""
    table = ctypes.windll.iphlpapi.GetExtendedTcpTable
    size = ctypes.c_ulong()
    table(None, ctypes.byref(size), False, socket.AF_INET, 3, 0)
    data = ctypes.create_string_buffer(size.value + 4096)
    size.value = len(data)
    assert table(data, ctypes.byref(size), False, socket.AF_INET, 3, 0) == 0
    rows = [struct.unpack_from("<6I", data, 4 + i * 24) for i in range(struct.unpack_from("<I", data)[0])]
    by_port = {socket.ntohs(row[2]): row[5] for row in rows if row[1] == 0x0100007F}
    return [by_port.get(port) for port in ports]


def sandbox(work):
    with ExitStack() as stack:
        ports = []
        for _ in range(6):
            sock = stack.enter_context(socket.socket())
            sock.bind((HOST, 0))
            ports.append(sock.getsockname()[1])
    assert len(set(ports)) == 6 and not set(ports) & FORMAL
    for pattern in ("run.py", "run_stack.py", "tools/regression/check_m32_launcher.py", "riskapp/**/*.py",
                    "riskapp/static/**/*", "skills/*/*/SKILL.md", "examples/*.json", "config/models.yaml"):
        for src in ROOT.glob(pattern):
            if src.is_file():
                dest = work / src.relative_to(ROOT)
                dest.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(src, dest)
    config = yaml.safe_load((ROOT / "config/gateway.yaml").read_text("utf-8"))
    assert list(config["services"]) == ["market", "risk", "case", "report"]
    services = {name: {"url": f"http://{HOST}:{port}/mcp", "timeout": 10}
                for name, port in zip(config["services"], ports)}
    (work / "config/gateway.yaml").write_text(
        yaml.safe_dump({"services": services, "allowlist": config["allowlist"]}), encoding="utf-8")
    (work / "var").mkdir()
    # 保留 VBS 原参数和 Windows 引导解释器，临时目录只替换虚拟环境位置及无界面测试入口。
    script = (ROOT / "启动工作台.vbs").read_text("utf-16")
    script = script.replace(r'files.BuildPath(root, ".venv\Scripts\pythonw.exe")',
                            f'"{Path(sys.executable).with_name("pythonw.exe")}"')
    script = script.replace(r'files.BuildPath(root, ".venv\pyvenv.cfg")',
                            f'"{Path(sys.executable).parents[1] / "pyvenv.cfg"}"')
    assert "--from-vbs" in script and "files.BuildPath(root, \".venv" not in script
    (work / "启动工作台.vbs").write_text(script, encoding="utf-16")
    entrypoint = (ROOT / "launcher.pyw").read_text("utf-8")
    assert "from riskapp.runtime.launcher.manager import desktop" in entrypoint
    entrypoint = entrypoint.replace("from riskapp.runtime.launcher.manager import desktop",
                                    "from tools.regression.check_m32_launcher import entry as desktop")
    (work / "launcher.pyw").write_text(entrypoint, encoding="utf-8")
    # 实际网页上的受控任务，状态走原 /api/health，只有临时副本有此接口。
    text = (work / "run.py").read_text("utf-8")
    (work / "run.py").write_text(text.replace('if __name__ == "__main__":', '''
import asyncio
from pathlib import Path
from riskapp.app import app

@app.post("/m32/start")
async def start():
    async def work():
        while not Path("finished").exists():
            await asyncio.sleep(.1)
    task = asyncio.create_task(work())
    app.state.workers.add(task)
    task.add_done_callback(app.state.workers.discard)
    return True

if __name__ == "__main__":
'''), encoding="utf-8")
    return ports


def join_job(name):
    import win32api
    import win32job
    job = win32job.OpenJobObject(win32job.JOB_OBJECT_ASSIGN_PROCESS, False, os.environ[name])
    try:
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
    finally:
        job.Close()


def pipe():
    from riskapp.runtime.launcher.manager import read_commands, send
    inbox = read_commands(sys.stdin.buffer)
    Path("window").write_text(str(os.getpid()), encoding="ascii")
    command = Path("command")
    while True:
        while not inbox.empty():
            if inbox.get_nowait() is None:
                return
        if command.is_file() and (action := command.read_text("ascii")):
            command.unlink()
            if action == "crash":
                os._exit(31)
            send(sys.stdout.buffer, action)
            if action == "detach":
                return
        time.sleep(.05)


def entry():
    from riskapp.runtime.launcher import manager as launcher
    from riskapp.runtime.launcher.stack import DesktopStack
    ports = json.loads(os.environ["M32_PORTS"])
    assert ROOT == Path.cwd() and not (ROOT / ".env").exists() and not set(ports) & FORMAL
    main = launcher.main
    start = DesktopStack.start
    secrets = set()

    def controlled_start(stack):
        if not secrets:
            # 在启动信息采样后再纳入测试清理 Job，便于超时回收。
            join_job("M32_CLEANUP")
            Path("manager").write_text(str(os.getpid()), encoding="ascii")
        secrets.update(stack.env[k] for k in ("GATEWAY_API_KEY", "RISK_SERVICE_KEY"))
        return start(stack)

    def audit():
        path = ROOT / "var/launcher.log"
        if path.is_file():
            assert all(k and k not in path.read_text("utf-8") for k in secrets)
            Path("checked").touch()

    def opened(url):
        assert url == f"http://{HOST}:{ports[-1]}/"
        audit()
        Path("opened").touch()
        return True

    def controlled_main(**kwargs):
        window = [Path(sys.executable).with_name("python.exe"), "-X", "utf8", "-B", "-m", MODULE, "pipe"]
        main(gateway_port=ports[-2], web_port=ports[-1], opener=opened, window_command=window, **kwargs)
        if secrets:
            audit()
            Path("exited").touch()

    with (patch.object(launcher, "main", controlled_main), patch.object(DesktopStack, "start", controlled_start),
          patch.object(launcher, "HEARTBEAT_SECONDS", 2)):
        launcher.desktop()


def parent():
    # 对照进程使用旧式普通继承，建立“父命令结束”和“持有上级 Job 的句柄关闭”的区别。
    control = subprocess.Popen([sys._base_executable, "-B", "-c", "import time; time.sleep(180)"],
                               creationflags=subprocess.CREATE_NO_WINDOW)
    Path("control").write_text(str(control.pid), encoding="ascii")
    subprocess.run(["cscript.exe", "//B", "//NoLogo", "启动工作台.vbs"], check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def run(work, ports):
    import win32api
    import win32con
    import win32event
    import win32job
    import win32process

    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "WINDIR", "SYSTEMROOT", "USERPROFILE", "TEMP", "TMP", "COMSPEC", "LOCALAPPDATA", "APPDATA"
    }}
    env.update(RISKAPP_DATA_DIR=str(work / "var"), RISK_DB_PATH=str(work / "var/tasks.sqlite3"),
               PYTHONDONTWRITEBYTECODE="1", RISKAPP_MARKET_SYNC="0", OPENAI_AGENTS_DISABLE_TRACING="1",
               M32_PORTS=json.dumps(ports))
    log = work / "var/launcher.log"
    marker = work / f"var/launcher-{ports[-1]}.run"
    cmd = [sys.executable, "-B", "-X", "utf8", "-m", MODULE]
    result = {}

    def records():
        return log.read_text("utf-8") if log.is_file() else ""

    def job(name, flags=0):
        env[name] = "M32-" + uuid.uuid4().hex
        handle = win32job.CreateJobObject(None, env[name])
        kind = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(handle, kind)
        info["BasicLimitInformation"]["LimitFlags"] |= flags | win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, kind, info)
        return handle

    def number(name):
        path = work / name
        if path.exists() and (value := path.read_text("ascii")):
            return int(value)

    def launch():
        nonlocal cleanup
        cleanup = job("M32_CLEANUP")
        stack.callback(cleanup.Close)
        for name in ("control", "window", "manager", "opened", "exited", "checked"):
            (work / name).unlink(missing_ok=True)
        initial = job("M32_PARENT", win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK)
        try:
            flags = win32con.CREATE_NO_WINDOW | win32con.CREATE_SUSPENDED | win32con.CREATE_UNICODE_ENVIRONMENT
            proc, thread, _, _ = win32process.CreateProcess(
                sys.executable, subprocess.list2cmdline([*cmd, "parent"]), None, None, False, flags,
                env, str(work), win32process.STARTUPINFO())
            try:
                win32job.AssignProcessToJobObject(initial, proc)
                win32process.ResumeThread(thread)
                assert win32event.WaitForSingleObject(proc, 15000) == win32event.WAIT_OBJECT_0
                assert win32process.GetExitCodeProcess(proc) == 0
            except BaseException:
                if win32event.WaitForSingleObject(proc, 0) == win32event.WAIT_TIMEOUT:
                    win32api.TerminateProcess(proc, 1)
                raise
            finally:
                thread.Close()
                proc.Close()
            baseline = win32api.OpenProcess(win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION,
                                             False, number("control"))
            assert win32job.IsProcessInJob(baseline, initial)
            wait(lambda: (work / "opened").exists() or "  error  " in records(), 90)
            assert (work / "opened").exists()
            pids = listeners(ports)
            assert len(set(pids)) == 6 and all(pids)
            assert number("manager") and number("window") and marker.is_file()
            assert win32event.WaitForSingleObject(baseline, 0) == win32event.WAIT_TIMEOUT
            assert not set(pids + [number("manager")]) & set(win32job.QueryInformationJobObject(
                initial, win32job.JobObjectBasicProcessIdList))
        finally:
            initial.Close()
        assert win32event.WaitForSingleObject(baseline, 5000) == win32event.WAIT_OBJECT_0
        baseline.Close()
        assert listeners(ports) == pids
        assert http.get("/api/health").raise_for_status().json()["busy"] is False
        return pids

    def command(action):
        path = work / "command"
        path.write_text(action, encoding="ascii")
        wait(lambda: not path.exists())

    def reconnect():
        old = number("window")
        subprocess.run([Path(sys.executable).with_name("pythonw.exe"), "-B", "-X", "utf8", "launcher.pyw"],
                       env=env, cwd=work, check=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        wait(lambda: number("window") and number("window") != old)

    def terminate(pid, code):
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_TERMINATE, False, pid)
        try:
            assert win32job.IsProcessInJob(handle, cleanup)
            win32api.TerminateProcess(handle, code)
        finally:
            handle.Close()

    def released():
        wait(lambda: not any(listeners(ports)), 15)
        wait(lambda: not win32job.QueryInformationJobObject(cleanup, win32job.JobObjectBasicProcessIdList), 15)
        for port in ports:
            with socket.socket() as sock:
                sock.bind((HOST, port))

    with ExitStack() as stack:
        cleanup = None
        http = stack.enter_context(httpx.Client(trust_env=False, base_url=f"http://{HOST}:{ports[-1]}", timeout=8))
        try:
            pids = launch()
            manager = number("manager")
            previous = marker.read_text("ascii")
            health = http.get("/api/health").raise_for_status()
            instance = health.json()["instance_id"]
            assert instance and health.headers["Cache-Control"] == "no-store"
            assert "source=vbs launch=breakaway" in records() and (work / "checked").exists()
            result["父命令和上级作业"] = {"父命令已退出": True, "关闭上级作业后普通对照退出": True,
                                            "管理进程": manager, "六端口监听进程保持不变": pids}
            assert http.post("/m32/start").raise_for_status().json()
            start = time.monotonic()
            command("detach")
            wait(lambda: "reason=detach" in records())
            reconnect()
            command("stop")
            wait(lambda: "任务正在运行" in records())
            command("restart")
            wait(lambda: records().count("任务正在运行") == 2)
            command("crash")
            wait(lambda: "reason=eof" in records())
            wait(lambda: time.monotonic() - start >= 30 and records().count("last_busy=True") >= 3)
            assert listeners(ports) == pids and http.get("/api/health").json()["busy"] is True
            assert number("manager") == manager and records().count("管理启动") == 1
            (work / "finished").touch()
            wait(lambda: http.get("/api/health").json()["busy"] is False)
            result["持续任务"] = {"受控异步任务秒数": round(time.monotonic() - start, 2),
                                     "忙时拦截停止和重启": True, "主动断开和异常断开不影响监听": True,
                                     "忙时心跳条数": records().count("last_busy=True"), "后续恢复空闲": True}
            assert http.get("/api/health").json()["instance_id"] == instance
            reconnect()
            (work / "opened").unlink()
            command("restart")
            wait(lambda: (work / "opened").exists())
            later = listeners(ports)
            assert all(later) and all(a != b for a, b in zip(later, pids))
            assert number("manager") == manager and records().count("管理启动") == 1
            health = http.get("/api/health").raise_for_status()
            assert health.json()["busy"] is False and health.json()["instance_id"] != instance
            assert health.headers["Cache-Control"] == "no-store"
            result["恢复后主动重启"] = {"管理进程保持": True, "重启后六端口监听进程": later,
                                    "原窗口断开时网页实例不变": True, "重启后网页实例更新": True,
                                    "健康检查禁止缓存": True}
            terminate(manager, 37)
            released()
            assert marker.read_text("ascii") == previous and "管理正常退出" not in records()
            pids = launch()
            assert f"上轮缺少正常退出记录 run/pid={previous}" in records() and number("manager") != manager
            result["管理强杀"] = {"退出码注入": 37, "六口可重绑": True, "再次启动识别上轮未正常结束": True}
            terminate(pids[2], 41)
            wait(lambda: "code=41 reason=unexpected" in records() and "degraded" in records())
            assert listeners(ports) == [*pids[:2], None, *pids[3:]]
            command("stop")
            wait(lambda: (work / "exited").exists())
            released()
            assert "管理正常退出" in records() and not marker.exists()
            assert records().count("子服务退出") == 12 and (work / "checked").exists()
            result["子服务退出与主动停止"] = {"案例服务退出码": 41, "其余五服务继续运行": True,
                                                "无自动重启": True, "主动停止后六口可重绑": True, "运行标记已清理": True}
            result["脱敏运行日志"] = records().splitlines()
            log.rename(work / "safe.log")
            log.mkdir()
            launch()
            command("stop")
            wait(lambda: (work / "exited").exists())
            released()
            assert not marker.exists()
            result["日志写入故障"] = "以同名目录阻断日志写入，管理进程仍启动、六口就绪、正常停止及释放。"
            return result
        except Exception:
            print(records()[-2000:])
            raise


if __name__ == "__main__":
    if sys.platform != "win32" or not __debug__:
        raise SystemExit("请在 Windows 中使用启用断言的 Python。")
    if len(sys.argv) > 1:
        assert os.environ.get("M32_PORTS") and ROOT == Path.cwd() and not (ROOT / ".env").exists()
        {"parent": parent, "pipe": pipe}[sys.argv[1]]()
    else:
        with TemporaryDirectory(prefix="m32-") as tmp:
            work = Path(tmp)
            ports = sandbox(work)
            result = run(work, ports)
        files = ["launcher.pyw", "启动工作台.vbs", "riskapp/runtime/launcher/manager.py", "riskapp/runtime/launcher/runtime.py",
                 "riskapp/runtime/launcher/stack.py", "tools/regression/check_m32_launcher.py", "tests/runtime/test_launcher_recovery.py"]
        out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/M32_启动验证_v{n}.json").exists())
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("x", encoding="utf-8") as stream:
            json.dump({"通过": True, "隔离端口": ports, "结果": result,
                           "范围": "临时 VBS 指向原解释器，入口调用正式 desktop。以匿名管道替代 Tk、HTTP 核实就绪。"
                                "心跳缩短至 2 秒。未模拟键鼠，未连接正式服务或模型，未验证 45 分钟持续运行。",
                           "SHA256": {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in files}},
                      stream, indent=2, ensure_ascii=False)
        print(out.relative_to(ROOT))
