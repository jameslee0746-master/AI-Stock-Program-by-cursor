"""Fake Host IPC tests for Stage3.3D-9.8.

Uses two real Windows processes and Named Pipes. Never creates QAxWidget,
never initializes KHOpenAPI, and never calls SendOrder or CommRqData.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from tools.daily_collector.call_budget import PersistentCallBudget, delete_test_registry_key, provision_first_install
try:
    from tests.ocx_host_protocol_helper import send_protocol_probe
except ImportError:
    from ocx_host_protocol_helper import send_protocol_probe
from tools.ocx_host.ipc import IpcError, connect_pipe
from tools.ocx_host.parent import FakeHostParent, HostLaunchError, IpcBlockedError
from tools.ocx_host.protocol import PROTOCOL_VERSION, ProtocolError

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0, mono_ms: int = 10_000_000) -> None:
        self.now = start
        self._mono = int(mono_ms)
        self._boot = "boot-d98-1"

    def __call__(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.now

    def mono_ms(self) -> int:
        return int(self._mono)

    def boot_id(self) -> str:
        return self._boot

    def advance(self, sec: float) -> None:
        self.now += sec
        self._mono += int(round(sec * 1000.0))


class OcxHostIpcTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "daily_bars"
        self.protected = Path(self._tmp.name) / "protected_anchor"
        self.work = Path(self._tmp.name) / "host_work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.registry_key = r"Software\CursorAI\DailyCollectorTest_" + Path(self._tmp.name).name
        self.clock = FakeClock()
        self.parent: Optional[FakeHostParent] = None
        provision_first_install(
            self.root / "state" / "rate_ledger",
            self.protected,
            self.clock,
            confirmed=True,
            new_machine=True,
            quiet_hold_sec=0.0,
            registry_key=self.registry_key,
        )
        self.budget = PersistentCallBudget(
            self.root / "state" / "rate_ledger",
            protected_root=self.protected,
            registry_key=self.registry_key,
            clock=self.clock,
            quiet_hold_sec=0.0,
            min_interval_sec=0.0,
            max_per_second=10,
            max_per_minute=200,
            max_per_hour=300,
            max_attempts_per_stock=20,
        )

    def tearDown(self) -> None:
        if self.parent is not None:
            try:
                self.parent.kill_host(operator_approved=True)
            except Exception:
                pass
            try:
                self.parent.host_shutdown_confirmed = True
                self.parent.pending_request_id = None
                self.parent.pending_tr = None
                if self.parent.state == "TR_PENDING":
                    self.parent.state = "BLOCKED"
                self.parent.close()
            except Exception:
                pass
        if os.name == "nt":
            import ctypes

            for path in Path(self._tmp.name).rglob("*"):
                if path.is_file():
                    ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x80)
        delete_test_registry_key(self.registry_key)
        self._tmp.cleanup()

    def _parent(self, timeout_sec: float = 2.0) -> FakeHostParent:
        self.parent = FakeHostParent(
            budget=self.budget,
            allowed_stock_codes=["005930"],
            work_dir=self.work,
            timeout_sec=timeout_sec,
            python_exe=PYTHON,
        )
        return self.parent

    def _ready_parent(self, **start_kw: Any) -> FakeHostParent:
        parent = self._parent(timeout_sec=float(start_kw.pop("timeout_sec", 2.0)))
        parent.start_host(**start_kw)
        parent.prepare_mock_session()
        return parent

    def _envelope(self, parent: FakeHostParent, command: str, payload: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
        parent.sequence += 1
        message = {
            "protocol_version": PROTOCOL_VERSION,
            "command": command,
            "command_id": "cmd-" + uuid.uuid4().hex[:16],
            "request_id": "req-" + uuid.uuid4().hex[:12],
            "session_id": parent.session_id,
            "sequence": parent.sequence,
            "nonce": parent.nonce,
            "payload": payload,
        }
        message.update(overrides)
        return message

    def test_d98_01_parent_and_host_connect(self) -> None:
        parent = self._parent()
        host_pid = parent.start_host()
        self.assertGreater(host_pid, 0)
        self.assertNotEqual(host_pid, os.getpid())
        self.assertEqual(parent.state, "CONNECTED")
        self.assertIsNotNone(parent.proc)
        self.assertIsNone(parent.proc.poll())

    def test_d98_02_host_status(self) -> None:
        parent = self._parent()
        parent.start_host()
        status = parent.host_status()
        self.assertTrue(status["ok"])
        self.assertTrue(status["payload"]["fake"])
        self.assertEqual(status["payload"]["host_pid"], parent.host_pid)

    def test_d98_03_normal_command_roundtrip(self) -> None:
        parent = self._ready_parent()
        reply = parent.request_opt10081(
            request_id="req-d98-ok",
            stock_code="005930",
            base_date="20261218",
        )
        self.assertEqual(reply["command"], "TR_RESPONSE")
        self.assertEqual(reply["request_id"], "req-d98-ok")
        self.assertEqual(reply["payload"]["rows"][0]["종목코드"], "005930")
        self.assertEqual(reply["payload"]["trading_value_unit_status"], "PROVISIONAL")
        journal = self.budget.journal_path.read_text(encoding="utf-8")
        self.assertIn("TR_INTENT", journal)
        self.assertIn("TR_RESULT", journal)
        self.assertLess(journal.find("TR_INTENT"), journal.find("TR_RESULT"))
        self.assertEqual(parent.state, "MOCK_CONFIRMED")

    def test_d98_04_disallowed_command_blocked(self) -> None:
        parent = self._parent()
        parent.start_host()
        reply = send_protocol_probe(parent, self._envelope(parent, "HOST_STATUS", {}))
        self.assertTrue(reply["ok"])
        bad = self._envelope(parent, "HOST_STATUS", {})
        bad["command"] = "ACCOUNT_QUERY"
        reply = send_protocol_probe(parent, bad)
        self.assertFalse(reply["ok"])
        self.assertIn("forbidden", str(reply.get("error")))

    def test_d98_05_sendorder_blocked(self) -> None:
        parent = self._parent()
        parent.start_host()
        bad = self._envelope(parent, "HOST_STATUS", {})
        bad["command"] = "SendOrder"
        reply = send_protocol_probe(parent, bad)
        self.assertFalse(reply["ok"])
        self.assertIn("SendOrder", str(reply.get("error")))

    def test_d98_06_dynamic_call_blocked(self) -> None:
        parent = self._parent()
        parent.start_host()
        bad = self._envelope(parent, "HOST_STATUS", {})
        bad["command"] = "dynamicCall"
        bad["payload"] = {"signature": "SendOrder(QString)"}
        reply = send_protocol_probe(parent, bad)
        self.assertFalse(reply["ok"])

    def test_d98_07_wrong_session_id_rejected(self) -> None:
        parent = self._parent()
        parent.start_host()
        bad = self._envelope(parent, "HOST_STATUS", {}, session_id="sess-wrong-session")
        reply = send_protocol_probe(parent, bad)
        self.assertFalse(reply["ok"])
        self.assertIn("session_id", str(reply.get("error")))

    def test_d98_08_wrong_nonce_rejected(self) -> None:
        parent = self._parent()
        parent.start_host()
        bad = self._envelope(parent, "HOST_STATUS", {}, nonce="wrongnoncevalue1")
        reply = send_protocol_probe(parent, bad)
        self.assertFalse(reply["ok"])
        self.assertIn("nonce", str(reply.get("error")))

    def test_d98_09_stale_sequence_rejected(self) -> None:
        parent = self._parent()
        parent.start_host()
        stale = self._envelope(parent, "HOST_STATUS", {}, sequence=1)
        reply = send_protocol_probe(parent, stale)
        self.assertFalse(reply["ok"])
        self.assertIn("sequence", str(reply.get("error")))

    def test_d98_10_duplicate_command_id_rejected(self) -> None:
        parent = self._parent()
        parent.start_host()
        first = self._envelope(parent, "HOST_STATUS", {})
        reply = send_protocol_probe(parent, first)
        self.assertTrue(reply["ok"])
        second = self._envelope(parent, "HOST_STATUS", {}, command_id=first["command_id"])
        reply = send_protocol_probe(parent, second)
        self.assertFalse(reply["ok"])
        self.assertIn("command_id", str(reply.get("error")))

    def test_d98_11_host_response_delay_blocks(self) -> None:
        parent = self._parent(timeout_sec=0.4)
        parent.start_host(delay_sec=2.0)
        parent.prepare_mock_session()
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-delay",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        journal = self.budget.journal_path.read_text(encoding="utf-8")
        self.assertIn("TR_INTENT", journal)
        self.assertNotIn('"fetch_status":"OK"', journal.replace(" ", ""))
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-delay-retry",
                stock_code="005930",
                base_date="20261218",
            )

    def test_d98_12_ipc_disconnect_blocks(self) -> None:
        parent = self._ready_parent()
        assert parent.conn is not None
        parent.conn.close()
        parent.conn = None
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-disc",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")
        journal = self.budget.journal_path.read_text(encoding="utf-8")
        self.assertIn("req-d98-disc", journal)

    def test_d98_13_host_force_kill_blocks(self) -> None:
        parent = self._ready_parent()
        assert parent.proc is not None
        parent.proc.kill()
        parent.proc.wait(timeout=2.0)
        time.sleep(0.2)
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-kill",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")

    def test_d98_14_host_kill_during_request_blocks(self) -> None:
        parent = self._parent(timeout_sec=3.0)
        parent.start_host(delay_sec=2.5)
        parent.prepare_mock_session()

        def _kill() -> None:
            time.sleep(0.4)
            if parent.proc is not None:
                parent.proc.kill()

        import threading

        killer = threading.Thread(target=_kill)
        killer.start()
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-midkill",
                stock_code="005930",
                base_date="20261218",
            )
        killer.join(timeout=3.0)
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        journal = self.budget.journal_path.read_text(encoding="utf-8")
        self.assertIn("req-d98-midkill", journal)
        self.assertNotIn("TR_RESULT", journal)

    def test_d98_15_parent_exit(self) -> None:
        work = self.work / "parent_exit"
        work.mkdir()
        script = r"""
import os, sys, time
from pathlib import Path
from tools.daily_collector.call_budget import PersistentCallBudget, provision_first_install
from tools.ocx_host.parent import FakeHostParent

class Clock:
    def wall(self): return 1700000000.0
    def mono_ms(self): return 10000000
    def boot_id(self): return "boot-parent-exit"
    def __call__(self): return self.wall()

root = Path(sys.argv[1])
protected = Path(sys.argv[2])
work = Path(sys.argv[3])
registry = sys.argv[4]
clock = Clock()
provision_first_install(root / "state" / "rate_ledger", protected, clock, confirmed=True, new_machine=True, quiet_hold_sec=0.0, registry_key=registry)
budget = PersistentCallBudget(root / "state" / "rate_ledger", protected_root=protected, registry_key=registry, clock=clock, quiet_hold_sec=0.0, min_interval_sec=0.0)
parent = FakeHostParent(budget=budget, allowed_stock_codes=["005930"], work_dir=work, timeout_sec=2.0)
pid = parent.start_host()
Path(sys.argv[5]).write_text(str(pid), encoding="utf-8")
os._exit(0)
"""
        marker = work / "host.pid"
        proc = subprocess.run(
            [PYTHON, "-X", "utf8", "-c", script, str(self.root / "pexit"), str(self.protected / "pexit"), str(work), self.registry_key + "_pexit", str(marker)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        host_pid = int(marker.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 5.0
        alive = True
        while time.monotonic() < deadline:
            handle_alive = False
            if os.name == "nt":
                import ctypes

                handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, host_pid)
                if handle:
                    ctypes.windll.kernel32.CloseHandle(handle)
                    handle_alive = True
            alive = handle_alive
            if not alive:
                break
            time.sleep(0.1)
        self.assertFalse(alive)
        delete_test_registry_key(self.registry_key + "_pexit")

    def test_d98_16_duplicate_host_blocked(self) -> None:
        parent = self._parent()
        parent.start_host()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        second = subprocess.Popen(
            [
                PYTHON,
                "-X",
                "utf8",
                "-m",
                "tools.ocx_host",
                "--fake",
                "--pipe",
                r"\\.\pipe\cursorai_ocx_host_dup",
                "--lock-file",
                str(self.work / "host.lock"),
                "--allow-stock",
                "005930",
            ],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert second.stdin is not None
        second.stdin.write(b"0123456789abcdef01234567\n")
        second.stdin.close()
        rc = second.wait(timeout=5)
        self.assertNotEqual(rc, 0)
        err = (second.stderr.read() if second.stderr else b"").decode("utf-8", errors="replace")
        self.assertIn("duplicate host", err)
        for stream in (second.stdout, second.stderr, second.stdin):
            if stream is not None:
                stream.close()

    def test_d98_17_tr_response_request_id_mismatch_blocked(self) -> None:
        parent = self._ready_parent(tamper="request_id")
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-rid",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")
        journal = self.budget.journal_path.read_text(encoding="utf-8")
        self.assertIn("TR_INTENT", journal)
        self.assertNotIn("TR_RESULT", journal)

    def test_d98_18_rq_name_mismatch_blocked(self) -> None:
        parent = self._ready_parent(tamper="rq_name")
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-rq",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")

    def test_d98_19_request_without_budget_blocked(self) -> None:
        parent = self._ready_parent()
        with self.assertRaises(ProtocolError):
            parent.request_opt10081(
                request_id="req-d98-nobudget",
                stock_code="005930",
                base_date="20261218",
                reserve_budget=False,
            )
        raw = self._envelope(
            parent,
            "OPT10081_REQUEST",
            {
                "stock_code": "005930",
                "base_date": "20261218",
                "adjust_flag": "1",
                "rq_name": "주식일봉차트조회_abcd1234",
                "screen_no": "7101",
                "tr_code": "opt10081",
                "prev_next": 0,
                "reservation_id": "",
            },
            request_id="req-d98-nobudget",
        )
        reply = send_protocol_probe(parent, raw)
        self.assertFalse(reply["ok"])
        journal = self.budget.journal_path.read_text(encoding="utf-8")
        self.assertNotIn("req-d98-nobudget", journal)

    def test_d98_20_unclear_ipc_response_keeps_blocked(self) -> None:
        parent = self._ready_parent(unclear_response=True)
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-unclear",
                stock_code="005930",
                base_date="20261218",
            )
        self.assertEqual(parent.state, "BLOCKED")
        self.assertTrue(parent.manual_recovery_required)
        with self.assertRaises(IpcBlockedError):
            parent.request_opt10081(
                request_id="req-d98-unclear-retry",
                stock_code="005930",
                base_date="20261218",
            )
        journal = self.budget.journal_path.read_text(encoding="utf-8")
        self.assertIn("req-d98-unclear", journal)
        self.assertNotIn("TR_RESULT", journal)

    def test_d98_host_start_failure(self) -> None:
        parent = self._parent()
        with self.assertRaises(HostLaunchError):
            parent.start_host(fail_start=True)

    def test_d98_ipc_connect_failure(self) -> None:
        with self.assertRaises(IpcError):
            connect_pipe(r"\\.\pipe\cursorai_ocx_host_missing", b"0123456789abcdef", timeout_sec=0.4)

    def test_d98_parent_modules_have_no_vault_or_ocx(self) -> None:
        host_root = ROOT / "tools" / "ocx_host"
        for path in host_root.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                    self.assertFalse(any("daily_guard" in name or "PyQt5" in name or "QAxWidget" in name for name in names))
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertNotIn("daily_guard", mod)
                    self.assertNotIn("PyQt5", mod)
                    self.assertFalse(any(alias.name == "QAxWidget" for alias in node.names))
        parent = self._parent()
        parent.start_host()
        self.assertFalse(hasattr(parent, "ocx"))
        self.assertFalse(hasattr(parent, "_vault"))
        self.assertNotIn("_VAULT", parent.__dict__)


if __name__ == "__main__":
    unittest.main()
