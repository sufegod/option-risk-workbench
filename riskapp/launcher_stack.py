"""图形启动器的本地状态检查及 Windows 子进程管理。"""

import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from run_stack import ROOT, LocalStack

NAMES = {
    "environment": "运行环境", "market": "市场数据服务", "risk": "风险计算服务",
    "case": "历史案例服务", "report": "报告归档服务", "gateway": "MCP 网关", "web": "网页服务",
}
BUSINESS = ("market", "risk", "case", "report")


class LaunchError(Exception):
    """仅携带可在窗口显示的本地诊断，不附加请求正文或凭据。"""


def _get(port, path, key=None, timeout=2):
    # 固定回环地址，不经过代理，不跟随跳转。仅本次创建的业务服务使用临时凭据。
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Authorization": "Bearer " + key} if key else {}
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        if response.status == 200:
            return json.loads(response.read(256 * 1024))
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return None


def web_health(port):
    data = _get(port, "/api/health")
    if isinstance(data, dict) and data.get("service") == "option-risk-web" and data.get("status") == "ok":
        return data
    return None


def _occupied(port):
    with socket.socket() as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def _spawn_in_job(job, args, env):
    """先挂起并纳入作业对象，再允许虚拟环境引导进程创建真正的解释器。"""
    import win32api
    import win32con
    import win32job
    import win32process

    executable = str(Path(sys.executable).with_name("python.exe"))
    flags = win32con.CREATE_NO_WINDOW | win32con.CREATE_SUSPENDED | win32con.CREATE_UNICODE_ENVIRONMENT
    command = subprocess.list2cmdline([executable, "-X", "utf8", *args])
    # pythonw 没有可用的控制台。为 Uvicorn 提供标准流，但不收集原始 HTTP 日志。
    import msvcrt
    with open(os.devnull, "r+b") as sink:
        fd = sink.fileno()
        os.set_inheritable(fd, True)
        start = win32process.STARTUPINFO()
        start.dwFlags = win32con.STARTF_USESTDHANDLES
        start.hStdInput = start.hStdOutput = start.hStdError = msvcrt.get_osfhandle(fd)
        process, thread, _, _ = win32process.CreateProcess(
            executable, command, None, None, True, flags, env, str(ROOT), start
        )
    try:
        win32job.AssignProcessToJobObject(job, process)
        win32process.ResumeThread(thread)
        return process
    except BaseException:
        win32api.TerminateProcess(process, 1)
        process.Close()
        raise
    finally:
        thread.Close()


class DesktopStack(LocalStack):
    """沿用命令行的服务顺序，只控制本窗口创建的进程树。"""

    def __init__(self, config, gateway_port, web_port, notify, cancelled):
        super().__init__(config, gateway_port, web_port, key=secrets.token_urlsafe(32))
        self.env["RISK_SERVICE_KEY"] = secrets.token_urlsafe(32)
        self.notify, self.cancelled = notify, cancelled
        self.job = None
        self.external = False
        self.ports = {}
        self.expected = set()
        self.stage = "environment"

    def _check_cancel(self):
        if self.cancelled.is_set():
            raise LaunchError("已取消启动。")

    def _prepare(self):
        from riskapp.gateway import read_config
        from riskapp.skill_catalog import TOOL_DETAILS

        if not Path(sys.executable).with_name("python.exe").is_file():
            raise LaunchError("找不到项目解释器，请先恢复 Python 虚拟环境。")
        if not all((ROOT / name).is_file() for name in ("run.py", "riskapp/static/index.html")):
            raise LaunchError("项目文件不完整，请检查 run.py 和网页目录。")
        try:
            cfg = read_config(self.config)
        except Exception as exc:
            raise LaunchError("无法读取服务配置，请检查网关配置文件和端口。") from exc
        if set(cfg.services) != set(BUSINESS):
            raise LaunchError("请检查网关配置中的市场、风险、案例和报告服务。")
        for name, item in cfg.services.items():
            if item.enabled:
                self.ports[name] = urlsplit(item.url).port
            else:
                self.notify(name, "已停用")
        self.expected = {t for t in TOOL_DETAILS if t in cfg.allowlist and t.split("__")[0] in self.ports}
        ports = [*self.ports.values(), self.gateway_port, self.web_port]
        if len(set(ports)) != len(ports):
            raise LaunchError("服务、网关和网页端口不可重复，请检查网关配置。")
        self.notify("environment", "正常")

    def service_ports(self):
        return self.ports

    def start(self):
        import win32job

        self._prepare()
        self._check_cancel()
        if _occupied(self.web_port):
            self.stage = "web"
            if not web_health(self.web_port):
                raise LaunchError(f"端口 {self.web_port} 已被占用，未识别到本项目。请先检查占用程序。")
            self.external = True
            self.notify("web", "正常")
            self.inspect(first=True)
            return
        for name, port in {**self.ports, "gateway": self.gateway_port}.items():
            if _occupied(port):
                self.stage = name
                raise LaunchError(f"{NAMES[name]}端口 {port} 已被占用，请先检查占用程序。")
        try:
            self.job = win32job.CreateJobObject(None, "")
            kind = win32job.JobObjectExtendedLimitInformation
            limits = win32job.QueryInformationJobObject(self.job, kind)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.job, kind, limits)
            super().__enter__()
            self._check_cancel()
            self.inspect(first=True)
        except BaseException:
            self.close()
            raise

    def spawn(self, name, args, env):
        self._check_cancel()
        self.stage = name
        self.notify(name, "启动中")
        return _spawn_in_job(self.job, args, env)

    def _alive(self, name):
        import win32event
        return win32event.WaitForSingleObject(self.children[name], 0) == win32event.WAIT_TIMEOUT

    def _probe(self, name, port):
        if not self._alive(name):
            raise LaunchError(f"{NAMES[name]}已退出，请检查运行环境与配置后重新启动。")
        if name == "web":
            return bool(web_health(port))
        if name == "gateway":
            data = _get(port, "/admin/status", self.env["GATEWAY_API_KEY"])
            return isinstance(data, dict) and self.expected.issubset(data.get("tools", []))
        data = _get(port, "/internal/health", self.env["RISK_SERVICE_KEY"])
        return isinstance(data, dict) and data.get("service") == name and data.get("status") == "ok"

    def ready(self, name, port):
        self.stage = name
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            self._check_cancel()
            if self._probe(name, port):
                self.notify(name, "正常")
                return
            self.cancelled.wait(.2)
        raise LaunchError(f"{NAMES[name]}启动超时，请检查端口 {port} 和运行环境。")

    def inspect(self, first=False):
        """就绪须由网页通过网关发现预期工具。运行中另核对每个自有进程的存活。"""
        failed = []
        if self.external:
            web = bool(web_health(self.web_port))
            self.notify("web", "正常" if web else "异常")
            if not web:
                raise LaunchError("原有工作台已停止。退出启动器后可重新双击启动。")
        else:
            for name, port in {**self.ports, "gateway": self.gateway_port, "web": self.web_port}.items():
                self.stage = name
                try:
                    ok = self._probe(name, port)
                except LaunchError:
                    ok = False
                self.notify(name, "正常" if ok else "异常")
                if not ok:
                    failed.append(name)
        self.stage = "gateway"
        status = _get(self.web_port, "/api/gateway/status", timeout=5)
        if not isinstance(status, dict) or not isinstance(status.get("services"), list):
            self.notify("gateway", "异常")
            raise LaunchError("网页无法连接 MCP 网关，请检查服务状态。")
        rows = {s["name"]: s for s in status["services"]}
        for name in self.ports:
            item = rows.get(name, {})
            if item.get("status") != "online":
                self.notify(name, "异常")
                failed.append(name)
            elif self.external:
                self.notify(name, "正常")
        if failed:
            self.stage = failed[0]
            raise LaunchError("、".join(NAMES[k] for k in dict.fromkeys(failed)) + "暂不可用。")
        if first:
            tools = _get(self.web_port, "/api/gateway/tools", timeout=12)
            if not isinstance(tools, list) or not self.expected.issubset(t["name"] for t in tools):
                raise LaunchError("工作台尚未发现配置中的业务工具，请检查 MCP 网关。")
        self.notify("gateway", "正常")

    def busy(self) -> bool | None:
        if self.job is None or "web" not in self.children or not self._alive("web"):
            return False
        health = web_health(self.web_port)
        # 超时与空闲需要区分。网页仍在运行却无法确认时，交由窗口提示。
        return health.get("busy") if health else None

    def close(self):
        if self.job is None:
            return
        import win32job

        job, self.job = self.job, None
        try:
            win32job.TerminateJobObject(job, 0)
            until = time.monotonic() + 8
            while win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]:
                if time.monotonic() >= until:
                    break
                time.sleep(.05)
        finally:
            job.Close()
            for handle in self.children.values():
                handle.Close()
            self.children.clear()
