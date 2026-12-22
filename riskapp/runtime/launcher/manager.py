"""无窗口管理进程独占服务作业。Tk 仅通过继承的匿名管道接收状态和发出操作。"""

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from riskapp.runtime.launcher.runtime import log_handler, management_log, start_manager
from riskapp.runtime.launcher.stack import NAMES, ROOT, DesktopStack, LaunchError

__all__ = ["Manager", "Window", "desktop", "log_handler", "main", "read_commands", "send"]

BUSY = "工作台有任务正在运行，请待任务结束后再停止或重启。"
UNKNOWN = "网页暂时无响应，无法确认是否仍有任务。"
HEARTBEAT_SECONDS = 300


def send(pipe, *items):
    pipe.write((json.dumps(items, ensure_ascii=False) + "\n").encode("utf-8"))
    pipe.flush()


def read_commands(pipe):
    """每条连接使用自己的队列。读线程停在系统调用时不持有解释器的标准输入锁。"""
    inbox = queue.SimpleQueue()

    def read():
        buf = b""
        try:
            while chunk := os.read(pipe.fileno(), 4096):
                lines = (buf + chunk).split(b"\n")
                buf = lines.pop()
                for line in lines:
                    inbox.put(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            inbox.put(None)

    threading.Thread(target=read, daemon=True).start()
    return inbox


class Window:
    """断开、卡顿或异常退出的窗口均不阻塞后台管理。"""

    def __init__(self, command):
        # 图形进程只需本地桌面环境，不能继承业务 API 密钥。
        env = {k: v for k, v in os.environ.items() if not k.upper().endswith(("_API_KEY", "_SERVICE_KEY"))}
        self.proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=ROOT, env=env, creationflags=subprocess.CREATE_NO_WINDOW, bufsize=0,
        )
        self.inbox = read_commands(self.proc.stdout)
        self.outbox = queue.SimpleQueue()
        threading.Thread(target=self._write, daemon=True).start()

    def _write(self):
        with self.proc.stdin as pipe:
            try:
                while packet := self.outbox.get():
                    send(pipe, *packet)
            except OSError:
                pass

    def close(self):
        self.outbox.put(None)


class Manager:
    def __init__(self, signal, config, gateway_port, web_port, opener, log, path, window_command):
        self.signal, self.log, self.opener = signal, log, opener
        self.settings = (config, gateway_port, web_port)
        self.url = f"http://127.0.0.1:{web_port}/"
        self.command = window_command or [
            str(Path(sys.executable).with_name("python.exe")), "-X", "utf8", "-B",
            "-m", "riskapp.runtime.launcher.window", str(web_port), str(path),
        ]
        self.updates = queue.SimpleQueue()
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.stack = self.pending = self.window = self.deferred = None
        self.done = False
        self.minimize = True

    def _send(self, *items):
        if self.window:
            self.window.outbox.put(items)

    def _status(self):
        self._send("status", self.rows.copy(), self.state, self.message, self.stack.external)

    def _change(self, state, text):
        self.state, self.message = state, text
        self.log.info("%s  %s", state, text)
        self._status()

    def _show(self):
        if not self.window:
            try:
                self.window = Window(self.command)
            except OSError:
                import ctypes
                message = "无法创建管理窗口，请检查 Python 环境。"
                self.log.error(message)
                ctypes.windll.user32.MessageBoxW(None, message, "50ETF 期权风险分析系统", 0x10)
                return
            self._status()
        self._send("show")

    def _start(self):
        self.rows = {k: "检查中" if k == "environment" else "等待" for k in NAMES}
        self.stack = DesktopStack(*self.settings, lambda *msg: self.updates.put(msg), threading.Event(),
                                  logger=self.log)
        self._change("starting", "服务启动中。关闭窗口后仍将继续启动。")
        self._submit("start", self.stack.start)

    def _submit(self, action, operation):
        self.pending = (action, self.pool.submit(operation))

    def _inspect(self):
        self.stack.inspect()
        # 仅在上次因任务状态被拦截时确认是否恢复空闲。
        if self.message in (BUSY, UNKNOWN):
            return self.stack.busy() is False
        return False

    def _available(self, launch):
        if self.stack.external:
            self._change("external", "工作台已由其他进程启动，请由原进程管理服务。")
        else:
            self._change("ready", "各项服务已就绪。关闭窗口后，网页和分析任务会继续运行。")
            if launch:
                self.open(minimize=self.minimize)
        self.minimize = False

    def open(self, minimize=False):
        if self.state not in {"ready", "external"}:
            return
        try:
            if self.opener(self.url) is False:
                raise OSError
        except OSError:
            self.log.warning("浏览器打开失败")
            self._change(self.state, "浏览器未能自动打开，请手动访问 " + self.url)
            self._show()
            return
        self.log.info("已请求浏览器打开工作台")
        if minimize:
            self._send("minimize")

    def _finish(self, action, *, confirmed=False):
        if action == "restart" and self.state == "error":
            self._start()
            return
        if self.stack.external or self.state not in {"ready", "degraded"}:
            return
        if self.pending:
            # 等待本轮健康检查，避免两个线程同时操作 Job 句柄。
            self.deferred = action, confirmed
            return
        previous = self.state
        self._change("stopping", "正在重新启动服务…" if action == "restart" else "正在停止服务…")

        def finish():
            busy = self.stack.busy()
            if busy or (busy is None and not confirmed):
                return previous, busy
            self.stack.close()
            return None

        self._submit(action, finish)

    def _completed(self, action, future):
        self.pending = None
        self.next_check = time.monotonic() + 6
        try:
            result = future.result()
        except Exception as exc:  # noqa: BLE001  仅显示脱敏错误。
            name = self.stack.stage
            text = str(exc) if isinstance(exc, LaunchError) else (
                f"{NAMES[name]}检查失败（{type(exc).__name__}）。请检查依赖与配置。")
            self.rows[name] = "异常"
            state = "error" if action == "start" else "degraded"
            if self.state != state or self.message != text:
                self.log.warning("操作异常 action=%s stage=%s type=%s", action, name, type(exc).__name__)
                self._change(state, text)
                self._send("show")
            return
        if action in {"stop", "restart"}:
            if result:
                previous, busy = result
                if busy:
                    self._change(previous, BUSY)
                else:
                    self._change(previous, UNKNOWN)
                    self._send("confirm", action)
            elif action == "restart":
                self._start()
            else:
                self.log.info("已停止服务并退出后台管理")
                self.done = True
        elif action == "start" or self.state == "degraded" or result:
            self._available(action == "start")

    def _receive(self):
        while self.window and not self.window.inbox.empty():
            packet = self.window.inbox.get_nowait()
            if packet is None or packet == ["detach"]:
                self.log.info("窗口断开 reason=%s state=%s", "eof" if packet is None else "detach", self.state)
                self.window.close()
                self.window = None
                return
            if not isinstance(packet, list) or len(packet) != 1 or not isinstance(packet[0], str):
                continue
            action = packet[0]
            if action == "open":
                self.open()
            elif action in {"stop", "restart", "confirm-stop", "confirm-restart"}:
                self._finish(action.removeprefix("confirm-"), confirmed=action.startswith("confirm-"))

    def _drain(self):
        before = self.rows.copy()
        while not self.updates.empty():
            name, value = self.updates.get_nowait()
            self.rows[name] = value
        if before != self.rows:
            self._status()

    def run(self):
        import win32event
        self._start()
        self._show()
        next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
        while not self.done:
            wake = win32event.WaitForSingleObject(self.signal, 80) == win32event.WAIT_OBJECT_0
            self._receive()
            if wake:
                self.log.info("收到重复启动请求，显示管理窗口")
                self.minimize = False
                self._show()
            self._drain()
            if time.monotonic() >= next_heartbeat:
                # 复用最近一次健康检查，窗口关闭和业务忙碌都不影响管理进程存活。
                self.log.info("管理存活 state=%s window=%s action=%s last_busy=%s",
                              self.state, bool(self.window), self.pending[0] if self.pending else "idle",
                              self.stack.last_busy)
                next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
            if self.pending and self.pending[1].done():
                self._drain()
                self._completed(*self.pending)
                if self.done:
                    return
                if self.deferred:
                    action, confirmed = self.deferred
                    self.deferred = None
                    self._finish(action, confirmed=confirmed)
            if not self.pending:
                if not self.window and (self.state == "error" or self.stack.external):
                    self.log.info("管理结束 reason=%s", "external" if self.stack.external else "start_error")
                    return
                if self.state in {"ready", "external", "degraded"} and time.monotonic() >= self.next_check:
                    self._submit("inspect", self._inspect)

    def dispose(self):
        if self.window:
            self.window.close()
        if self.stack:
            self.stack.cancelled.set()
        self.pool.shutdown(wait=True)
        if self.stack:
            self.stack.close()


def desktop():
    """一次性入口。保留 pythonw 虚拟环境引导，管理进程自行取得实例锁。"""
    origin = "vbs" if "--from-vbs" in sys.argv[1:] else "launcher.pyw"
    if "--manager" in sys.argv[1:]:
        main(source=origin, launch="breakaway" if "--breakaway" in sys.argv[1:] else "inherited")
        return
    command = [str(Path(sys.executable).with_name("pythonw.exe")), "-X", "utf8", "-B",
               str(ROOT / "launcher.pyw"), "--manager"]
    if origin == "vbs":
        command.append("--from-vbs")
    start_manager(command, ROOT)


def main(config=ROOT / "config/gateway.yaml", gateway_port=8770, web_port=8765, opener=None,
         window_command=None, *, source="api", launch="direct"):
    import win32api
    import win32event
    import winerror

    project = hashlib.sha256(os.path.normcase(str(ROOT)).encode()).hexdigest()[:16]
    signal = win32event.CreateEvent(None, False, False, f"Local\\OptionRiskWorkbench.{project}.{web_port}")
    try:
        if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
            win32event.SetEvent(signal)
            return
        path = Path(os.environ.get("RISKAPP_DATA_DIR") or ROOT / "var") / "launcher.log"
        with management_log(path, web_port, source, launch) as logger:
            manager = Manager(signal, config, gateway_port, web_port, opener or os.startfile,
                              logger, path, window_command)
            try:
                manager.run()
            finally:
                manager.dispose()
    finally:
        signal.Close()
