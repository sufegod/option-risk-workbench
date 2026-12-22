"""Windows 启动边界及最少运行记录。诊断失败不应影响管理进程或服务。"""

import logging
import os
import re
import subprocess
import time
import uuid
from contextlib import contextmanager, suppress
from logging.handlers import RotatingFileHandler


def start_manager(command, cwd):
    # 仅请求 Windows 允许的脱离范围。嵌套 Job 仍可能保留，不能凭创建成功断言完全独立。
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    options = {"cwd": cwd, "close_fds": True, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                   "stderr": subprocess.DEVNULL}
    try:
        return subprocess.Popen([*command, "--breakaway"], **options,
                                creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except PermissionError as exc:
        if exc.winerror != 5:
            raise
        # 策略禁止脱离时，仍允许从原环境打开已有实例，并在新管理进程注明限制。
        return subprocess.Popen([*command, "--inherited"], **options, creationflags=flags)


def _job_info():
    """虚拟环境通常还有一层引导进程。只查询 Job 归属和最近一层标志。"""
    import win32api
    import win32con
    import win32job

    parent = current = flags = "未知"
    with suppress(Exception):
        current = bool(win32job.IsProcessInJob(win32api.GetCurrentProcess(), None))
        if current:
            info = win32job.QueryInformationJobObject(None, win32job.JobObjectExtendedLimitInformation)
            flags = hex(info["BasicLimitInformation"]["LimitFlags"])
        else:
            flags = "无"
    with suppress(Exception):
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, os.getppid())
        try:
            parent = bool(win32job.IsProcessInJob(handle, None))
        finally:
            handle.Close()
    return parent, current, flags


class _QuietHandler(RotatingFileHandler):
    def handleError(self, record):
        # pythonw 无标准错误流。文件被占用、磁盘写满或轮换失败时丢弃当条记录。
        pass


def log_handler(path):
    handler = _QuietHandler(path, maxBytes=262144, backupCount=2, encoding="utf-8", delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    return handler


@contextmanager
def management_log(path, port, source, launch):
    """在取得实例锁之后、释放锁之前记录。仅保存固定字段，不读取命令行或异常正文。"""
    run = uuid.uuid4().hex[:16]
    marker = path.with_name(f"launcher-{port}.run")
    logger = logging.getLogger(f"workbench.launcher.{port}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = logging.NullHandler()
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = log_handler(path)
        handler.setFormatter(logging.Formatter(
            f"%(asctime)s  run={run}  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    start = time.monotonic()
    try:
        with suppress(OSError):
            with marker.open("rb") as stream:
                previous = stream.read(64).decode("ascii", "replace")
            identity = previous if re.fullmatch(r"[a-f0-9]{16} [0-9]{1,10}", previous) else "未知"
            logger.warning("上轮缺少正常退出记录 run/pid=%s，可能异常中断或记录失败，原因未确认。", identity)
        with suppress(OSError):
            marker.write_text(f"{run} {os.getpid()}", encoding="ascii")
        source = source if source in ("vbs", "launcher.pyw") else "api"
        launch = launch if launch in ("breakaway", "inherited") else "direct"
        logger.info("管理启动 source=%s launch=%s pid=%s ppid=%s port=%s parent_job=%s "
                    "manager_job=%s nearest_flags=%s", source, launch, os.getpid(), os.getppid(),
                    port, *_job_info())
        if launch == "inherited":
            logger.warning("上级环境拒绝独立启动，后台可能随上级作业一起结束。")
        try:
            yield logger
        except BaseException as exc:
            logger.error("管理异常退出 type=%s elapsed=%ds", type(exc).__name__, time.monotonic() - start)
            raise
        else:
            logger.info("管理正常退出 elapsed=%ds", time.monotonic() - start)
            with suppress(OSError):
                marker.unlink()
    finally:
        logger.removeHandler(handler)
        with suppress(OSError):
            handler.close()
