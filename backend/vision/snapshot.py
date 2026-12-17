#!/usr/bin/env python3
"""
Garage Camera Snapshot Script

Fetches a snapshot/screenshot from the Scrypted Webhook Plugin endpoint
and saves it to an output directory.
"""

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path
import requests

# Default webhook URL from Scrypted (override via SCRYPTED_WEBHOOK_URL env var)
DEFAULT_WEBHOOK_URL = os.environ.get(
    "SCRYPTED_WEBHOOK_URL", "http://YOUR_SERVER_IP:11080/endpoint/@scrypted/webhook/public/34/YOUR_WEBHOOK_TOKEN"
)
DEFAULT_OUTPUT_DIR = "snapshots"

# Shared session for TCP connection reuse & faster polling
_SESSION = requests.Session()


def take_snapshot(
    base_url: str = DEFAULT_WEBHOOK_URL,
    output_dir: str = DEFAULT_OUTPUT_DIR,
    custom_filename: str | None = None,
    timeout: int = 15,
    verify_ssl: bool = False,
    session: requests.Session | None = None,
) -> Path:
    """
    Calls the Scrypted webhook /takePicture action and saves the resulting image.

    Args:
        base_url: Base webhook URL.
        output_dir: Folder where the snapshot will be saved.
        custom_filename: Optional custom filename. If None, uses a timestamp.
        timeout: Network timeout in seconds.
        verify_ssl: Whether to verify SSL certificates when using https.

    Returns:
        Path to the saved image file.
    """
    # Ensure URL ends with /takePicture
    clean_base = base_url.rstrip("/")
    if not clean_base.endswith("takePicture"):
        url = f"{clean_base}/takePicture"
    else:
        url = clean_base

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if custom_filename:
        filename = custom_filename
        if not (filename.endswith(".jpg") or filename.endswith(".jpeg") or filename.endswith(".png")):
            filename += ".jpg"
    else:
        filename = f"snapshot_{timestamp}.jpg"

    target_file = out_path / filename
    http = session or _SESSION

    try:
        response = http.get(url, timeout=timeout, verify=verify_ssl)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        print(f"Error fetching snapshot from camera: {e}", file=sys.stderr)
        raise

    content_type = response.headers.get("Content-Type", "")
    # A non-image body (e.g. an HTML error page returned with HTTP 200) must never
    # be persisted: the detector would consume a garbage frame. Raise before
    # opening the output file so nothing is written.
    is_image = (
        "image" in content_type
        or response.content.startswith((b"\xff\xd8", b"\x89PNG"))
    )
    if not is_image:
        raise RuntimeError(
            f"Snapshot endpoint returned a non-image body "
            f"(content-type '{content_type}')"
        )

    with open(target_file, "wb") as f:
        f.write(response.content)

    file_size_kb = len(response.content) / 1024
    print(f"Snapshot saved successfully!")
    print(f"  File: {target_file.resolve()}")
    print(f"  Size: {file_size_kb:.1f} KB")

    return target_file


def main():
    parser = argparse.ArgumentParser(
        description="Capture and save a snapshot from Scrypted camera webhook."
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory to save snapshots (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "-f",
        "--filename",
        default=None,
        help="Optional custom filename (e.g. garage.jpg). Defaults to timestamped name.",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("SCRYPTED_WEBHOOK_URL", DEFAULT_WEBHOOK_URL),
        help="Webhook base URL",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=15,
        help="Request timeout in seconds (default: 15)",
    )
    parser.add_argument(
        "--verify-ssl",
        action="store_true",
        help="Enable SSL verification (useful if using https with valid cert)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check whether the garage door is OPEN or CLOSED after taking snapshot",
    )
    parser.add_argument(
        "-a",
        "--annotate",
        action="store_true",
        help="Save an annotated copy highlighting detected marker and door status",
    )

    args = parser.parse_args()

    try:
        saved_file = take_snapshot(
            base_url=args.url,
            output_dir=args.output_dir,
            custom_filename=args.filename,
            timeout=args.timeout,
            verify_ssl=args.verify_ssl,
        )

        if args.check or args.annotate:
            try:
                from backend.vision.detector import detect_garage_status
            except ImportError:
                from .detector import detect_garage_status

            annotated_out = None
            if args.annotate:
                annotated_out = (
                    saved_file.parent / f"annotated_{saved_file.name}"
                )

            res = detect_garage_status(
                image_input=saved_file,
                annotate=args.annotate,
                output_annotated_path=annotated_out,
            )

            status = res["status"]
            pct = res["open_percent"]
            conf = res["confidence"] * 100
            inf_ms = res["inference_ms"]
            pct_text = f"{pct}%" if pct is not None else "NO POSITION (tag not seen)"
            print("=" * 40)
            print(f"  GARAGE DOOR STATUS : {status}")
            print(f"  OPEN PERCENTAGE    : {pct_text}")
            print(f"  Confidence         : {conf:.1f}%")
            print(f"  Inference Time     : {inf_ms} ms")
            if res["annotated_path"]:
                print(f"  Annotated image    : {res['annotated_path']}")
            print("=" * 40)

            # Return 0 if CLOSED, 1 if OPEN
            sys.exit(0 if res["is_closed"] else 1)

    except Exception as err:
        sys.exit(1)


if __name__ == "__main__":
    main()
