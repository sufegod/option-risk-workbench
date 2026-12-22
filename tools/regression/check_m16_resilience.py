"""M16 复审补测。仅使用临时配置和模拟传输，不访问现有账户。"""
import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

from riskapp.integrations.models import client as models
from tools.support.model_admin import COMPAT, ModelAdminFixture


def concurrent_check(config: Path):
    # 子进程就绪后才计时，避免将解释器启动耗时误认成互斥等待。
    ready = config.with_suffix(".ready")
    acquired = config.with_suffix(".acquired")
    program = """
from pathlib import Path
import sys
from riskapp.integrations.models import client as models
models.ACCESS_FILE = Path(sys.argv[1])
Path(sys.argv[2]).touch()
with models.model_update():
    Path(sys.argv[3]).touch()
"""
    with models.model_update():
        child = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", program, str(config),
                                  str(ready), str(acquired)])
        deadline = time.monotonic() + 60
        while not ready.exists():
            if child.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("子进程未就绪")
            time.sleep(0.02)
        time.sleep(0.5)
        assert not acquired.exists() and child.poll() is None
    assert child.wait(timeout=15) == 0 and acquired.exists()


def check_storage(case, deny_marker: bool):
    ticket = case.post("discover", COMPAT)["session_id"]
    assert case.probe(ticket)["status"] == "passed"
    provider = case.sync(ticket)["provider"]
    saved = case.file.read_bytes()
    item = models.saved_models()[provider].models[0]
    marker = models._stale_marker(provider, item)
    assert len(case.requests) == 3
    for req in case.requests:
        assert req.url.host == "1.1.1.1"
        assert req.headers["host"] == req.extensions["sni_hostname"] == "gateway.example"

    # 只向本次写入注入故障，避免修改工作目录或真实账户的权限。
    if deny_marker:
        case.enterContext(patch.object(Path, "touch", side_effect=PermissionError))
    reason = "当前进程已禁用" if deny_marker else "已单独保存失效标记"
    with patch.object(models.os, "replace", side_effect=PermissionError):
        with case.assertRaisesRegex(models.ModelAccessError, reason):
            models._invalidate_model(provider, item)
    assert case.file.read_bytes() == saved
    if deny_marker:
        assert not marker.exists() and marker in models._changed_versions
    else:
        assert marker.stat().st_size == 0
        code = """
import sys
from pathlib import Path
from riskapp.integrations.models import client as models
models.ACCESS_FILE = Path(sys.argv[1])
models.dotenv_values = lambda *a, **kw: {}
try:
    models.resolve_selection(sys.argv[2])
except models.ModelAccessError as exc:
    assert "重新测试" in str(exc)
else:
    raise AssertionError("未阻断")
"""
        subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, str(case.file), provider],
                       timeout=60, check=True)
    with case.assertRaisesRegex(models.ModelAccessError, "重新测试"):
        models.resolve_selection(provider)
    assert len(case.requests) == 3


def main():
    if not __debug__:
        raise RuntimeError("补测须启用断言")
    for deny in (False, True):
        case = ModelAdminFixture()
        try:
            case.setUp()
            case.enterContext(patch.object(models, "_changed_versions", set()))
            if not deny:
                concurrent_check(case.file)
            check_storage(case, deny)
        finally:
            case.doCleanups()
    report = {
        "环境": "独立临时配置，厂商 HTTP 和写入错误均受控，使用真实进程和本机文件锁",
        "跨进程互斥": "父进程持锁期间子进程等待，释放后取得同一路径的锁并正常退出",
        "替换失败": "旧配置逐字节不变，空标记写入，另起 Python 进程仍拒绝过期记录",
        "替换及标记均失败": "旧配置逐字节不变，提示写入失败，当前进程禁止使用该版本",
        "传输": "两组各三次请求的连接目标均为测试 IP，原 Host 和 TLS 主机名均保留",
    }
    root = Path("var/checks")
    root.mkdir(parents=True, exist_ok=True)
    name = next(p for n in range(1, 1000) if not (p := root / f"M16_复审补测_v{n}.json").exists())
    with name.open("x", encoding="utf-8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    print(name, "通过")


if __name__ == "__main__":
    main()
