import io
import signal
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from scripts import demo


class DemoLauncherTests(unittest.TestCase):
    def test_log_probe_ignores_previous_startup(self):
        marker = b"registered worker"
        with TemporaryDirectory() as folder:
            log = Path(folder) / "agent.log"
            previous = marker + b"\n"
            log.write_bytes(previous)
            service = demo.Service("agent", Mock(), log, len(previous))

            self.assertFalse(demo.logged(service, marker))
            with log.open("ab") as stream:
                stream.write(marker)
            self.assertTrue(demo.logged(service, marker))

    def test_failure_names_the_service_and_its_log(self):
        process = Mock()
        process.poll.return_value = 2
        service = demo.Service("n8n", process, Path("private/n8n.log"), 0)
        probe = Mock(return_value=True)

        with self.assertRaisesRegex(RuntimeError, r"n8n exited \(2\).*private/n8n.log"):
            demo.wait_ready(service, [service], "HTTP health", probe)
        probe.assert_not_called()

    def test_shutdown_targets_only_managed_groups_and_escalates(self):
        process = Mock(pid=420)
        process.wait.side_effect = [TimeoutExpired("test", 8), 0]
        service = demo.Service("worker", process, Path("private/worker.log"), 0)
        with patch.object(demo.os, "killpg") as kill:
            demo.stop_services([service])
        self.assertEqual([entry.args for entry in kill.call_args_list],
                         [(420, signal.SIGTERM), (420, signal.SIGKILL)])

    def test_optional_browser_failure_does_not_abort_demo(self):
        with patch.object(demo.webbrowser, "open", side_effect=OSError) as open_url:
            with redirect_stderr(io.StringIO()) as error:
                demo.open_dashboard()
        open_url.assert_called_once_with(demo.DASHBOARD_URL)
        self.assertIn("Could not open", error.getvalue())
