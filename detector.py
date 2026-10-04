#!/usr/bin/env python3
"""
Garage Door Status & Height Tracker

Analyzes garage camera snapshots to determine:
1. Whether the door is CLOSED, OPEN, or PARTIALLY OPEN.
2. The exact percentage (0% to 100%) the garage door is open as it moves up.
3. Continuous tracking mode to monitor movement in real-time.
"""

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple, Union

import cv2
import numpy as np

# Path to the reference CLOSED tag template
DEFAULT_TEMPLATE_PATH = Path(__file__).parent / "templates" / "closed_tag.png"
# Secondary template for top window (used when bottom tag is blocked by a car/obstacle)
DEFAULT_TOP_WINDOW_TEMPLATE_PATH = Path(__file__).parent / "templates" / "top_window.png"

# Calibration constants for the garage door vertical travel (based on 2304x1296 camera feed)
# When fully closed, the tag is at y ~ 1020
# When fully open (reached the top ceiling curve), the bottom panel is at y ~ 420
Y_TAG_CLOSED = 1020
Y_TAG_OPEN = 420
VERTICAL_TRAVEL_PX = Y_TAG_CLOSED - Y_TAG_OPEN  # ~600 px

# Vertical travel corridor where the tag travels as the door rises
CORRIDOR_X_MIN_RATIO = 0.25  # ~576 px
CORRIDOR_X_MAX_RATIO = 0.40  # ~920 px
CORRIDOR_Y_MIN_RATIO = 0.26  # ~336 px
CORRIDOR_Y_MAX_RATIO = 0.88  # ~1140 px

# Door frame boundaries for visual ruler & position lines
DOOR_FRAME_LEFT = 470
DOOR_FRAME_RIGHT = 1260
DOOR_FRAME_HEADER = 330
DOOR_FRAME_FLOOR = 1075

# Match confidence threshold
DEFAULT_THRESHOLD = 0.65


def detect_garage_status(
    image_input: Union[str, Path, bytes, np.ndarray],
    template_path: Union[str, Path] = DEFAULT_TEMPLATE_PATH,
    top_window_template_path: Optional[Union[str, Path]] = DEFAULT_TOP_WINDOW_TEMPLATE_PATH,
    threshold: float = DEFAULT_THRESHOLD,
    annotate: bool = False,
    output_annotated_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Detects whether the garage door is CLOSED, OPEN, or PARTIALLY OPEN,
    and calculates the percentage (0% - 100%) it is open.

    Args:
        image_input: File path, bytes, or numpy cv2 image.
        template_path: Path to the CLOSED tag template.
        threshold: Confidence threshold for match.
        annotate: If True, draws visual detection box, progress bar & ruler.
        output_annotated_path: Path where annotated image should be saved.

    Returns:
        Dict with keys:
            - status: "CLOSED", "PARTIALLY_OPEN", or "OPEN"
            - open_percent: int (0 to 100)
            - is_closed: bool
            - is_open: bool
            - confidence: float
            - y_pos: int or None
            - marker_box: (x, y, w, h) or None
            - annotated_path: str or None
    """
    # 1. Load Image
    if isinstance(image_input, (str, Path)):
        img_color = cv2.imread(str(image_input))
        if img_color is None:
            raise FileNotFoundError(f"Could not read image file: {image_input}")
    elif isinstance(image_input, bytes):
        nparr = np.frombuffer(image_input, np.uint8)
        img_color = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img_color is None:
            raise ValueError("Could not decode image from provided bytes.")
    elif isinstance(image_input, np.ndarray):
        img_color = image_input.copy()
    else:
        raise TypeError(f"Unsupported image input type: {type(image_input)}")

    # 2. Load Template
    template_file = Path(template_path)
    if not template_file.exists():
        raise FileNotFoundError(f"Template file not found: {template_file}")

    tpl_color = cv2.imread(str(template_file))
    if tpl_color is None:
        raise ValueError(f"Failed to read template: {template_file}")

    h_img, w_img = img_color.shape[:2]

    # Scale calibrated coordinates if image resolution is different from 2304x1296
    scale_x = w_img / 2304.0
    scale_y = h_img / 1296.0

    y_closed = int(Y_TAG_CLOSED * scale_y)
    y_open = int(Y_TAG_OPEN * scale_y)
    travel_px = max(1, y_closed - y_open)

    # 3. Define Corridor along which the tag moves vertically
    t_start = time.perf_counter()

    c_xmin = int(w_img * CORRIDOR_X_MIN_RATIO)
    c_xmax = int(w_img * CORRIDOR_X_MAX_RATIO)
    c_ymin = int(h_img * CORRIDOR_Y_MIN_RATIO)
    c_ymax = int(h_img * CORRIDOR_Y_MAX_RATIO)

    corridor_color = img_color[c_ymin:c_ymax, c_xmin:c_xmax]

    # Apply CLAHE to adapt to different ambient lighting / nighttime IR
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    corridor_gray = clahe.apply(cv2.cvtColor(corridor_color, cv2.COLOR_BGR2GRAY))
    tpl_gray = clahe.apply(cv2.cvtColor(tpl_color, cv2.COLOR_BGR2GRAY))

    th, tw = tpl_gray.shape[:2]

    # 4. Multi-scale template matching within vertical corridor
    best_score = -1.0
    best_loc: Optional[Tuple[int, int]] = None
    best_scale = 1.0

    scales = np.linspace(0.85, 1.15, 7)
    for s in scales:
        resized_w = int(tw * s * scale_x)
        resized_h = int(th * s * scale_y)
        if resized_h >= corridor_gray.shape[0] or resized_w >= corridor_gray.shape[1]:
            continue

        resized_tpl = cv2.resize(
            tpl_gray, (resized_w, resized_h), interpolation=cv2.INTER_AREA
        )
        res = cv2.matchTemplate(corridor_gray, resized_tpl, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)

        if max_val > best_score:
            best_score = max_val
            best_loc = max_loc
            best_scale = s

    # End inference timer
    inference_ms = round((time.perf_counter() - t_start) * 1000, 1)

    tag_detected = best_score >= threshold
    marker_box = None
    detected_y = None

    if tag_detected and best_loc is not None:
        scaled_w = int(tw * best_scale * scale_x)
        scaled_h = int(th * best_scale * scale_y)
        global_x = c_xmin + best_loc[0]
        global_y = c_ymin + best_loc[1]
        detected_y = global_y
        marker_box = (global_x, global_y, scaled_w, scaled_h)

        # Calculate open percentage based on vertical position
        # As door rises, y decreases from y_closed to y_open
        lift_distance = y_closed - detected_y
        raw_pct = (lift_distance / travel_px) * 100.0
        open_percent = int(round(np.clip(raw_pct, 0.0, 100.0)))
    else:
        # Tag was not detected in the vertical corridor.
        # Check secondary anchor (top window panel) in case bottom tag is occluded by a parked car
        occluded_by_car = False
        window_box = None
        if top_window_template_path:
            win_file = Path(top_window_template_path)
            if win_file.exists():
                win_tpl = cv2.imread(str(win_file), cv2.IMREAD_GRAYSCALE)
                if win_tpl is not None:
                    # Search window area x: 650..950, y: 400..600
                    wx1 = int(650 * scale_x)
                    wx2 = int(950 * scale_x)
                    wy1 = int(400 * scale_y)
                    wy2 = int(600 * scale_y)
                    win_zone = clahe.apply(cv2.cvtColor(img_color[wy1:wy2, wx1:wx2], cv2.COLOR_BGR2GRAY))
                    res_win = cv2.matchTemplate(win_zone, win_tpl, cv2.TM_CCOEFF_NORMED)
                    _, max_win_score, _, max_win_loc = cv2.minMaxLoc(res_win)

                    if max_win_score >= threshold:
                        # Top window is verified in its resting closed position!
                        occluded_by_car = True
                        open_percent = 0
                        detected_y = y_closed
                        best_score = max_win_score
                        window_box = (
                            wx1 + max_win_loc[0],
                            wy1 + max_win_loc[1],
                            win_tpl.shape[1],
                            win_tpl.shape[0],
                        )

        if not occluded_by_car:
            # Neither bottom tag nor top window detected -> Door is fully open
            open_percent = 100
            detected_y = None

    # Categorize status
    if open_percent <= 3:
        status = "CLOSED"
        is_closed = True
        is_open = False
    elif open_percent >= 95:
        status = "OPEN"
        is_closed = False
        is_open = True
    else:
        status = "PARTIALLY_OPEN"
        is_closed = False
        is_open = False

    # 5. Annotation / Visualization
    annotated_saved_path = None
    if annotate or output_annotated_path:
        annotated_img = img_color.copy()

        # Choose theme color based on status
        if status == "CLOSED":
            theme_color = (0, 200, 0)  # Green
        elif status == "OPEN":
            theme_color = (0, 0, 230)  # Red
        else:
            theme_color = (0, 215, 255)  # Amber / Yellow

        # 5a. Draw vertical height ruler along the side track
        ruler_x = int(440 * scale_x)
        cv2.line(annotated_img, (ruler_x, y_open), (ruler_x, y_closed), (240, 240, 240), 2)
        for pct_tick in [0, 25, 50, 75, 100]:
            tick_y = int(y_closed - (pct_tick / 100.0) * travel_px)
            cv2.line(annotated_img, (ruler_x - 8, tick_y), (ruler_x + 8, tick_y), (240, 240, 240), 2)
            cv2.putText(
                annotated_img,
                f"{pct_tick}%",
                (ruler_x - 48, tick_y + 5),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (240, 240, 240),
                1,
                cv2.LINE_AA,
            )

        # 5b. Draw horizontal door position line across the door width
        curr_y = detected_y if detected_y is not None else int(y_closed - (open_percent / 100.0) * travel_px)
        left_bound = int(DOOR_FRAME_LEFT * scale_x)
        right_bound = int(DOOR_FRAME_RIGHT * scale_x)
        cv2.line(annotated_img, (left_bound, curr_y), (right_bound, curr_y), theme_color, 2, cv2.LINE_AA)

        # 5c. Draw detected tag bounding box or top window fallback box
        if marker_box is not None:
            mx, my, mw, mh = marker_box
            cv2.rectangle(annotated_img, (mx, my), (mx + mw, my + mh), theme_color, 2)
            tag_label = f"DOOR {open_percent}% ({best_score*100:.0f}%)"
            cv2.putText(
                annotated_img,
                tag_label,
                (mx, max(my - 8, 20)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                theme_color,
                2,
                cv2.LINE_AA,
            )
        elif window_box is not None:
            wx, wy, ww, wh = window_box
            cv2.rectangle(annotated_img, (wx, wy), (wx + ww, wy + wh), (0, 200, 0), 2)
            cv2.putText(
                annotated_img,
                f"TOP WINDOW CONFIRMED ({best_score*100:.0f}%)",
                (wx, max(wy - 8, 20)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 200, 0),
                2,
                cv2.LINE_AA,
            )

        # 5d. Status card overlay with graphical progress bar
        card_x, card_y = 20, 75
        card_w, card_h = 490, 100
        overlay = annotated_img.copy()
        cv2.rectangle(overlay, (card_x, card_y), (card_x + card_w, card_y + card_h), (25, 25, 25), -1)
        cv2.addWeighted(overlay, 0.8, annotated_img, 0.2, 0, annotated_img)
        cv2.rectangle(annotated_img, (card_x, card_y), (card_x + card_w, card_y + card_h), theme_color, 2)

        # Status & percentage title
        display_status = f"DOOR: {status} ({open_percent}%)"
        cv2.putText(
            annotated_img,
            display_status,
            (card_x + 15, card_y + 38),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.9,
            theme_color,
            2,
            cv2.LINE_AA,
        )

        # Confidence & inference time text
        if tag_detected:
            conf_str = f"Tag: {best_score*100:.0f}%"
        elif occluded_by_car:
            conf_str = f"Win: {best_score*100:.0f}% (Car Fallback)"
        else:
            conf_str = "Lifted"

        card_subtext = f"{conf_str} | {inference_ms:.0f}ms"
        cv2.putText(
            annotated_img,
            card_subtext,
            (card_x + 270, card_y + 35),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.48,
            (200, 200, 200),
            1,
            cv2.LINE_AA,
        )

        # Visual progress bar
        bar_x, bar_y = card_x + 15, card_y + 55
        bar_w, bar_h = card_w - 30, 24
        cv2.rectangle(annotated_img, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (50, 50, 50), -1)
        fill_w = int(bar_w * (open_percent / 100.0))
        if fill_w > 0:
            cv2.rectangle(annotated_img, (bar_x, bar_y), (bar_x + fill_w, bar_y + bar_h), theme_color, -1)
        cv2.rectangle(annotated_img, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (180, 180, 180), 1)

        # Progress bar centered text
        bar_pct_text = f"{open_percent}% OPEN"
        cv2.putText(
            annotated_img,
            bar_pct_text,
            (bar_x + int(bar_w / 2) - 45, bar_y + 17),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )

        if output_annotated_path:
            save_path = Path(output_annotated_path)
            save_path.parent.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(save_path), annotated_img)
            annotated_saved_path = str(save_path)

    return {
        "status": status,
        "open_percent": open_percent,
        "is_closed": is_closed,
        "is_open": is_open,
        "confidence": float(best_score),
        "inference_ms": inference_ms,
        "tag_detected": tag_detected,
        "occluded_by_car": occluded_by_car if not tag_detected else False,
        "y_pos": detected_y,
        "marker_box": marker_box,
        "window_box": window_box,
        "annotated_path": annotated_saved_path,
    }


def track_garage_door(
    interval: float = 1.0,
    duration: Optional[float] = None,
    annotate: bool = False,
    webhook_url: Optional[str] = None,
    timeout: int = 5,
    on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
):
    """
    Continuously monitors and tracks the garage door in real-time as it opens or closes.

    Args:
        interval: Polling frequency in seconds (default: 1.0s).
        duration: Optional maximum tracking duration in seconds. None for indefinite.
        annotate: Save annotated frames in snapshots/.
        webhook_url: Scrypted webhook URL.
        timeout: Network timeout per frame in seconds.
        on_update: Optional callback called on each detection.
    """
    from snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

    url = webhook_url or DEFAULT_WEBHOOK_URL
    start_time = time.time()
    last_pct: Optional[int] = None

    print("\n" + "=" * 65)
    print("       GARAGE DOOR REAL-TIME MOVEMENT TRACKER")
    print("=" * 65)
    print(f" Polling camera every {interval:.1f}s. Press Ctrl+C to stop.")
    print("=" * 65 + "\n")

    try:
        while True:
            # Check duration limit
            if duration and (time.time() - start_time) >= duration:
                print(f"Completed tracking duration ({duration}s).")
                break

            t_now = datetime.now().strftime("%H:%M:%S")

            # Capture snapshot frame
            try:
                img_path = take_snapshot(
                    base_url=url,
                    output_dir="snapshots",
                    custom_filename="live_tracking.jpg",
                    timeout=timeout,
                )
            except Exception as e:
                print(f"[{t_now}] Camera connection error: {e}", file=sys.stderr)
                time.sleep(interval)
                continue

            annotated_out = "snapshots/live_tracking_annotated.jpg" if annotate else None
            res = detect_garage_status(
                image_input=img_path,
                annotate=annotate,
                output_annotated_path=annotated_out,
            )

            pct = res["open_percent"]
            status = res["status"]

            # Determine motion direction
            if last_pct is None:
                motion = "INITIAL"
            elif pct > last_pct + 1:
                motion = "▲ OPENING"
            elif pct < last_pct - 1:
                motion = "▼ CLOSING"
            else:
                motion = "● IDLE"

            last_pct = pct

            # Terminal ASCII progress bar
            bar_len = 25
            filled_len = int(bar_len * (pct / 100.0))
            bar = "#" * filled_len + "-" * (bar_len - filled_len)

            print(
                f"[{t_now}] {motion:<10} | [{bar}] {pct:>3}% | Status: {status:<14} | Conf: {res['confidence']*100:.0f}% | Inf: {res['inference_ms']}ms"
            )

            if on_update:
                res["motion"] = motion
                on_update(res)

            if duration and (time.time() - start_time) >= duration:
                print(f"\nCompleted tracking duration ({duration}s).")
                break

            time.sleep(interval)

    except KeyboardInterrupt:
        print("\nTracking stopped by user.")


def main():
    parser = argparse.ArgumentParser(
        description="Check and track how much the garage door is open (0% to 100%)."
    )
    parser.add_argument(
        "image",
        nargs="?",
        default=None,
        help="Path to snapshot image file. If omitted with --live, captures a live snapshot.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Fetch a fresh snapshot live from the camera before checking.",
    )
    parser.add_argument(
        "--track",
        "--watch",
        action="store_true",
        help="Continuously monitor and track garage door movement in real-time.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Polling interval in seconds for continuous tracking (default: 1.0s)",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Optional max tracking duration in seconds",
    )
    parser.add_argument(
        "--template",
        default=str(DEFAULT_TEMPLATE_PATH),
        help="Path to closed tag template image",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help=f"Detection confidence threshold (default: {DEFAULT_THRESHOLD})",
    )
    parser.add_argument(
        "-a",
        "--annotate",
        action="store_true",
        help="Save an annotated image highlighting the detected marker, ruler and progress bar",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Path to save the annotated image (defaults to snapshots/annotated_<name>.jpg)",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Custom Scrypted webhook base URL",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=5,
        help="Network request timeout in seconds (default: 5s)",
    )

    args = parser.parse_args()

    # Continuous tracking mode
    if args.track:
        track_garage_door(
            interval=args.interval,
            duration=args.duration,
            annotate=args.annotate,
            webhook_url=args.url,
            timeout=args.timeout,
        )
        return

    image_path = args.image

    # If --live is requested or no image is passed, capture a live frame
    if args.live or image_path is None:
        try:
            from snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

            print("Capturing live snapshot from camera...")
            captured = take_snapshot(
                base_url=args.url or DEFAULT_WEBHOOK_URL,
                timeout=args.timeout,
            )
            image_path = str(captured)
        except Exception as e:
            print(f"Error capturing snapshot: {e}", file=sys.stderr)
            sys.exit(2)

    image_file = Path(image_path)
    if not image_file.exists():
        print(f"Image not found: {image_file}", file=sys.stderr)
        sys.exit(2)

    annotated_out = args.output
    if args.annotate and not annotated_out:
        annotated_out = str(
            image_file.parent / f"annotated_{image_file.stem}.jpg"
        )

    result = detect_garage_status(
        image_input=image_file,
        template_path=args.template,
        threshold=args.threshold,
        annotate=args.annotate or bool(annotated_out),
        output_annotated_path=annotated_out,
    )

    status = result["status"]
    pct = result["open_percent"]
    conf = result["confidence"] * 100

    bar_len = 25
    filled_len = int(bar_len * (pct / 100.0))
    bar = "=" * filled_len + " " * (bar_len - filled_len)

    print("=" * 45)
    print(f"  GARAGE DOOR STATUS : {status}")
    print(f"  OPEN PERCENTAGE    : {pct}% [{bar}]")
    print(f"  Confidence         : {conf:.1f}%")
    print(f"  Inference Time     : {result['inference_ms']} ms")
    if result["annotated_path"]:
        print(f"  Annotated image    : {result['annotated_path']}")
    print("=" * 45)

    # Exit code: 0 if fully closed, 1 if open or partially open
    sys.exit(0 if result["is_closed"] else 1)


if __name__ == "__main__":
    main()
