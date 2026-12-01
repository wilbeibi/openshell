"""Regression tests for deleting a task after its control host reboots (Linux)."""

import json
import socket
import tempfile
import unittest
import uuid
from pathlib import Path

from driver import BOOT_ID, manager_needs_shutdown


class ManagerSocketTest(unittest.TestCase):
    def test_refused_socket_needs_proof_of_a_different_boot(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            task = Path(tmp)
            with socket.socket(socket.AF_UNIX) as manager:
                manager.bind(str(task / "manager.sock"))
                manager.listen()
            for settings in ({}, {"manager_boot_id": BOOT_ID.read_text().strip()}):
                with self.subTest(settings=settings):
                    (task / "session.json").write_text(json.dumps(settings))
                    with self.assertRaises(ConnectionRefusedError):
                        manager_needs_shutdown(task)
            (task / "session.json").write_text('{"manager_boot_id": "invalid"}')
            with self.assertRaises(ValueError):
                manager_needs_shutdown(task)
            (task / "session.json").write_text(
                json.dumps({"manager_boot_id": str(uuid.uuid4())})
            )
            self.assertFalse(manager_needs_shutdown(task))

    def test_live_manager_is_contacted_even_after_a_boot_change(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            task = Path(tmp)
            (task / "session.json").write_text(
                json.dumps({"manager_boot_id": str(uuid.uuid4())})
            )
            with socket.socket(socket.AF_UNIX) as manager:
                manager.bind(str(task / "manager.sock"))
                manager.listen()
                self.assertTrue(manager_needs_shutdown(task))


if __name__ == "__main__":
    unittest.main()
