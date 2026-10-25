# tests/test_cli.py
import os
from unittest import TestCase
from unittest.mock import patch

from backend.mqtt.cli import parse_args


class CliWebFlagTests(TestCase):
    def test_default_is_off(self):
        with patch.dict(os.environ, {}, clear=True):
            assert parse_args([]).enable_web is False

    def test_env_turns_it_on(self):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": "true"}, clear=True):
            assert parse_args([]).enable_web is True

    def test_web_flag_beats_false_env(self):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": "false"}, clear=True):
            assert parse_args(["--web"]).enable_web is True

    def test_no_web_flag_beats_true_env(self):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": "true"}, clear=True):
            assert parse_args(["--no-web"]).enable_web is False

    def test_legacy_flag_and_port_still_parse(self):
        args = parse_args(["--no-web", "--web-port", "9090"])
        assert args.enable_web is False and args.web_port == 9090
