# tests/test_bridge_lazy_web.py
import subprocess
import sys
import types
from pathlib import Path
from unittest import TestCase

from backend.mqtt.bridge import HomeAssistantMQTTBridge

REPO_ROOT = str(Path(__file__).resolve().parents[1])


def _probe(src: str) -> str:
    return subprocess.run(
        [sys.executable, "-c", src],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    ).stdout.strip()


class LazyWebTests(TestCase):
    def test_importing_bridge_does_not_load_web_stack(self):
        src = (
            "import backend.mqtt.bridge, sys; "
            "print('fastapi' in sys.modules, 'uvicorn' in sys.modules)"
        )
        assert _probe(src) == "False False"

    def test_disabled_bridge_never_loads_web_stack(self):
        src = (
            "import backend.mqtt.bridge as b, sys; "
            "x = b.HomeAssistantMQTTBridge(enable_web=False); x._start_web_server(); "
            "print('fastapi' in sys.modules, 'uvicorn' in sys.modules)"
        )
        assert _probe(src) == "False False"

    def test_enabled_bridge_starts_server(self):
        stub = types.ModuleType("backend.web.web_dashboard")
        sentinel = object()
        stub.start_web_server = lambda **kw: sentinel
        sys.modules["backend.web.web_dashboard"] = stub
        try:
            bridge = HomeAssistantMQTTBridge(enable_web=True)
            assert bridge._start_web_server() is sentinel
        finally:
            sys.modules.pop("backend.web.web_dashboard", None)

    def test_server_start_failure_is_swallowed(self):
        stub = types.ModuleType("backend.web.web_dashboard")

        def boom(**kw):
            raise OSError("port already in use")

        stub.start_web_server = boom
        sys.modules["backend.web.web_dashboard"] = stub
        try:
            bridge = HomeAssistantMQTTBridge(enable_web=True, web_port=8080)
            assert bridge._start_web_server() is None
        finally:
            sys.modules.pop("backend.web.web_dashboard", None)
