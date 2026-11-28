import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline import web_control as control


class LifecycleTests(unittest.TestCase):
    def test_start_health_restart_and_authenticated_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / ".rp" / "ui" / "state.json"
            with socket.socket() as probe:
                probe.bind((control.HOST, 0))
                port = probe.getsockname()[1]
            with patch.object(control, "project_python", return_value=Path(sys.executable)):
                self.assertEqual(control.main(["start", "--root", directory, "--port", str(port)]), 0)
            try:
                original = control.load_state(state_path)
                self.assertTrue(control.matching_server(original))
                self.assertEqual(control.main(["start", "--root", directory]), 0)
                self.assertEqual(control.load_state(state_path), original)
                wrong = {**original, "token": "wrong-token"}
                control.save_state(state_path, wrong)
                try:
                    self.assertEqual(control.main(["stop", "--root", directory]), 1)
                    self.assertTrue(control.matching_server(original))
                finally:
                    control.save_state(state_path, original)
            finally:
                self.assertEqual(control.main(["stop", "--root", directory]), 0)
            self.assertFalse(state_path.exists())
            self.assertEqual(control.main(["stop", "--root", directory]), 0)

    def test_occupied_port_fails_without_creating_state(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as listener:
            listener.bind((control.HOST, 0))
            listener.listen()
            port = listener.getsockname()[1]
            with patch.object(control, "project_python", side_effect=AssertionError):
                self.assertEqual(control.main(["start", "--root", directory, "--port", str(port)]), 1)
            self.assertFalse((Path(directory) / ".rp/ui/state.json").exists())

    def test_stale_instance_never_receives_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            control.save_state(path, {"port": 8765, "instance": "ours", "token": "secret"})
            with patch.object(control, "request", return_value=(
                200, {"service": "research-pipeline", "instance": "another"}
            )) as request:
                control.stop(path)
            request.assert_called_once_with(8765, "/api/health")
