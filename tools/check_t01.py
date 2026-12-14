"""在当前 Python 环境启动项目，核验 T01 的两个只读接口。"""

import json
import os
import platform
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples" / "contract.json"
LOCAL_ADDRESS = re.compile(r"Uvicorn running on (http://127\.0\.0\.1:\d+)")
STARTUP_TIMEOUT = 25


def await_address(process, messages):
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        try:
            line = messages.get(timeout=0.2)
        except queue.Empty:
            if process.poll() is not None:
                raise RuntimeError(f"服务启动失败，退出码 {process.returncode}")
            continue
        match = LOCAL_ADDRESS.search(line)
        if match:
            return match.group(1)
    raise RuntimeError("等待本机监听地址超时。")


def get_json(opener, address):
    with opener.open(address, timeout=3) as response:
        if response.status != 200:
            raise RuntimeError(f"接口返回 HTTP {response.status}")
        if response.headers.get_content_type() != "application/json":
            raise RuntimeError("接口响应未声明 application/json。")
        return json.load(response)


def print_response(path, payload):
    print(f"GET {path} -> HTTP 200 {json.dumps(payload, ensure_ascii=False)}")


def verify_endpoints(address):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while True:
        try:
            health = get_json(opener, address + "/api/health")
            break
        except (URLError, TimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    if health.get("status") != "ok":
        raise ValueError("健康检查接口须返回 status=ok。")
    print_response("/api/health", health)

    expected = json.loads(SAMPLE.read_text(encoding="utf-8-sig"))
    for attempt in range(2):
        sample = get_json(opener, address + "/api/contract-example")
        if sample != expected:
            raise ValueError("契约响应与 examples/contract.json 不一致。")
        if attempt == 0:
            print_response("/api/contract-example", sample)
        else:
            print("GET /api/contract-example -> HTTP 200（第二次，完整 JSON 与样例相同）")
    request, result = sample["request"], sample["result"]
    for key in ("trace_id", "tool", "as_of", "source", "data_id"):
        if not request.get(key) or request[key] != result[key]:
            raise ValueError(f"请求和结果的 {key} 必须一致且非空。")
    if result["source"] != "simulated" or not result.get("quality_flags"):
        raise ValueError("模拟样例须注明来源及数据局限。")
    if result["alert_level"] is not None:
        raise ValueError("本例缺少分级证据，应返回空等级。")
    print("核验通过：两次完整响应均与本地样例相同，任务和快照引用一致，模拟来源、质量标记、空等级已保留。")


def stop_child(process):
    if process.poll() is not None:
        return "进程已结束"
    mode = "中断信号"
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.send_signal(signal.SIGTERM)
        process.wait(timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        mode = "终止测试子进程"
        process.kill()
        process.wait(timeout=5)
    return mode


def main():
    print("核验时间：", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    print("Python", platform.python_version(), "虚拟环境", sys.prefix != sys.base_prefix)
    print("依赖版本：", ", ".join(f"{p}={version(p)}" for p in ("fastapi", "uvicorn", "pydantic")))
    print("启动命令：当前 Python 解释器 run.py --port 0（本机动态端口）")
    with subprocess.Popen(
        [sys.executable, "run.py", "--port", "0"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    ) as process:
        messages = queue.Queue()
        server_events = []

        def capture_output():
            for line in process.stdout:
                line = line.strip()
                messages.put(line)
                if line.startswith("INFO:") and any(event in line for event in (
                    "server process", "Application startup complete", "Uvicorn running on",
                    "Shutting down", "Application shutdown complete",
                )):
                    server_events.append(line)

        reader = threading.Thread(target=capture_output, daemon=True)
        reader.start()
        try:
            verify_endpoints(await_address(process, messages))
        finally:
            mode = stop_child(process)
            reader.join(timeout=3)
            for event in server_events:
                print(event)
            print(f"测试子进程已回收，方式：{mode}，退出码：{process.returncode}")


if __name__ == "__main__":
    main()
