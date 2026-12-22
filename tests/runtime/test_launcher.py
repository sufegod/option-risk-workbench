"""启动器的环境、身份、就绪及退出判断，无需实际桌面或厂商连接。"""

import asyncio
import logging
import sys
import threading
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from riskapp.app import health
from riskapp.runtime.launcher.stack import ROOT, DesktopStack, LaunchError, web_health


class StackTests(TestCase):
    def setUp(self):
        self.stack = DesktopStack(ROOT / "config/gateway.yaml", 58775, 58776, Mock(), threading.Event())

    def test_health_distinguishes_idle_running_and_configuration_change(self):
        lock = asyncio.Lock()
        state = SimpleNamespace(workers=set(), configuration_lock=lock)
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        self.assertEqual(asyncio.run(health(request)),
                         {"service": "option-risk-web", "status": "ok", "busy": False})
        worker = Future()
        state.workers.add(worker)
        self.assertTrue(asyncio.run(health(request))["busy"])
        worker.set_result(True)
        self.assertFalse(asyncio.run(health(request))["busy"])
        asyncio.run(lock.acquire())
        self.assertTrue(asyncio.run(health(request))["busy"])

    @patch("riskapp.runtime.launcher.stack._get")
    def test_unrelated_http_listener(self, get):
        for reply in (None, [], {"status": "ok"}, {"status": "ok", "service": "other"}):
            get.return_value = reply
            self.assertIsNone(web_health(self.stack.web_port))

    def test_bad_ports_and_cancellation(self):
        self.stack.web_port = self.stack.gateway_port
        with self.assertRaisesRegex(LaunchError, "不可重复"):
            self.stack._prepare()
        self.stack.cancelled.set()
        with self.assertRaisesRegex(LaunchError, "取消"):
            self.stack._check_cancel()

    @patch("riskapp.runtime.launcher.stack._get")
    def test_external_stack_missing_tool_is_not_ready(self, get):
        self.stack.external = True
        self.stack.expected = {"risk__assess_market"}
        get.side_effect = [{"service": "option-risk-web", "status": "ok"}, {"services": []}, []]
        with self.assertRaisesRegex(LaunchError, "业务工具"):
            self.stack.inspect(first=True)
        self.stack.close()
        self.assertIsNone(self.stack.job)

    def test_health_timeout_is_not_idle(self):
        self.stack.children["web"] = object()
        self.stack.job = object()
        with patch.object(self.stack, "_alive", return_value=True), patch(
                "riskapp.runtime.launcher.stack.web_health", return_value=None):
            self.assertIsNone(self.stack.busy())


@skipUnless(sys.platform == "win32", "仅 Windows 桌面")
class LauncherTests(TestCase):
    def setUp(self):
        from riskapp.runtime.launcher.manager import Manager
        from riskapp.runtime.launcher.window import Launcher

        self.window = object.__new__(Launcher)
        self.window.root = Mock()
        self.window._request = Mock()
        self.manager = object.__new__(Manager)
        self.manager.state = "ready"
        self.manager.stack = Mock(external=False)
        self.manager.pending = None
        self.manager.done = False
        self.manager._change = Mock()
        self.manager._start = Mock()
        self.manager._show = Mock()
        self.manager._send = Mock()
        self.manager.log = Mock()

        def immediate(action, work):
            future = Future()
            future.set_result(work())
            self.manager._completed(action, future)

        self.manager._submit = immediate

    def test_closing_a_window_never_requests_stop(self):
        self.window._close_window()
        self.window.root.destroy.assert_called_once()
        self.window._request.assert_called_once_with("detach")

    def test_stale_busy_message_clears_only_after_return_to_idle(self):
        from riskapp.runtime.launcher.manager import BUSY
        self.manager.message = BUSY
        self.manager.stack.busy.side_effect = [True, None, False]
        self.assertFalse(self.manager._inspect())
        self.assertFalse(self.manager._inspect())
        self.assertTrue(self.manager._inspect())

    @patch("tkinter.messagebox.askyesno", side_effect=[False, True])
    def test_only_explicit_stop_asks_for_confirmation(self, confirm):
        self.window.stop()
        self.window._request.assert_not_called()
        self.assertEqual(confirm.call_args.kwargs["default"], "no")
        self.window.stop()
        self.window._request.assert_called_once_with("stop")

    def test_external_services_are_never_stopped_or_restarted(self):
        self.manager.stack.external = True
        for action in ("stop", "restart"):
            self.manager._finish(action, confirmed=True)
        self.manager.stack.close.assert_not_called()
        self.manager._start.assert_not_called()

    def test_busy_stack_kept_for_both_buttons(self):
        self.manager.stack.busy.return_value = True
        self.manager._finish("stop")
        self.manager._finish("restart")
        self.manager.stack.close.assert_not_called()
        self.assertFalse(self.manager.done)
        self.manager._start.assert_not_called()
        self.assertIn("任务正在运行", self.manager._change.call_args.args[1])

    def test_unknown_status_needs_confirmation_and_rechecks_busy(self):
        self.manager.stack.busy.return_value = None
        self.manager._finish("stop")
        self.manager.stack.close.assert_not_called()
        self.manager._send.assert_called_once_with("confirm", "stop")
        self.manager.stack.busy.side_effect = [None, True]
        self.manager._finish("restart")
        self.manager._finish("restart", confirmed=True)
        self.manager.stack.close.assert_not_called()
        self.manager._start.assert_not_called()
        self.manager.stack.busy.side_effect = [None, None]
        self.manager._finish("stop")
        self.manager._finish("stop", confirmed=True)
        self.manager.stack.close.assert_called_once()
        self.assertTrue(self.manager.done)

    def test_browser_failure_keeps_window_visible(self):
        self.manager.url = "http://127.0.0.1:8765/"
        self.manager.opener = Mock(side_effect=OSError)
        self.manager.open(minimize=True)
        self.manager._show.assert_called_once()
        self.manager._send.assert_not_called()
        self.assertIn(self.manager.url, self.manager._change.call_args.args[1])

    def test_log_rolls_at_256_kib_and_keeps_two_backups(self):
        from riskapp.runtime.launcher.manager import log_handler

        with TemporaryDirectory() as directory:
            path = Path(directory) / "launcher.log"
            with closing(log_handler(path)) as handler:
                self.assertEqual((handler.maxBytes, handler.backupCount), (256 * 1024, 2))
                # 两条合计超过容量，四条记录连续触发三次轮换。
                for index in range(4):
                    message = f"记录{index} " + "x" * (129 * 1024)
                    handler.handle(logging.LogRecord("test.launcher", logging.INFO, __file__, 0, message, (), None))
            self.assertEqual({p.name for p in path.parent.iterdir()},
                             {"launcher.log", "launcher.log.1", "launcher.log.2"})
            for suffix, index in (("", 3), (".1", 2), (".2", 1)):
                current = path.with_name(path.name + suffix)
                self.assertLessEqual(current.stat().st_size, 256 * 1024)
                self.assertIn(f"记录{index} ", current.read_text(encoding="utf-8"))

    @patch("riskapp.runtime.launcher.window.os.startfile")
    def test_log_button_opens_active_file_and_reports_missing_file(self, startfile):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "launcher.log"
            self.window.log_path = path
            self.window.message = Mock()
            path.write_text("启动服务", encoding="utf-8")
            startfile.side_effect = lambda target: Path(target).read_bytes()
            self.window._logfile()
            startfile.assert_called_once_with(str(path))
            self.window.message.set.assert_not_called()
            path.unlink()
            self.window._logfile()
            self.window.message.set.assert_called_once()
            self.assertIn("launcher.log", self.window.message.set.call_args.args[0])
