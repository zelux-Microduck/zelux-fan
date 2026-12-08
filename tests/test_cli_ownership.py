"""The service and the standalone CLI must never drive the same host concurrently."""
import contextlib
import io
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_socket_contract import fanctl


class CliOwnershipTests(unittest.TestCase):
    def test_set_uses_daemon_socket_without_loading_another_controller(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as listener:
            endpoint = str(Path(tmp) / "fan.sock")
            listener.bind(endpoint)
            listener.listen()
            listener.settimeout(2)
            received = []

            def serve_one():
                conn, _ = listener.accept()
                with conn, conn.makefile("rwb") as stream:
                    received.append(json.loads(stream.readline()))
                    stream.write(b'{"ok":true,"instance_id":"main"}\n')
                    stream.flush()

            worker = threading.Thread(target=serve_one)
            worker.start()
            try:
                with patch.object(fanctl, "load_config", return_value={"fan": {"socket": endpoint}}), \
                     patch.object(fanctl, "Controller", side_effect=AssertionError("second controller")), \
                     contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(fanctl.main(["--set", "0", "45"]), 0)
                    self.assertEqual(json.loads(out.getvalue())["instance_id"], "main")
            finally:
                worker.join(3)
            self.assertEqual(received, [{"op": "set", "index": 0, "pct": 45}])

    def test_offline_cli_respects_output_owner_even_without_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "owner"
            with path.open("a") as lock, patch.object(fanctl, "OUTPUT_LOCK", path), \
                 patch.object(fanctl, "load_config", return_value={"fan": {"socket_enable": False}}), \
                 patch.object(fanctl, "Controller", side_effect=AssertionError("second controller")), \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                fanctl.fcntl.flock(lock, fanctl.fcntl.LOCK_EX)
                self.assertEqual(fanctl.main(["--selftest"]), 2)
                self.assertFalse(json.loads(err.getvalue())["ok"])
