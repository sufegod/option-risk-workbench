"""管理进程独立启动、低频诊断及异常边界。实际 Windows 服务由 tools.regression.check_m32_launcher 复演。"""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from riskapp.runtime.launcher import manager as launcher
from riskapp.runtime.launcher.runtime import management_log, start_manager
from riskapp.runtime.launcher.stack import web_health


@skipUnless(sys.platform == "win32", "仅 Windows 桌面")
class LaunchTests(TestCase):
    @patch("riskapp.runtime.launcher.manager.main")
    @patch("riskapp.runtime.launcher.manager.start_manager")
    def test_only_entry_forks_and_does_not_pass_arbitrary_arguments(self, spawn, main):
        with patch.object(sys, "argv", ["launcher.pyw", "--from-vbs", "irrelevant"]):
            launcher.desktop()
        main.assert_not_called()
        command = spawn.call_args.args[0]
        self.assertNotIn("irrelevant", command)
        self.assertEqual(command[-2:], ["--manager", "--from-vbs"])
        with patch.object(sys, "argv", [*command, "--breakaway"]):
            launcher.desktop()
        main.assert_called_once_with(source="vbs", launch="breakaway")
        spawn.assert_called_once()

    @patch("subprocess.Popen")
    def test_parent_job_denied_logged_fallback_no_inherited_io(self, popen):
        denied = PermissionError()
        denied.winerror = 5
        popen.side_effect = [denied, "ok"]
        self.assertEqual(start_manager(["pythonw.exe", "--manager"], "."), "ok")
        first, second = popen.call_args_list
        self.assertTrue(first.kwargs["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB)
        self.assertFalse(second.kwargs["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB)
        self.assertEqual(second.args[0][-1], "--inherited")
        for call in (first, second):
            self.assertTrue(call.kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP)
            self.assertTrue(call.kwargs["close_fds"])
            for key in ("stdin", "stdout", "stderr"):
                self.assertEqual(call.kwargs[key], subprocess.DEVNULL)

    @patch("subprocess.Popen", side_effect=FileNotFoundError)
    def test_missing_executable_not_retried(self, popen):
        with self.assertRaises(FileNotFoundError):
            start_manager(["missing"], ".")
        popen.assert_called_once()

    def test_crash_recovery_identity_redaction_and_normal_cleanup(self):
        with TemporaryDirectory() as directory:
            log = Path(directory, "launcher.log")
            marker = Path(directory, "launcher-53211.run")
            with self.assertRaises(RuntimeError), management_log(log, 53211, "secret1", "secret2"):
                previous = marker.read_text("ascii")
                raise RuntimeError("secret3")
            self.assertTrue(marker.exists())
            with management_log(log, 53211, "vbs", "inherited"):
                self.assertNotEqual(previous, marker.read_text("ascii"))
            self.assertFalse(marker.exists())
            marker.write_text("secret4\nforged", encoding="ascii")
            with management_log(log, 53211, "launcher.pyw", "breakaway"):
                pass
            text = log.read_text("utf-8")
            self.assertIn("管理异常退出 type=RuntimeError", text)
            self.assertIn(f"上轮缺少正常退出记录 run/pid={previous}", text)
            self.assertIn("上级环境拒绝独立启动", text)
            self.assertIn(f"pid={os.getpid()} ppid={os.getppid()}", text)
            self.assertIn("parent_job=", text)
            self.assertEqual(text.count("管理正常退出"), 2)
            self.assertNotRegex(text, "secret|forged")

    def test_log_and_marker_unavailable_do_not_prevent_work(self):
        with TemporaryDirectory() as directory:
            bad = Path(directory, "file")
            bad.touch()
            with management_log(bad / "launcher.log", 50001, "api", "direct") as log:
                log.info("管理存活")
            self.assertTrue(bad.is_file())

    def test_long_busy_no_window_does_not_imply_stop(self):
        # 主循环每次前进一分钟，覆盖 1 小时。对实际忙碌任务的验证另用独立进程。
        import win32event
        manager = launcher.Manager(None, None, 50750, 50751, Mock(), Mock(), ".", None)
        manager.stack = Mock(external=False, last_busy=True)
        manager._show = manager._start = Mock()
        manager.rows = {}
        manager.state = "ready"
        manager.message = launcher.BUSY
        manager.next_check = 0
        manager._submit = Mock()
        now = 0

        def tick(*_):
            nonlocal now
            now += 60
            if now >= 3600:
                manager.done = True
            return win32event.WAIT_TIMEOUT

        with (patch.object(win32event, "WaitForSingleObject", side_effect=tick),
              patch("riskapp.runtime.launcher.manager.time.monotonic", side_effect=lambda: now)):
            manager.run()
        self.assertEqual(manager.log.info.call_count, 12)
        self.assertTrue(all(call.args[1:] == ("ready", False, "idle", True)
                            for call in manager.log.info.call_args_list))
        self.assertTrue(all(call.args[0] == "inspect" for call in manager._submit.call_args_list))
        manager.stack.close.assert_not_called()
        manager.pool.shutdown()


class HealthTests(TestCase):
    @patch("riskapp.runtime.launcher.stack._get")
    def test_non_boolean_health_is_not_logged_or_interpreted_as_idle(self, get):
        for busy in ("forged", [], 0):
            get.return_value = {"service": "option-risk-web", "status": "ok", "busy": busy}
            self.assertIsNone(web_health(52000)["busy"])
