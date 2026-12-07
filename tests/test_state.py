# tests/test_state.py
import asyncio
import os
import subprocess
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from backend import state

REPO_ROOT = str(Path(__file__).resolve().parents[1])


class StateModuleTests(TestCase):
    def test_state_import_does_not_pull_web_stack(self):
        out = subprocess.run(
            [
                sys.executable,
                "-c",
                "import backend.state, sys; print('fastapi' in sys.modules, 'uvicorn' in sys.modules)",
            ],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        ).stdout.strip()
        assert out == "False False", out

    def test_standby_frame_is_jpeg(self):
        assert state.generate_standby_frame()[:2] == b"\xff\xd8"

    def test_update_and_status_roundtrip(self):
        with patch.dict(os.environ, {"POLL_INTERVAL_IDLE": "3.0", "POLL_INTERVAL_MOVING": "0.8"}):
            st = state.DashboardState()
        st.update(
            {
                "status": "OPENING",
                "open_percent": 42,
                "confidence": 0.9,
                "inference_ms": 12.0,
                "tag_detected": True,
                "y_pos": 500,
                "tag_panel": "middle",
            },
            motion="opening",
            jpeg_bytes=b"\xff\xd8x",
        )
        d = st.get_status_dict()
        assert d["status"] == "OPENING" and d["open_percent"] == 42
        assert st.get_latest_jpeg() == b"\xff\xd8x"

    def test_dashboard_state_survives_none_position(self):
        """Regression guard for state.py:216 — an invalid detection carries
        open_percent=None, and int(None) must not raise; the previous
        position is held instead."""
        with patch.dict(os.environ, {"POLL_INTERVAL_IDLE": "3.0", "POLL_INTERVAL_MOVING": "0.8"}):
            st = state.DashboardState()
        st.update(
            {
                "status": "OPENING",
                "open_percent": 42,
                "confidence": 0.9,
                "inference_ms": 12.0,
                "tag_detected": True,
                "y_pos": 500,
                "tag_panel": "middle",
            },
            motion="opening",
        )
        st.update(
            {
                "valid": False,
                "status": "UNKNOWN",
                "open_percent": None,
                "is_closed": False,
                "is_open": False,
                "confidence": 0.0,
                "inference_ms": 12.0,
                "tag_detected": False,
                "y_pos": None,
                "tag_panel": "middle",
            },
            motion="stationary",
        )
        d = st.get_status_dict()
        assert d["open_percent"] == 42  # held, not None
        assert d["status"] == "UNKNOWN"

    def test_set_status_disabled_locks_state(self):
        st = state.DashboardState()
        st.set_status_disabled(True)
        assert st.status_disabled and st.status == "DISABLED" and st.open_percent == 0


class DashboardUsesSharedState(TestCase):
    def test_dashboard_uses_the_same_global_state(self):
        from backend.web import web_dashboard

        assert web_dashboard.GLOBAL_STATE is state.GLOBAL_STATE

    def test_lifespan_stores_loop_on_state(self):
        from backend.web import web_dashboard

        async def run():
            async with web_dashboard.lifespan(web_dashboard.app):
                assert state.GLOBAL_STATE.loop is asyncio.get_running_loop()

        asyncio.run(run())
