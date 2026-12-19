"""CLI entrypoint for the Home Assistant MQTT bridge (python -m backend or python -m backend.mqtt)."""
import argparse
import sys

# Ensure standard output and error are flushed immediately to Docker logs
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]

from backend.vision.snapshot import DEFAULT_WEBHOOK_URL  # noqa: E402

from .bridge import HomeAssistantMQTTBridge  # noqa: E402
from .config import (  # noqa: E402
    DEFAULT_DISCOVERY_PREFIX,
    DEFAULT_HA_TOKEN,
    DEFAULT_HA_URL,
    DEFAULT_MQTT_BROKER,
    DEFAULT_MQTT_CLIENT_ID,
    DEFAULT_MQTT_PASSWORD,
    DEFAULT_MQTT_PORT,
    DEFAULT_MQTT_USER,
    DEFAULT_TRIGGER_BUTTON,
    DEFAULT_WEB_PORT,
    env_flag,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Garage Door Camera tracker as a Home Assistant MQTT Bridge."
    )
    parser.add_argument(
        "--broker",
        default=DEFAULT_MQTT_BROKER,
        help=f"MQTT broker hostname/IP (default: {DEFAULT_MQTT_BROKER})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_MQTT_PORT,
        help=f"MQTT broker port (default: {DEFAULT_MQTT_PORT})",
    )
    parser.add_argument(
        "--client-id",
        default=DEFAULT_MQTT_CLIENT_ID,
        help=f"MQTT client ID (default: {DEFAULT_MQTT_CLIENT_ID})",
    )
    parser.add_argument(
        "--user",
        default=DEFAULT_MQTT_USER,
        help="MQTT username",
    )
    parser.add_argument(
        "--password",
        default=DEFAULT_MQTT_PASSWORD,
        help="MQTT password",
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_WEBHOOK_URL,
        help="Scrypted camera webhook URL",
    )
    parser.add_argument(
        "--discovery-prefix",
        default=DEFAULT_DISCOVERY_PREFIX,
        help=f"HA discovery prefix (default: {DEFAULT_DISCOVERY_PREFIX})",
    )
    parser.add_argument(
        "--ha-url",
        default=DEFAULT_HA_URL,
        help="Home Assistant URL (e.g. http://10.0.0.100:8123) for button triggers",
    )
    parser.add_argument(
        "--ha-token",
        default=DEFAULT_HA_TOKEN,
        help="Home Assistant Long-Lived Access Token for button triggers",
    )
    parser.add_argument(
        "--trigger-button",
        default=DEFAULT_TRIGGER_BUTTON,
        help=f"HA button entity to press (default: {DEFAULT_TRIGGER_BUTTON})",
    )
    parser.add_argument(
        "--no-camera",
        action="store_true",
        help="Disable streaming annotated JPEG to HA camera entity",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=DEFAULT_WEB_PORT,
        help=f"Port for real-time web dashboard (default: {DEFAULT_WEB_PORT})",
    )
    parser.add_argument(
        "--web",
        dest="enable_web",
        action=argparse.BooleanOptionalAction,
        default=env_flag("WEB_DASHBOARD_ENABLED", False),
        help=(
            "Enable the embedded web dashboard (--web / --no-web). Defaults to "
            "WEB_DASHBOARD_ENABLED, which is off unless set to true/1/yes/on."
        ),
    )

    return parser


def parse_args(argv: list | None = None) -> argparse.Namespace:
    """Parse CLI arguments; the dashboard default is read from the environment."""
    return build_parser().parse_args(argv)


def main():
    args = parse_args()

    print("\n" + "=" * 60, flush=True)
    print("   GARAGE CAMERA VISION TRACKER - HOME ASSISTANT BRIDGE", flush=True)
    print("=" * 60, flush=True)
    print(f"  MQTT Broker        : {args.broker}:{args.port}", flush=True)
    print(f"  MQTT Client ID     : {args.client_id}", flush=True)
    print(f"  Camera Webhook     : {args.url}", flush=True)
    print(f"  Discovery Prefix   : {args.discovery_prefix}", flush=True)
    print(f"  Publish Camera Feed: {not args.no_camera}", flush=True)
    print(f"  Web Dashboard      : {'Enabled' if args.enable_web else 'Disabled'} on port {args.web_port}", flush=True)
    if args.ha_url:
        print(f"  HA Control URL     : {args.ha_url}", flush=True)
        print(f"  HA Trigger Button  : {args.trigger_button}", flush=True)
    print("=" * 60 + "\n", flush=True)

    bridge = HomeAssistantMQTTBridge(
        broker=args.broker,
        port=args.port,
        client_id=args.client_id,
        username=args.user,
        password=args.password,
        webhook_url=args.url,
        discovery_prefix=args.discovery_prefix,
        publish_camera=not args.no_camera,
        ha_url=args.ha_url,
        ha_token=args.ha_token,
        trigger_button=args.trigger_button,
        web_port=args.web_port,
        enable_web=args.enable_web,
    )

    bridge.connect()
    bridge.run()


if __name__ == "__main__":
    main()
