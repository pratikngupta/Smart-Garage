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

# Calibration constants for the garage door vertical travel (based on 2304x1296 camera feed)
# When fully closed, the tag center is at y ~ 1038
# When fully open (reached the top ceiling curve), the bottom panel is at y ~ 438
Y_TAG_CLOSED = 1038
Y_TAG_OPEN = 438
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

# Shared CLAHE contrast normalizer and precomputed template cache
_CLAHE = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
_TEMPLATE_CACHE: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
_PRESCALED_BANK: Dict[Tuple[float, float], list] = {}


def get_cached_template(template_path: Union[str, Path]) -> Tuple[np.ndarray, np.ndarray]:
    """Retrieves or loads and caches the template and its CLAHE-enhanced grayscale version."""
    path_obj = Path(template_path).resolve()
    key = str(path_obj)
    if key not in _TEMPLATE_CACHE:
        if not path_obj.exists():
            raise FileNotFoundError(f"Template file not found: {path_obj}")
        tpl_color = cv2.imread(key)
        if tpl_color is None:
            raise ValueError(f"Failed to read template image: {key}")
        tpl_gray = _CLAHE.apply(cv2.cvtColor(tpl_color, cv2.COLOR_BGR2GRAY))
        _TEMPLATE_CACHE[key] = (tpl_color, tpl_gray)
    return _TEMPLATE_CACHE[key]


def get_prescaled_bank(scale_x: float, scale_y: float, primary_path: Union[str, Path] = DEFAULT_TEMPLATE_PATH) -> list:
    """Returns pre-computed scaled template representations to eliminate cv2.resize latency during inference."""
    cache_key = (round(scale_x, 4), round(scale_y, 4))
    if cache_key in _PRESCALED_BANK:
        return _PRESCALED_BANK[cache_key]

    # Gather distinct templates (day & dusk)
    distinct_paths = []
    primary = Path(primary_path).resolve()
    templates_dir = primary.parent

    # Prefer day and dusk templates
    for name in ["tag_dusk.png", "tag_day.png"]:
        p = templates_dir / name
        if p.exists() and p not in distinct_paths:
            distinct_paths.append(p)

    if not distinct_paths and primary.exists():
        distinct_paths.append(primary)

    # Pre-scale for target resolution
    bank = []
    scales = (1.00, 0.95, 1.05)
    for p in distinct_paths:
        _, t_gray = get_cached_template(p)
        th, tw = t_gray.shape[:2]
        s_dict = {}
        for s in scales:
            rw = int(tw * s * scale_x)
            rh = int(th * s * scale_y)
            s_dict[s] = cv2.resize(t_gray, (rw, rh), interpolation=cv2.INTER_AREA)
        bank.append(((tw, th), s_dict))

    _PRESCALED_BANK[cache_key] = bank
    return bank


def detect_garage_status(
    image_input: Union[str, Path, bytes, np.ndarray],
    template_path: Union[str, Path] = DEFAULT_TEMPLATE_PATH,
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
        threshold: Confidence threshold for match (default: 0.65).
        annotate: If True, draws visual detection box, progress bar & ruler.
        output_annotated_path: Path where annotated image should be saved.

    Returns:
        Dict with keys:
            - status: "CLOSED", "PARTIALLY_OPEN", or "OPEN"
            - open_percent: int (0 to 100)
            - is_closed: bool
            - is_open: bool
            - confidence: float
            - inference_ms: float
            - tag_detected: bool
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

    h_img, w_img = img_color.shape[:2]

    # Scale calibrated coordinates if image resolution is different from 2304x1296
    scale_x = w_img / 2304.0
    scale_y = h_img / 1296.0

    # Retrieve pre-scaled template bank (zero cv2.resize operations during inference)
    prescaled_bank = get_prescaled_bank(scale_x, scale_y, template_path)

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
    corridor_gray = _CLAHE.apply(cv2.cvtColor(corridor_color, cv2.COLOR_BGR2GRAY))

    # 4. Multi-scale template matching with Early-Exit optimization
    best_score = -1.0
    best_loc: Optional[Tuple[int, int]] = None
    best_scale = 1.0
    best_orig_shape = None

    # Test baseline scale 1.0 first across lighting templates
    for (tw, th), s_dict in prescaled_bank:
        res = cv2.matchTemplate(corridor_gray, s_dict[1.00], cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if max_val > best_score:
            best_score = max_val
            best_loc = max_loc
            best_scale = 1.00
            best_orig_shape = (tw, th)

        # Early exit: if scale 1.0 already gives high confidence (>= 88%), tag is locked!
        if best_score >= 0.88:
            break

    # If scale 1.0 did not achieve high confidence, evaluate slight tilt/scale variants
    if best_score < 0.88:
        for (tw, th), s_dict in prescaled_bank:
            for s in (0.95, 1.05):
                res = cv2.matchTemplate(corridor_gray, s_dict[s], cv2.TM_CCOEFF_NORMED)
                _, max_val, _, max_loc = cv2.minMaxLoc(res)
                if max_val > best_score:
                    best_score = max_val
                    best_loc = max_loc
                    best_scale = s
                    best_orig_shape = (tw, th)
                if best_score >= 0.88:
                    break
            if best_score >= 0.88:
                break

    # End inference timer
    inference_ms = round((time.perf_counter() - t_start) * 1000, 1)

    tag_detected = best_score >= threshold
    marker_box = None
    detected_y = None

    if tag_detected and best_loc is not None and best_orig_shape is not None:
        tw, th = best_orig_shape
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
        # Tag is not detected in the corridor -> Door is lifted and open
        open_percent = 100
        detected_y = None

    # Categorize status with deadbands
    if open_percent <= 3:
        status = "CLOSED"
        open_percent = 0
        is_closed = True
        is_open = False
    elif open_percent >= 95:
        status = "OPEN"
        open_percent = 100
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

        # Modern vibrant status colors (BGR)
        if status == "CLOSED":
            theme_color = (60, 210, 80)     # Emerald Green
            status_text = "DOOR CLOSED"
        elif status == "OPEN":
            theme_color = (60, 70, 240)     # Bright Coral/Red
            status_text = "DOOR OPEN"
        else:
            theme_color = (0, 190, 255)     # Amber / Yellow
            status_text = f"DOOR {open_percent}%"

        # 5a. Draw vertical height ruler along the side track
        ruler_x = int(440 * scale_x)
        cv2.line(annotated_img, (ruler_x, y_open), (ruler_x, y_closed), (220, 220, 220), 2)
        for pct_tick in [0, 25, 50, 75, 100]:
            tick_y = int(y_closed - (pct_tick / 100.0) * travel_px)
            cv2.line(annotated_img, (ruler_x - 8, tick_y), (ruler_x + 8, tick_y), (220, 220, 220), 2)
            cv2.putText(
                annotated_img,
                f"{pct_tick}%",
                (ruler_x - 48, tick_y + 5),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (230, 230, 230),
                1,
                cv2.LINE_AA,
            )

        # 5b. Draw horizontal door position line across the door width
        curr_y = detected_y if detected_y is not None else int(y_closed - (open_percent / 100.0) * travel_px)
        left_bound = int(DOOR_FRAME_LEFT * scale_x)
        right_bound = int(DOOR_FRAME_RIGHT * scale_x)
        cv2.line(annotated_img, (left_bound, curr_y), (right_bound, curr_y), theme_color, 2, cv2.LINE_AA)

        # 5c. Draw detected tag bounding box
        if marker_box is not None:
            mx, my, mw, mh = marker_box
            cv2.rectangle(annotated_img, (mx, my), (mx + mw, my + mh), theme_color, 2)
            tag_label = f"TAG: {best_score*100:.0f}%"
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

        # 5d. Status card overlay with graphical progress bar
        card_x, card_y = 20, 75
        card_w, card_h = 490, 100
        overlay = annotated_img.copy()
        cv2.rectangle(overlay, (card_x, card_y), (card_x + card_w, card_y + card_h), (20, 24, 33), -1)
        cv2.addWeighted(overlay, 0.85, annotated_img, 0.15, 0, annotated_img)
        cv2.rectangle(annotated_img, (card_x, card_y), (card_x + card_w, card_y + card_h), theme_color, 2)

        # Status & percentage title
        display_status = f"{status_text} ({open_percent}%)"
        cv2.putText(
            annotated_img,
            display_status,
            (card_x + 15, card_y + 38),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.85,
            theme_color,
            2,
            cv2.LINE_AA,
        )

        # Confidence & inference time text
        conf_str = f"Tag: {best_score*100:.0f}%" if tag_detected else "Lifted"
        card_subtext = f"{conf_str} | {inference_ms:.0f}ms"
        cv2.putText(
            annotated_img,
            card_subtext,
            (card_x + 285, card_y + 35),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.48,
            (210, 215, 225),
            1,
            cv2.LINE_AA,
        )

        # Visual progress bar
        bar_x, bar_y = card_x + 15, card_y + 55
        bar_w, bar_h = card_w - 30, 24
        cv2.rectangle(annotated_img, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (40, 45, 58), -1)
        fill_w = int(bar_w * (open_percent / 100.0))
        if fill_w > 0:
            cv2.rectangle(annotated_img, (bar_x, bar_y), (bar_x + fill_w, bar_y + bar_h), theme_color, -1)
        cv2.rectangle(annotated_img, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (160, 165, 180), 1)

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
        "y_pos": detected_y,
        "marker_box": marker_box,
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
            if duration and (time.time() - start_time) >= duration:
                print(f"Completed tracking duration ({duration}s).")
                break

            t_now = datetime.now().strftime("%H:%M:%S")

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

            if last_pct is None:
                motion = "INITIAL"
            elif pct > last_pct + 1:
                motion = "▲ OPENING"
            elif pct < last_pct - 1:
                motion = "▼ CLOSING"
            else:
                motion = "● IDLE"

            last_pct = pct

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

    sys.exit(0 if result["is_closed"] else 1)


if __name__ == "__main__":
    main()
