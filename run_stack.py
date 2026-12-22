"""一次启动本地业务服务、统一网关和网页。按 Ctrl+C 退出。"""
import argparse
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent


class LocalStack:
    def __init__(self, config="config/gateway.yaml", gateway_port=8770, web_port=8765,
                 *, key=None, db_path=None, log=None):
        self.config = Path(config).resolve()
        self.gateway_port = gateway_port
        self.web_port = web_port
        self.log = log
        self.children = {}
        self.env = os.environ.copy()
        self.env["GATEWAY_API_KEY"] = key or self.env.get("GATEWAY_API_KEY") or secrets.token_urlsafe(32)
        self.env["RISK_SERVICE_KEY"] = self.env.get("RISK_SERVICE_KEY") or secrets.token_urlsafe(32)
        self.env["GATEWAY_URL"] = f"http://127.0.0.1:{gateway_port}/mcp"
        if db_path is not None:
            self.env["RISK_DB_PATH"] = str(Path(db_path).resolve())

    def launch(self, name, *args):
        env = self.env.copy()
        if name != "web":
            for secret in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "KIMI_API_KEY", "MOONSHOT_API_KEY", "GEMINI_API_KEY"):
                env.pop(secret, None)
        if name not in {"web", "gateway"}:
            env.pop("GATEWAY_API_KEY", None)
        if name == "web":
            env.pop("RISK_SERVICE_KEY", None)
        self.children[name] = self.spawn(name, args, env)

    def spawn(self, name, args, env):
        return subprocess.Popen([sys.executable, *args], cwd=ROOT, env=env, stdout=self.log, stderr=self.log)

    def ready(self, name, port):
        end = time.monotonic() + 90
        while time.monotonic() < end:
            if self.children[name].poll() is not None:
                raise RuntimeError(f"{name} 启动失败，请检查日志及端口 {port}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.1)
        raise TimeoutError(f"{name} 在端口 {port} 未就绪")

    def service_ports(self):
        from riskapp.integrations.mcp.gateway import read_config

        from riskapp.integrations.mcp.client import SERVICE_NAMES

        # 内置进程由工作台托管。接入开关仅控制网关发现与转发，外部服务自行运行。
        return {name: urlsplit(service.url).port for name, service in
                read_config(self.config).services.items() if name in SERVICE_NAMES}

    def __enter__(self):
        ports = self.service_ports()
        all_ports = [*ports.values(), self.gateway_port]
        if self.web_port is not None:
            all_ports.append(self.web_port)
        if len(set(all_ports)) != len(all_ports):
            raise ValueError("服务、网关及网页端口须互不相同")
        for port in all_ports:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        try:
            for name, port in ports.items():
                self.launch(name, "-m", "riskapp.integrations.mcp.services", name, "--port", str(port))
            for name, port in ports.items():
                self.ready(name, port)
            self.launch("gateway", "-m", "riskapp.integrations.mcp.gateway", "--config", str(self.config),
                        "--port", str(self.gateway_port))
            self.ready("gateway", self.gateway_port)
            if self.web_port is not None:
                self.launch("web", "run.py", "--port", str(self.web_port))
                self.ready("web", self.web_port)
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        children = list(reversed(self.children.values()))
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def __exit__(self, exc_type, exc, tb):
        self.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/gateway.yaml")
    parser.add_argument("--gateway-port", type=int, default=8770)
    parser.add_argument("--web-port", type=int, default=int(os.getenv("APP_PORT", "8765")))
    args = parser.parse_args()
    try:
        with LocalStack(args.config, args.gateway_port, args.web_port):
            print(f"网页 http://127.0.0.1:{args.web_port}  |  网关 http://127.0.0.1:{args.gateway_port}/mcp",
                  flush=True)
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
