# tests/test_config.py
import importlib
import os
from unittest import TestCase
from unittest.mock import patch

from backend.mqtt import config


class EnvFlagTests(TestCase):
    def _flag(self, value):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": value}, clear=False):
            return config.env_flag("WEB_DASHBOARD_ENABLED", False)

    def test_unset_is_false(self):
        env = dict(os.environ)
        env.pop("WEB_DASHBOARD_ENABLED", None)
        with patch.dict(os.environ, env, clear=True):
            assert config.env_flag("WEB_DASHBOARD_ENABLED", False) is False

    def test_empty_string_is_false(self):
        assert self._flag("") is False

    def test_truthy_values(self):
        for v in ("true", "TRUE", "1", "yes", "ON", "  true "):
            assert self._flag(v) is True, v

    def test_falsy_values(self):
        for v in ("false", "0", "no", "off", "banana"):
            assert self._flag(v) is False

    def test_default_is_respected(self):
        with patch.dict(os.environ, {}, clear=True):
            assert config.env_flag("WEB_DASHBOARD_ENABLED", True) is True


class DoorTopicTests(TestCase):
    def test_door_availability_topic_is_cover_scoped(self):
        assert config.DOOR_AVAILABILITY_TOPIC == "garage_camera/door/availability"
        assert config.DOOR_AVAILABILITY_TOPIC != config.AVAILABILITY_TOPIC
        assert config.DIAGNOSTICS_TOPIC == "garage_camera/door/diagnostics"


class DefaultWebEnabledTests(TestCase):
    def test_module_default_is_false_when_env_unset(self):
        env = {k: v for k, v in os.environ.items() if k != "WEB_DASHBOARD_ENABLED"}
        with patch.dict(os.environ, env, clear=True):
            reloaded = importlib.reload(config)
            assert reloaded.DEFAULT_WEB_ENABLED is False
