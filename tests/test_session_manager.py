"""Tests for session lifecycle manager."""
from __future__ import annotations

import os
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch, MagicMock

from runtime.session.state import SessionState, save_state, load_state, load_history, session_dir
from tests.session_helpers import wait_for_daemon_ready
from runtime.session.daemon import run_daemon
from runtime.session.client import send_prompt, ping_session, stop_session as client_stop, broadcast_prompt
from runtime.session.manager import _is_pid_alive, start_session, resume_session


class TestIsAlivePid(unittest.TestCase):
    def test_current_process_alive(self) -> None:
        self.assertTrue(_is_pid_alive(os.getpid()))

    def test_bogus_pid_dead(self) -> None:
        self.assertFalse(_is_pid_alive(999999999))


class _DaemonTestBase(unittest.TestCase):
    """Base class that starts daemon in a thread (mocks work across threads)."""

    def _start_daemon_thread(self, repo_root: str, name: str) -> threading.Thread:
        t = threading.Thread(target=run_daemon, args=(repo_root, name), daemon=True)
        t.start()
        wait_for_daemon_ready(t, repo_root, name)
        return t

    def _stop_daemon(self, repo_root: str, name: str, thread: threading.Thread) -> None:
        client_stop(repo_root, name)
        thread.join(timeout=5)


class TestManagerReadiness(_DaemonTestBase):
    def test_start_and_resume_wait_for_listen(self) -> None:
        for resume in (False, True):
            with self.subTest(resume=resume), tempfile.TemporaryDirectory() as tmp:
                bound = threading.Event()
                release = threading.Event()

                class DelayedSocket(socket.socket):
                    def listen(self, backlog):
                        bound.set()
                        release.wait(timeout=3)
                        super().listen(backlog)

                    def connect(self, address):
                        try:
                            super().connect(address)
                        finally:
                            # Hold listen until the first readiness probe has tried to connect.
                            release.set()

                thread = threading.Thread(target=run_daemon, args=(tmp, "race"), daemon=True)

                def launch(repo_root, name):
                    thread.start()
                    self.assertTrue(bound.wait(timeout=3))

                if resume:
                    save_state(tmp, SessionState(
                        name="race", provider="claude", status="stopped", repo_root=tmp, turn_count=2,
                    ))
                with patch.object(socket, "socket", DelayedSocket), patch(
                    "runtime.session.manager._launch_daemon", side_effect=launch
                ):
                    try:
                        state = resume_session(tmp, "race") if resume else start_session("claude", tmp, "race")
                        self.assertTrue(release.is_set())
                        self.assertEqual(state.status, "active")
                        self.assertEqual(state.pid, os.getpid())
                        self.assertEqual(state.turn_count, 2 if resume else 0)
                        self.assertEqual(load_history(tmp, "race"), [])
                        self.assertEqual(load_state(tmp, "race"), state)
                    finally:
                        release.set()
                        wait_for_daemon_ready(thread, tmp, "race")
                        self._stop_daemon(tmp, "race", thread)

    @patch("runtime.session.manager.time")
    @patch("runtime.session.manager._launch_daemon")
    def test_no_listener_marks_session_crashed(self, launch, clock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def stale_socket(repo_root, name):
                (session_dir(repo_root, name) / "sock").touch()
                save_state(tmp, SessionState(name=name, provider="claude", pid=os.getpid(), repo_root=tmp))

            launch.side_effect = stale_socket
            clock.monotonic.return_value = 0.0

            def expire(_delay):
                clock.monotonic.return_value = 5.0

            clock.sleep.side_effect = expire
            with self.assertRaisesRegex(ValueError, "daemon failed to start"):
                start_session("claude", tmp, "stale")
            state = load_state(tmp, "stale")
            self.assertEqual(state.status, "crashed")
            self.assertIsNone(state.pid)


class TestSessionStartStopPing(_DaemonTestBase):
    def test_start_ping_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = SessionState(name="test-lc", provider="claude", repo_root=tmp)
            save_state(tmp, state)

            t = self._start_daemon_thread(tmp, "test-lc")

            # Ping
            alive = ping_session(tmp, "test-lc")
            self.assertTrue(alive)

            # Stop
            self._stop_daemon(tmp, "test-lc", t)

            final = load_state(tmp, "test-lc")
            self.assertEqual(final.status, "stopped")


class TestSessionSendHistory(_DaemonTestBase):
    @patch("runtime.session.daemon._dispatch_prompt")
    def test_send_records_response(self, mock_dispatch) -> None:
        mock_dispatch.return_value = {
            "success": True,
            "response": "Found 2 security issues",
            "wall_clock_seconds": 3.0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = SessionState(name="test-send", provider="claude", repo_root=tmp)
            save_state(tmp, state)

            t = self._start_daemon_thread(tmp, "test-send")

            result = send_prompt(tmp, "test-send", "review auth.py")
            self.assertEqual(result["status"], "ok")
            self.assertIn("Found 2 security issues", result["response"])

            # History recorded
            history = load_history(tmp, "test-send")
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0].role, "user")
            self.assertEqual(history[1].role, "assistant")

            self._stop_daemon(tmp, "test-send", t)

    @patch("runtime.session.daemon._dispatch_prompt")
    def test_multi_turn_builds_context(self, mock_dispatch) -> None:
        mock_dispatch.return_value = {
            "success": True,
            "response": "Done",
            "wall_clock_seconds": 1.0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = SessionState(name="test-ctx", provider="claude", repo_root=tmp)
            save_state(tmp, state)

            t = self._start_daemon_thread(tmp, "test-ctx")

            send_prompt(tmp, "test-ctx", "review auth.py")
            send_prompt(tmp, "test-ctx", "now check tests")

            # Second call should include history in the prompt
            second_call_prompt = mock_dispatch.call_args_list[1][1].get("prompt") or mock_dispatch.call_args_list[1][0][2]
            self.assertIn("Conversation History", second_call_prompt)
            self.assertIn("review auth.py", second_call_prompt)

            # Turn count
            final = load_state(tmp, "test-ctx")
            self.assertEqual(final.turn_count, 2)

            self._stop_daemon(tmp, "test-ctx", t)


class TestSessionBroadcast(_DaemonTestBase):
    @patch("runtime.session.daemon._dispatch_prompt")
    def test_broadcast_to_multiple(self, mock_dispatch) -> None:
        mock_dispatch.return_value = {
            "success": True,
            "response": "Agent response",
            "wall_clock_seconds": 1.0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name in ["b1", "b2"]:
                state = SessionState(name=name, provider="claude", repo_root=tmp)
                save_state(tmp, state)

            t1 = self._start_daemon_thread(tmp, "b1")
            t2 = self._start_daemon_thread(tmp, "b2")

            results = broadcast_prompt(tmp, "summarize")
            self.assertEqual(len(results), 2)
            names = sorted(r["session_name"] for r in results)
            self.assertEqual(names, ["b1", "b2"])

            self._stop_daemon(tmp, "b1", t1)
            self._stop_daemon(tmp, "b2", t2)


class TestSessionResume(_DaemonTestBase):
    def test_resume_after_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = SessionState(name="test-resume", provider="claude", repo_root=tmp)
            save_state(tmp, state)

            t = self._start_daemon_thread(tmp, "test-resume")
            self._stop_daemon(tmp, "test-resume", t)

            # Should be stopped
            stopped = load_state(tmp, "test-resume")
            self.assertEqual(stopped.status, "stopped")

            # Resume — re-start daemon
            stopped.status = "active"
            save_state(tmp, stopped)
            t2 = self._start_daemon_thread(tmp, "test-resume")

            alive = ping_session(tmp, "test-resume")
            self.assertTrue(alive)

            self._stop_daemon(tmp, "test-resume", t2)


class TestSessionNotRunning(unittest.TestCase):
    def test_send_to_nonexistent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = send_prompt(tmp, "nope", "hello")
            self.assertEqual(result["status"], "error")

    def test_broadcast_with_no_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = broadcast_prompt(tmp, "hello")
            self.assertEqual(results, [])
