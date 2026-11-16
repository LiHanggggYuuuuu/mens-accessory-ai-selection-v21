import socket
import tempfile
import unittest
from pathlib import Path
from backend.launcher import preflight


class LauncherTests(unittest.TestCase):
    def test_missing_build_and_occupied_port_are_actionable(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            with self.assertRaisesRegex(RuntimeError,'pnpm build'):
                preflight(8787,dist)
            (dist/'index.html').write_text('ok')
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0))
                with self.assertRaisesRegex(RuntimeError,'端口'):
                    preflight(sock.getsockname()[1],dist)
