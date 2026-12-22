r"""实际 Windows 启动器回归。运行 .venv\Scripts\python.exe -X utf8 -B -m tools.regression.check_m22。
回归覆盖 M24 的独立后台与图形窗口。

只复制公开源码和模板。运行环境、六个端口及账户均隔离。用 Tk 主线程调用按钮回调，
用本地 HTTP 校验代替浏览器打开动作，截图只取测试窗口。无真实模型请求。
"""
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
import traceback
import uuid
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
CONFIG = "config/gateway.yaml"


def sandbox(work):
    paths = [Path(p) for p in ("run.py", "run_stack.py", "launcher.pyw", "launcher.ico",
                               "pyproject.toml", "config/models.yaml", "tools/regression/check_m22.py")]
    for pattern in ("riskapp/**/*.py", "riskapp/static/**/*", "skills/*/*/SKILL.md", "examples/*.json"):
        paths += [p.relative_to(ROOT) for p in ROOT.glob(pattern) if p.is_file()]
    hashes = {}
    for p in paths:
        (work / p.parent).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / p, work / p)
        hashes[p.as_posix()] = hashlib.sha256((work / p).read_bytes()).hexdigest()
    config = yaml.safe_load((ROOT / CONFIG).read_text("utf-8"))
    assert set(config["services"]) == {"market", "risk", "case", "report"}
    with ExitStack() as sockets:
        ports = []
        for _ in range(6):
            sock = sockets.enter_context(socket.socket())
            sock.bind((HOST, 0))
            ports.append(sock.getsockname()[1])
    assert not set(ports).intersection({8765, *range(8770, 8775)})
    for service, port in zip(config["services"].values(), ports):
        service["url"] = f"http://{HOST}:{port}/mcp"
        service["enabled"] = True
    (work / CONFIG).write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return ports, hashes


def listeners(ports):
    """按本轮随机端口核对实际监听进程，不用启动脚本的 PID 代替服务 PID。"""
    table = ctypes.windll.iphlpapi.GetExtendedTcpTable
    size = ctypes.c_ulong()
    table(None, ctypes.byref(size), False, socket.AF_INET, 3, 0)
    data = ctypes.create_string_buffer(size.value + 4096)
    size.value = len(data)
    assert table(data, ctypes.byref(size), False, socket.AF_INET, 3, 0) == 0
    rows = [struct.unpack_from("<6I", data, 4 + i * 24) for i in range(struct.unpack_from("<I", data)[0])]
    by_port = {socket.ntohs(row[2]): row[5] for row in rows if row[1] == 0x0100007F}
    return [by_port.get(port) for port in ports]


def check_web(url, ports):
    assert url.rstrip("/") == f"http://{HOST}:{ports[-1]}"
    with httpx.Client(trust_env=False, timeout=15) as client:
        health = client.get(url.rstrip("/") + "/api/health").raise_for_status().json()
        assert health["status"] == "ok" and health["service"] == "option-risk-web"
        rows = client.get(url.rstrip("/") + "/api/gateway/tools").raise_for_status().json()
        names = sorted(r["name"] for r in rows)
        formal = {"market__get_iv_surface", "risk__assess_market", "case__search_cases", "report__save_report"}
        allowed = yaml.safe_load(Path(CONFIG).read_text("utf-8"))["allowlist"]
        assert names == sorted(formal.intersection(allowed))
    pids = listeners(ports)
    assert all(pids) and len(set(pids)) == 6
    return {"url": url, "tools": names, "pids": pids}


def capture(root, target):
    """PrintWindow 只请求本进程自己的 Tk 窗口重绘，不读取桌面。"""
    import tkinter

    import win32gui
    import win32process
    import win32ui
    hwnd = win32gui.GetParent(root.winfo_id())
    assert win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid()
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = right - left, bottom - top
    dc = win32gui.GetWindowDC(hwnd)
    src = win32ui.CreateDCFromHandle(dc)
    mem = src.CreateCompatibleDC()
    bitmap = win32ui.CreateBitmap()
    bitmap.CreateCompatibleBitmap(src, w, h)
    old = mem.SelectObject(bitmap)
    try:
        assert ctypes.windll.user32.PrintWindow(hwnd, mem.GetSafeHdc(), 2)
        raw = bitmap.GetBitmapBits(True)
        rgb = bytearray(w * h * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = raw[2::4], raw[1::4], raw[0::4]
        image = tkinter.PhotoImage(master=root, data=f"P6\n{w} {h}\n255\n".encode() + rgb, format="PPM")
        image.write(str(target), format="png")
    finally:
        mem.SelectObject(old)
        win32gui.DeleteObject(bitmap.GetHandle())
        mem.DeleteDC()
        src.DeleteDC()
        win32gui.ReleaseDC(hwnd, dc)


def child(mode, ports, out):
    is_window = mode.startswith("window-")
    mode = mode.removeprefix("window-")
    import win32api
    import win32job
    # UI 继承测试管理者所在的外围清理 Job。服务回收和端口释放在外围 Job 关闭前验证。
    if not is_window:
        job = win32job.OpenJobObject(win32job.JOB_OBJECT_ASSIGN_PROCESS, False, os.environ["QA_JOB"])
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        job.Close()
    assert ROOT == Path.cwd() and not Path(".env").exists()
    assert not set(ports).intersection({8765, *range(8770, 8775)})
    kwargs = {"config": CONFIG, "gateway_port": ports[-2], "web_port": ports[-1]}

    def event(kind, **values):
        with (out / f"{mode}.jsonl").open("a", encoding="utf-8") as f:
            print(json.dumps(dict(t=round(time.monotonic(), 3), pid=os.getpid(),
                                  kind=kind, **values), ensure_ascii=False), file=f)

    # 只在各隔离进程内比较对应的临时凭据。退出之前（包括模拟崩溃前）审计完整日志。
    log = ROOT / "var/launcher.log"
    credentials = set()

    def remember(stack):
        pair = (stack.env["GATEWAY_API_KEY"], stack.env["RISK_SERVICE_KEY"])
        assert all(pair) and pair[0] != pair[1]
        credentials.add(pair)

    def audit():
        text = log.read_text("utf-8")
        assert text and credentials and all(k not in text for pair in credentials for k in pair)
        event("audit", pairs=len(credentials), lines=len(text.splitlines()), credential_matches=0)

    if mode == "stack":
        from run_stack import LocalStack
        with LocalStack(**kwargs, log=subprocess.DEVNULL) as stack:
            remember(stack)
            event("ready", **check_web(f"http://{HOST}:{ports[-1]}", ports))
            while not Path("stack.stop").is_file():
                time.sleep(.1)
        audit()
        return

    from riskapp.runtime.launcher.manager import main
    from riskapp.runtime.launcher.stack import DesktopStack

    def opener(url):
        try:
            event("open", **check_web(url, ports))
        except Exception:
            event("error", details=traceback.format_exc())
            raise
        return True

    def on_window(app):
        import win32gui

        assert app.log_path == log
        assert not ctypes.windll.kernel32.GetConsoleWindow()
        event("window", console=False)
        previous = None

        def poll():
            nonlocal previous
            try:
                snapshot = app.state, app.root.state(), app.message.get()
                if previous != snapshot:
                    hwnd = win32gui.GetParent(app.root.winfo_id())
                    event("state", state=snapshot[0], window=snapshot[1], message=snapshot[2],
                          hwnd=hwnd, visible=bool(win32gui.IsWindowVisible(hwnd)),
                          iconic=bool(win32gui.IsIconic(hwnd)))
                    previous = snapshot
                for cmd in ("capture", "open", "log", "close", "restart", "stop", "crash",
                            "altf4", "cancel", "disconnect", "disabled"):
                    path = Path(f"{mode}.{cmd}")
                    if path.exists():
                        path.unlink()
                        event("command", action=cmd)
                        if cmd == "capture":
                            capture(app.root, out / f"{mode}.png")
                            event("captured")
                        elif cmd == "open":
                            assert app.enter.cget("text") == "打开工作台"
                            app.enter.invoke()
                        elif cmd == "log":
                            button = next(w for w in app.enter.master.winfo_children()
                                          if w.cget("text") == "查看日志")
                            with patch.object(os, "startfile") as open_file:
                                button.invoke()
                                open_file.assert_called_once_with(str(log))
                            assert log.stat().st_size > 0
                            event("log_button", target="var/launcher.log", exists=True)
                        elif cmd == "close":
                            callback = app.root.protocol("WM_DELETE_WINDOW")
                            assert callback
                            event("WM_DELETE_WINDOW", state=app.state, pids=listeners(ports))
                            app.root.tk.call(callback)
                            return
                        elif cmd == "altf4":
                            # 交给当前测试窗口的系统菜单关闭命令，与 Alt+F4 走同一路径。
                            win32gui.PostMessage(win32gui.GetParent(app.root.winfo_id()), 0x112, 0xf060, 0)
                            return
                        elif cmd == "disconnect":
                            button = next(w for w in app.enter.master.winfo_children()
                                          if w.cget("text") == "关闭窗口")
                            button.invoke()
                            return
                        elif cmd == "crash":
                            os._exit(33)
                        elif cmd == "disabled":
                            assert app.leave.cget("state") == app.retry.cget("state") == "disabled"
                            app.leave.invoke()
                            app.retry.invoke()
                            event("disabled")
                        elif cmd == "restart":
                            app.retry.invoke()
                        else:
                            with patch("tkinter.messagebox.askyesno", return_value=cmd == "stop") as confirm:
                                app.leave.invoke()
                                confirm.assert_called_once()
                                event("confirmed", value=cmd == "stop", default=confirm.call_args.kwargs["default"])
                app.root.after(60, poll)
            except Exception as exc:
                event("error", details=traceback.format_exc())
                raise SystemExit(1) from exc

        app.root.after(60, poll)

    if is_window:
        from riskapp.runtime.launcher.window import run_window
        run_window(ports[-1], log, on_window=on_window)
        event("window_exit")
        return

    old_start, old_spawn = DesktopStack.start, DesktopStack.spawn

    def start(stack):
        remember(stack)
        old_start(stack)
        event("running", pids=listeners(ports))

    def spawn(stack, name, args, env):
        if mode == "primary" and name == "web":
            args = ("qa_worker.py", *args[1:])
        return old_spawn(stack, name, args, env)

    def trigger_crash():
        while not Path("abnormal.crash-manager").exists():
            time.sleep(.05)
        audit()
        os._exit(33)

    if mode == "abnormal":
        import threading
        threading.Thread(target=trigger_crash, daemon=True).start()

    event("entry", console=bool(ctypes.windll.kernel32.GetConsoleWindow()))
    cmd = [str(Path(sys.executable).with_name("python.exe")), "-X", "utf8", "-B", "-m", "tools.regression.check_m22",
           "window-" + mode, str(out), *map(str, ports)]
    with patch.object(DesktopStack, "start", start), patch.object(DesktopStack, "spawn", spawn):
        main(**kwargs, opener=opener, window_command=None if mode == "abnormal" else cmd)
    if credentials:
        audit()
    event("exit")


def wait(test, timeout=90):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := test():
            return result
        time.sleep(.1)
    raise TimeoutError(test)


def run(work, out, ports):
    import win32job
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "WINDIR", "SYSTEMROOT", "USERPROFILE", "TEMP", "TMP", "COMSPEC", "LOCALAPPDATA", "APPDATA"
    }}
    env.update(RISKAPP_DATA_DIR=str(work / "var"), RISK_DB_PATH=str(work / "var/tasks.sqlite3"),
               PYTHONDONTWRITEBYTECODE="1", OPENAI_AGENTS_DISABLE_TRACING="1", QA_JOB="M24-" + uuid.uuid4().hex)
    (work / "var").mkdir()
    jobs = []
    children = {}
    results = {}

    def start(name):
        job_name = env["QA_JOB"] + name
        job = win32job.CreateJobObject(None, job_name)
        jobs.append(job)
        cls = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, cls)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, cls, limits)
        exe = "python.exe" if name == "stack" else "pythonw.exe"
        cmd = [ROOT / ".venv/Scripts" / exe, "-X", "utf8", "-B", "-m", "tools.regression.check_m22",
               name, out, *map(str, ports)]
        children[name] = subprocess.Popen(cmd, cwd=work, env={**env, "QA_JOB": job_name},
                                          creationflags=subprocess.CREATE_NO_WINDOW)
        return job

    def events(name, kind):
        path = out / f"{name}.jsonl"
        lines = path.read_bytes().splitlines(keepends=True) if path.exists() else []
        return [e for line in lines if line.endswith(b"\n") and (e := json.loads(line))["kind"] == kind]

    def expect(name, kind, n=1, **fields):
        def ready():
            rows = [e for e in events(name, kind) if fields.items() <= e.items()]
            if len(rows) >= n:
                return rows[-1]
            if children[name].poll() is not None or events(name, "error") or (not name.startswith("conflict") and
                    any(e["state"] == "error" for e in events(name, "state"))):
                raise RuntimeError(name, kind, fields, events(name, "state"), events(name, "error"))
        return wait(ready)

    def command(name, cmd):
        (work / f"{name}.{cmd}").touch()

    def finish(name, cmd="stop"):
        command(name, cmd)
        assert children[name].wait(30) == (33 if cmd == "crash-manager" else 0)

    def released(name):
        wait(lambda: not any(listeners(ports)), 10)
        for port in ports:
            with socket.socket() as sock:
                sock.bind((HOST, port))
        results.setdefault("六端口重绑通过", []).append(name)
        print(name, "六个端口已释放并可重新绑定", flush=True)

    # 仅在隔离副本中给真实网页注册一个可控、无模型调用的测试 worker。
    (work / "qa_worker.py").write_text("""
import asyncio
from pathlib import Path
import run
from riskapp.app import app

@app.post("/qa/start-worker")
async def start_worker():
    async def work():
        while not Path("finish.worker").is_file():
            await asyncio.sleep(.05)
        Path("completed.worker").touch()
    task = asyncio.create_task(work())
    app.state.workers.add(task)
    task.add_done_callback(app.state.workers.discard)
    return True

run.main()
""", encoding="utf-8")

    def reconnect(index, expected_windows):
        name = f"repeat-{index}"
        start(name)
        assert children[name].wait(20) == 0 and not events(name, "window")
        assert events(name, "exit") and not events(name, "open")
        win = expect("primary", "window", expected_windows)
        restored = expect("primary", "state", state="ready", window="normal", pid=win["pid"])
        time.sleep(.95)
        assert len(events("primary", "window")) == expected_windows
        assert events("primary", "state")[-1]["window"] == "normal"
        assert restored["visible"] and not restored["iconic"]
        return restored

    def disconnect(cmd, exits):
        command("primary", cmd)
        if cmd != "crash":
            expect("primary", "window_exit", exits)
        else:
            expect("primary", "command", action="crash")
        time.sleep(.25)
        assert children["primary"].poll() is None
        web = check_web(first["url"], ports)
        assert web["pids"] == first["pids"]
        results[cmd] = web["pids"]

    def native_window(job):
        """从测试专属 Job 中定位未经包装的生产 Tk 窗口，不操作其他窗口。"""
        import win32gui
        import win32process

        owned = set(win32job.QueryInformationJobObject(job, win32job.JobObjectBasicProcessIdList))
        found = []

        def collect(hwnd, _):
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if (pid in owned and win32gui.IsWindowVisible(hwnd)
                    and win32gui.GetWindowText(hwnd) == "50ETF 期权风险分析系统"):
                found.append({"pid": pid, "hwnd": hwnd, "iconic": bool(win32gui.IsIconic(hwnd))})

        win32gui.EnumWindows(collect, None)
        assert len(found) <= 1
        return found[0] if found else {}

    try:
        for name, port in (("conflict-market", ports[0]), ("conflict-gateway", ports[-2]),
                           ("conflict-web", ports[-1])):
            with socket.socket() as guard:
                guard.bind((HOST, port))
                guard.listen()
                start(name)
                message = expect(name, "state", state="error")["message"]
                assert str(port) in message
                finish(name, "close")
                assert listeners(ports) == [os.getpid() if p == port else None for p in ports]
                assert not events(name, "open")
                results[name] = message
        released("端口冲突")
        start("primary")
        start_window = expect("primary", "state", state="starting")
        command("primary", "close")
        expect("primary", "window_exit")
        first = expect("primary", "open")
        assert start_window["pid"] != first["pid"]
        assert expect("primary", "WM_DELETE_WINDOW")["state"] == "starting"
        results["启动中关窗，后台就绪"] = first
        restored = reconnect(1, 2)
        assert reconnect(2, 2)["hwnd"] == restored["hwnd"]
        assert len(events("primary", "open")) == 1
        command("primary", "capture")
        expect("primary", "captured")
        command("primary", "open")
        assert expect("primary", "open", 2)["pids"] == first["pids"]
        command("primary", "log")
        expect("primary", "log_button")
        command("primary", "cancel")
        expect("primary", "confirmed", value=False, default="no")
        with httpx.Client(trust_env=False, base_url=first["url"]) as client:
            assert client.post("/qa/start-worker").raise_for_status().json()
            assert client.get("/api/health").json()["busy"]
            disconnect("close", 2)
            reconnect(3, 3)
            command("primary", "stop")
            expect("primary", "confirmed", value=True, default="no")
            busy = "工作台有任务正在运行，请待任务结束后再停止或重启。"
            expect("primary", "state", message=busy)
            command("primary", "restart")
            expect("primary", "state", message=busy, n=2)
            disconnect("altf4", 3)
            reconnect(4, 4)
            disconnect("crash", 3)
            reconnect(5, 5)
            disconnect("disconnect", 4)
            reconnect(6, 6)
            assert len(events("primary", "open")) == 2
            assert client.get("/api/health").json()["busy"]
            (work / "finish.worker").touch()
            wait(lambda: (work / "completed.worker").exists())
            assert not client.get("/api/health").json()["busy"]
        results["测试任务"] = "真实网页内的受控异步任务，跨窗口关闭、进程异常、忙时停服和重启拦截后正常完成"
        results["重复入口"] = {"后台": first["pid"], "窗口": [e["pid"] for e in events("primary", "window")],
                             "重复启动": 6, "额外自动打开网页次数": 0, "恢复后保持可见": True}
        ready_count = sum(e["state"] == "ready" for e in events("primary", "state"))
        command("primary", "restart")
        expect("primary", "state", state="ready", n=ready_count + 1)
        after = expect("primary", "open", 3)["pids"]
        assert all(after) and all(a != b for a, b in zip(after, first["pids"]))
        results["服务进程"] = {"首次及重复启动": first["pids"], "重启后": after}
        finish("primary")
        expect("primary", "confirmed", value=True, default="no", n=2)
        released("首次启动、重复启动、重启与停止")
        start("stack")
        original = expect("stack", "ready")
        start("external")
        expect("external", "state", state="external", window="normal")
        command("external", "disabled")
        expect("external", "disabled")
        finish("external", "close")
        assert not events("external", "open")
        assert events("external", "exit") and listeners(ports) == original["pids"]
        results["外部六进程保持不变"] = original["pids"]
        finish("stack")
        released("外部服务由原进程关闭")
        import win32gui
        native = start("abnormal")
        opened = expect("abnormal", "open")
        wait(lambda: native_window(native).get("iconic"))
        minimized = native_window(native)
        start("repeat-native")
        assert children["repeat-native"].wait(20) == 0
        wait(lambda: native_window(native).get("iconic") is False)
        time.sleep(1)
        assert native_window(native) == {**minimized, "iconic": False}
        win32gui.PostMessage(minimized["hwnd"], 0x10, 0, 0)
        wait(lambda: not native_window(native))
        assert check_web(opened["url"], ports)["pids"] == opened["pids"]
        start("repeat-native-new")
        assert children["repeat-native-new"].wait(20) == 0
        wait(lambda: native_window(native).get("iconic") is False)
        time.sleep(1)
        reopened = native_window(native)
        assert not reopened["iconic"] and reopened["pid"] != minimized["pid"]
        assert len(events("abnormal", "open")) == 1
        results["原生窗口入口"] = {"首次": minimized, "还原": "同一进程及句柄", "关闭后重开": reopened,
                                 "后台": opened["pid"], "首次及重连打开网页合计": 1}
        finish("abnormal", "crash-manager")
        wait(lambda: not native_window(native))
        released("管理进程异常退出")
        audits = {n: expect(n, "audit")["pairs"] for n in children if not n.startswith("repeat-")}
        assert audits["primary"] == 2
        assert all(not e["console"] for n in children for kind in ("entry", "window") for e in events(n, kind))
        results["无控制台"] = True
        results["日志核验"] = {"各进程凭据对数": audits, "临时凭据命中": 0,
                             "查看日志按钮": "已核对 os.startfile 路径，未启动外部编辑器"}
        return results
    finally:
        for job in jobs:
            job.Close()
        for proc in children.values():
            proc.wait(10)


if __name__ == "__main__":
    if sys.platform != "win32" or not __debug__:
        raise SystemExit("需使用 Windows Python 且不能关闭断言。")
    if len(sys.argv) == 9 and os.environ.get("QA_JOB"):
        try:
            child(sys.argv[1], list(map(int, sys.argv[3:])), Path(sys.argv[2]))
        except Exception:
            Path(sys.argv[2], f"{sys.argv[1]}.txt").write_text(traceback.format_exc(), encoding="utf-8")
            raise
    else:
        with TemporaryDirectory(prefix="m24-") as temp:
            work = Path(temp)
            ports, hashes = sandbox(work)
            out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m24-ui-v{n}").exists())
            out.mkdir(parents=True)
            print(out, flush=True)
            results = run(work, out, ports)
            (out / "实测.json").write_text(json.dumps({
                "passed": True, "ports": ports, "results": results, "sha256": hashes,
                "coverage": "端口冲突、启动中关窗、任务中关窗和异常、重复入口、忙时保护、重启、停止、外部实例、后台崩溃回收和日志核验",
                "limits": "由 Tk 驱动真实按钮和关闭协议。浏览器回调核验本地健康及工具接口，日志按钮核对目标，未打开桌面快捷方式或编辑器。"
            }, ensure_ascii=False, indent=2), encoding="utf-8")
