"""Exercise the compiled helper over loopback without joining a tailnet."""
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from core.tsnet_bridge import TsnetHelperClient, TsnetHelperConfig


EXE = Path(__file__).resolve().parents[1] / "net_engine/windows/dist/edca-link.exe"


@unittest.skipUnless(EXE.is_file(), "Build edca-link.exe first")
class TestCompiledHelper(unittest.TestCase):
    def test_mock_roundtrip(self):
        with socket.socket() as ipc, socket.socket() as proto:
            for sock in (ipc, proto):
                sock.bind(("127.0.0.1", 0))
            ipc_port, proto_port = ipc.getsockname()[1], proto.getsockname()[1]
        with tempfile.TemporaryDirectory() as state:
            cfg = TsnetHelperConfig(EXE, Path(state), ipc_port=ipc_port,
                                    proto_port=proto_port, mock_mode=True)
            client = TsnetHelperClient(cfg)
            try:
                self.assertEqual(client.launch()["mode"], "mock")
                other = TsnetHelperClient(TsnetHelperConfig(EXE, Path(state), ipc_port=ipc_port))
                with self.assertRaisesRegex(RuntimeError, "401"):
                    other.status()
                self.assertEqual(client.start_engine()["state"], "running")
                self.assertTrue(client.peers()["peers"])
                result = client.ping_peer(f"http://127.0.0.1:{proto_port}/edca-proto/echo")
                self.assertTrue(result["ok"] and result["simulated"])
                self.assertEqual(result["status_code"], 200)
                with self.assertRaisesRegex(RuntimeError, "47821"):
                    client.ping_peer("http://127.0.0.1:47821/edca-proto/echo")
                self.assertEqual(client.stop_engine()["state"], "stopped")
            finally:
                client.shutdown()
            self.assertFalse(client.is_running())

    def test_dynamic_ipc_port_and_stale_pid_cleanup(self):
        with socket.socket() as proto:
            proto.bind(("127.0.0.1", 0))
            proto_port = proto.getsockname()[1]
        with tempfile.TemporaryDirectory() as state:
            first = TsnetHelperClient(TsnetHelperConfig(EXE, Path(state), ipc_port=0,
                                                        proto_port=proto_port, mock_mode=True))
            second = TsnetHelperClient(TsnetHelperConfig(EXE, Path(state), ipc_port=0,
                                                         proto_port=proto_port, mock_mode=True))
            try:
                self.assertEqual(first.launch()["mode"], "mock")
                self.assertGreater(first.config.ipc_port, 0)
                self.assertTrue(first.is_running())
                # Simulate previous daemon dying without calling shutdown():
                # launching a second client on the same state_dir must clean up first.
                self.assertEqual(second.launch()["mode"], "mock")
                self.assertGreater(second.config.ipc_port, 0)
                self.assertFalse(first.is_running())
                self.assertTrue(second.is_running())
            finally:
                second.shutdown()
                first.shutdown()

    @unittest.skipUnless(os.name == "nt", "Windows parent-pid watcher test")
    def test_parent_pid_exit_terminates_helper(self):
        with socket.socket() as ipc, socket.socket() as proto:
            for sock in (ipc, proto):
                sock.bind(("127.0.0.1", 0))
            ipc_port, proto_port = ipc.getsockname()[1], proto.getsockname()[1]
        with tempfile.TemporaryDirectory() as state:
            spawner = (
                "import os, subprocess, sys; "
                "env = os.environ.copy(); env['EDCA_TSNET_IPC_TOKEN'] = 'tok'; "
                f"p = subprocess.Popen([{str(EXE)!r}, '--state-dir', {state!r}, "
                f"'--ipc-port', '{ipc_port}', '--proto-port', '{proto_port}', "
                "'--parent-pid', str(os.getpid()), '--mock-mode'], env=env, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000); "
                "print(p.pid, flush=True)"
            )
            out = subprocess.check_output([sys.executable, "-c", spawner], text=True).strip()
            helper_pid = int(out)
            deadline = time.time() + 5.0
            alive = True
            while time.time() < deadline:
                res = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {helper_pid}", "/NH"],
                    capture_output=True, text=True, check=False,
                )
                if str(helper_pid) not in res.stdout:
                    alive = False
                    break
                time.sleep(0.15)
            self.assertFalse(alive, f"edca-link.exe PID {helper_pid} survived after parent exit")
