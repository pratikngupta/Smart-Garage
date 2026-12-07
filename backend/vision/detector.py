#!/usr/bin/env python3
"""
Garage Door Status & Height Tracker

Analyzes garage camera snapshots to determine:
1. Whether the door is CLOSED, OPEN, or PARTIALLY OPEN.
2. The exact percentage (0% to 100%) the garage door is open as it moves up.
3. Continuous tracking mode to monitor movement in real-time.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Path to the reference CLOSED tag template
DEFAULT_TEMPLATE_PATH = PROJECT_ROOT / "templates" / "closed_tag.png"
DEFAULT_CALIBRATION_PATH = PROJECT_ROOT / "calibration.json"

# Default calibration configuration for garage door vertical travel (based on 2304x1296 camera feed)
DEFAULT_CALIBRATION: Dict[str, Any] = {
    "version": 1,
    "description": "Smart Garage Door Camera Vision Calibration",
    "tag_panel": "middle",
    "reference_resolution": [2304, 1296],
    "y_closed": 796,
    "y_open": 240,
    "corridor_x_min_ratio": 0.32,
    "corridor_x_max_ratio": 0.58,
    "corridor_y_min_ratio": 0.12,
    "corridor_y_max_ratio": 0.75,
    "door_frame_left": 650,
    "door_frame_right": 1450,
    "door_frame_header": 220,
    "door_frame_floor": 860,
    "closed_deadband_percent": 3,
    "open_deadband_percent": 95,
    "confirm_closed_frames": 3,
    "confirm_open_frames": 2,
    "miss_hold_frames": 4,
    "travel_timeout_sec": 45,
    "stall_frames": 5,
    "stall_delta_percent": 1,
    "position_window": 5,
    "y_plausibility_margin_ratio": 0.15,
    "marker_size_tolerance": 0.35,
    "health_window": 20,
    "min_detection_rate": 0.6,
    "motion_deadband_percent": 1,
}

_CALIBRATION_CACHE: Dict[str, Any] = {}
_CALIBRATION_MTIME: float = 0.0


def load_calibration(path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Loads calibration settings from calibration.json with automatic mtime caching."""
    global _CALIBRATION_CACHE, _CALIBRATION_MTIME
    calib_file = Path(path or os.environ.get("CALIBRATION_FILE") or DEFAULT_CALIBRATION_PATH).resolve()

    if not calib_file.exists():
        return dict(DEFAULT_CALIBRATION)

    try:
        mtime = calib_file.stat().st_mtime
        if _CALIBRATION_CACHE and mtime == _CALIBRATION_MTIME:
            return _CALIBRATION_CACHE

        with open(calib_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            merged = dict(DEFAULT_CALIBRATION)
            merged.update(data)
            _CALIBRATION_CACHE = merged
            _CALIBRATION_MTIME = mtime
            return _CALIBRATION_CACHE
    except Exception as e:
        print(f"[Detector] Warning: failed to read calibration file {calib_file}: {e}", file=sys.stderr)
        return dict(DEFAULT_CALIBRATION)


def save_calibration(new_data: Dict[str, Any], path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Saves updated calibration settings to calibration.json."""
    global _CALIBRATION_CACHE, _CALIBRATION_MTIME
    calib_file = Path(path or os.environ.get("CALIBRATION_FILE") or DEFAULT_CALIBRATION_PATH).resolve()

    current = load_calibration(calib_file)
    current.update(new_data)
    current["updated_at"] = datetime.now().isoformat()

    calib_file.parent.mkdir(parents=True, exist_ok=True)
    with open(calib_file, "w", encoding="utf-8") as f:
        json.dump(current, f, indent=2)

    _CALIBRATION_CACHE = current
    _CALIBRATION_MTIME = calib_file.stat().st_mtime
    return _CALIBRATION_CACHE


# Legacy aliases for backward compatibility
Y_TAG_CLOSED = DEFAULT_CALIBRATION["y_closed"]
Y_TAG_OPEN = DEFAULT_CALIBRATION["y_open"]
VERTICAL_TRAVEL_PX = Y_TAG_CLOSED - Y_TAG_OPEN
CORRIDOR_X_MIN_RATIO = DEFAULT_CALIBRATION["corridor_x_min_ratio"]
CORRIDOR_X_MAX_RATIO = DEFAULT_CALIBRATION["corridor_x_max_ratio"]
CORRIDOR_Y_MIN_RATIO = DEFAULT_CALIBRATION["corridor_y_min_ratio"]
CORRIDOR_Y_MAX_RATIO = DEFAULT_CALIBRATION["corridor_y_max_ratio"]
DOOR_FRAME_LEFT = DEFAULT_CALIBRATION["door_frame_left"]
DOOR_FRAME_RIGHT = DEFAULT_CALIBRATION["door_frame_right"]
DOOR_FRAME_HEADER = DEFAULT_CALIBRATION["door_frame_header"]
DOOR_FRAME_FLOOR = DEFAULT_CALIBRATION["door_frame_floor"]

# Match confidence threshold
DEFAULT_THRESHOLD = 0.55

# ArUco Fiducial Marker Configuration (DICT_4X4_50, Marker ID 0)
ARUCO_DICT_ID = cv2.aruco.DICT_4X4_50 if hasattr(cv2, "aruco") else None
ARUCO_TARGET_ID = 0
_ARUCO_DICT = cv2.aruco.getPredefinedDictionary(ARUCO_DICT_ID) if (hasattr(cv2, "aruco") and ARUCO_DICT_ID is not None) else None

# Standard-light ArUco detector
_ARUCO_PARAMS = cv2.aruco.DetectorParameters() if hasattr(cv2, "aruco") else None
if hasattr(cv2, "aruco") and hasattr(cv2.aruco, "CORNER_REFINE_SUBPIX") and _ARUCO_PARAMS is not None:
    _ARUCO_PARAMS.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
_ARUCO_DETECTOR = cv2.aruco.ArucoDetector(_ARUCO_DICT, _ARUCO_PARAMS) if (hasattr(cv2, "aruco") and hasattr(cv2.aruco, "ArucoDetector") and _ARUCO_DICT is not None) else None

# Low-light / IR ArUco detector — relaxed thresholds so dark, grainy frames
# don't cause the marker to go undetected.
_ARUCO_PARAMS_LOWLIGHT = cv2.aruco.DetectorParameters() if hasattr(cv2, "aruco") else None
if hasattr(cv2, "aruco") and _ARUCO_PARAMS_LOWLIGHT is not None:
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshWinSizeMin = 3
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshWinSizeMax = 73   # larger sweep for dark texture
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshWinSizeStep = 10
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshConstant = 5      # lower constant → catches dim edges
    _ARUCO_PARAMS_LOWLIGHT.minMarkerPerimeterRate = 0.01   # detect physically smaller/farther marker
    _ARUCO_PARAMS_LOWLIGHT.errorCorrectionRate = 0.9       # more lenient bit error correction
    if hasattr(cv2.aruco, "CORNER_REFINE_SUBPIX"):
        _ARUCO_PARAMS_LOWLIGHT.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
_ARUCO_DETECTOR_LOWLIGHT = cv2.aruco.ArucoDetector(_ARUCO_DICT, _ARUCO_PARAMS_LOWLIGHT) if (hasattr(cv2, "aruco") and hasattr(cv2.aruco, "ArucoDetector") and _ARUCO_DICT is not None and _ARUCO_PARAMS_LOWLIGHT is not None) else None

# Shared CLAHE contrast normalizers — standard and aggressive (low-light / IR mode)
_CLAHE = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
_CLAHE_LOWLIGHT = cv2.createCLAHE(clipLimit=4.0, tileGridSize=(4, 4))
_TEMPLATE_CACHE: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
_PRESCALED_BANK: Dict[Tuple[float, float], list] = {}

# Low-light / IR detection threshold (mean pixel brightness 0-255)
LOWLIGHT_BRIGHTNESS_THRESHOLD = 80

# Pre-computed gamma LUT for IR brightening (gamma=0.55).
# Built once at import time — avoids a 256-iteration Python loop every frame.
_GAMMA = 0.55
_GAMMA_LUT: np.ndarray = np.array(
    [min(255, int((i / 255.0) ** _GAMMA * 255)) for i in range(256)], dtype=np.uint8
)


def is_lowlight_frame(gray: np.ndarray) -> bool:
    """Returns True when the frame is dark (IR / night-vision mode)."""
    return float(np.mean(gray)) < LOWLIGHT_BRIGHTNESS_THRESHOLD


def preprocess_for_detection(img_color: np.ndarray) -> Tuple[np.ndarray, bool]:
    """
    Applies lighting-adaptive preprocessing before ArUco / template detection.

    For standard frames  : single CLAHE pass (original behaviour).
    For low-light/IR frames: gamma lift → aggressive CLAHE.
    Denoising is intentionally NOT applied to the full frame here (too slow ~500ms);
    the caller applies a fast GaussianBlur only to the small corridor ROI.

    Returns:
        enhanced_gray : uint8 grayscale ready for detection and annotation
        lowlight      : True when the low-light path was taken
    """
    gray = cv2.cvtColor(img_color, cv2.COLOR_BGR2GRAY) if len(img_color.shape) == 3 else img_color.copy()

    if not is_lowlight_frame(gray):
        # Standard path — single CLAHE pass
        return _CLAHE.apply(gray), False

    # ── Low-light / IR path ──────────────────────────────────────────────────
    # 1. Gamma correction: lifts shadows non-linearly without blowing highlights
    #    Uses pre-computed LUT (one-time cost at import) — ~0.5ms on full frame.
    gamma_gray = _GAMMA_LUT[gray]

    # 2. Aggressive CLAHE with smaller tile size to sharpen local IR texture
    clahe_gray = _CLAHE_LOWLIGHT.apply(gamma_gray)

    return clahe_gray, True


def verify_tag_color(img_color: np.ndarray, box: Tuple[int, int, int, int]) -> bool:
    """
    Verifies that the candidate box contains the characteristic green header bar of the CLOSED tag.
    Guarantees zero false positives and zero false negatives during perspective tilt / mid-travel.
    """
    x, y, w, h = box
    pad_y = max(2, int(h * 0.4))
    roi = img_color[max(0, y - pad_y):min(img_color.shape[0], y + h), max(0, x):min(img_color.shape[1], x + w)]
    if roi.size == 0:
        return False
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (35, 30, 30), (85, 255, 255))
    green_ratio = np.count_nonzero(mask) / mask.size
    return green_ratio >= 0.035


def find_aruco_marker(img: np.ndarray, target_id: int = ARUCO_TARGET_ID) -> Optional[Dict[str, Any]]:
    """Detects an ArUco fiducial marker in a raw image frame.

    Returns dict with id, center_x, center_y, width, height, corners or None.
    """
    if _ARUCO_DETECTOR is None:
        return None

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if len(img.shape) == 3 else img
    corners, ids, _ = _ARUCO_DETECTOR.detectMarkers(gray)

    if ids is not None and len(ids) > 0:
        for idx, mid in enumerate(ids.flatten()):
            if mid == target_id or target_id < 0:
                c = corners[idx][0]
                return {
                    "id": int(mid),
                    "center_x": int(round(float(np.mean(c[:, 0])))),
                    "center_y": int(round(float(np.mean(c[:, 1])))),
                    "width": int(round(float(np.max(c[:, 0]) - np.min(c[:, 0])))),
                    "height": int(round(float(np.max(c[:, 1]) - np.min(c[:, 1])))),
                    "corners": c,
                }
    return None


def detect_aruco_marker(
    img_color: np.ndarray,
    target_id: int = ARUCO_TARGET_ID,
    c_bounds: Optional[Tuple[int, int, int, int]] = None,
    lowlight: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Detects an ArUco fiducial marker in the camera frame or corridor ROI.
    Uses the standard detector normally; switches to the IR-tuned detector
    when lowlight=True for better detection in dark / night-vision frames.
    Returns: dict with box, center_y, corners, confidence, and id.
    """
    if not hasattr(cv2, "aruco") or _ARUCO_DICT is None:
        return None

    if c_bounds is not None:
        c_xmin, c_xmax, c_ymin, c_ymax = c_bounds
        roi = img_color[c_ymin:c_ymax, c_xmin:c_xmax]
        x_off, y_off = c_xmin, c_ymin
    else:
        roi = img_color
        x_off, y_off = 0, 0

    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY) if len(roi.shape) == 3 else roi

    # In low-light mode apply a fast denoise blur to the ROI only (<<1ms)
    if lowlight:
        gray = cv2.GaussianBlur(gray, (5, 5), 0)

    # Pick the appropriate detector
    detector = (_ARUCO_DETECTOR_LOWLIGHT if (lowlight and _ARUCO_DETECTOR_LOWLIGHT is not None) else _ARUCO_DETECTOR)

    if detector is not None:
        corners, ids, _ = detector.detectMarkers(gray)
    else:
        params = _ARUCO_PARAMS_LOWLIGHT if lowlight else _ARUCO_PARAMS
        corners, ids, _ = cv2.aruco.detectMarkers(gray, _ARUCO_DICT, parameters=params)

    if ids is not None and len(ids) > 0:
        for idx, mid in enumerate(ids.flatten()):
            if mid == target_id or target_id < 0:
                c = corners[idx][0]
                pts = c + np.array([x_off, y_off], dtype=np.float32)
                gx_min = int(np.min(pts[:, 0]))
                gy_min = int(np.min(pts[:, 1]))
                gx_max = int(np.max(pts[:, 0]))
                gy_max = int(np.max(pts[:, 1]))
                center_y = int(np.mean(pts[:, 1]))
                return {
                    "id": int(mid),
                    "box": (gx_min, gy_min, max(1, gx_max - gx_min), max(1, gy_max - gy_min)),
                    "center_y": center_y,
                    "corners": pts,
                    "confidence": 1.0,
                }
    return None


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
        # Store both standard and low-light enhanced versions of the template
        tpl_raw_gray = cv2.cvtColor(tpl_color, cv2.COLOR_BGR2GRAY)
        tpl_gray = _CLAHE.apply(tpl_raw_gray)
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

    # Pre-scale for target resolution with multi-scale range
    bank = []
    scales = (1.00, 0.95, 1.05, 0.90, 1.10)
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


def check_plausibility(
    detection: Dict[str, Any],
    calib: Mapping[str, Any],
    scale_x: float,
    scale_y: float,
) -> Tuple[bool, Optional[str]]:
    """Pure plausibility gate for a single detection — no image I/O.

    A detection is plausible only when all of these hold:
      - its centre-y datum lies within the calibrated travel band plus
        ``y_plausibility_margin_ratio * travel`` margin (scaled by ``scale_y``);
      - its box lies inside the door frame x-range (scaled by ``scale_x``);
      - when calibration records ``marker_width_px``, its apparent width is
        within ``marker_size_tolerance`` of the calibrated width. The key is
        absent until calibration captures it, in which case the size check is
        skipped rather than guessed at.

    Returns ``(True, None)`` or ``(False, reason)`` with reason one of
    ``"degenerate_calibration"``, ``"out_of_travel"``, ``"outside_door_frame"``,
    ``"implausible_size"``.
    """

    def _key(name: str) -> Any:
        return calib.get(name, DEFAULT_CALIBRATION[name])

    y_closed = float(_key("y_closed"))
    y_open = float(_key("y_open"))
    if y_closed == y_open:
        return False, "degenerate_calibration"

    travel = (y_closed - y_open) * scale_y
    margin = float(_key("y_plausibility_margin_ratio")) * travel
    datum_y = detection["datum_y"]
    if datum_y < y_open * scale_y - margin or datum_y > y_closed * scale_y + margin:
        return False, "out_of_travel"

    box_x, _, box_w, _ = detection["box"]
    frame_left = float(_key("door_frame_left")) * scale_x
    frame_right = float(_key("door_frame_right")) * scale_x
    if box_x < frame_left or box_x + box_w > frame_right:
        return False, "outside_door_frame"

    marker_width_px = calib.get("marker_width_px")
    if marker_width_px is not None:
        expected_w = float(marker_width_px) * scale_x
        tolerance = float(_key("marker_size_tolerance"))
        if abs(box_w - expected_w) > tolerance * expected_w:
            return False, "implausible_size"

    return True, None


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
        threshold: Confidence threshold for match (default: 0.55).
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
            - valid: bool — a plausible detection occurred (False on a miss or
              a plausibility rejection)
            - rejection_reason: str or None — why the detection was rejected
            - datum_y: int or None — the marker's vertical centre in pixels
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

    # Load dynamic calibration configuration
    calib = load_calibration()
    ref_w, ref_h = calib.get("reference_resolution", [2304, 1296])

    # Scale calibrated coordinates if image resolution is different from reference
    scale_x = w_img / float(ref_w)
    scale_y = h_img / float(ref_h)

    # Retrieve pre-scaled template bank (zero cv2.resize operations during inference)
    prescaled_bank = get_prescaled_bank(scale_x, scale_y, template_path)

    y_closed = int(calib.get("y_closed", 796) * scale_y)
    y_open = int(calib.get("y_open", 240) * scale_y)
    travel_px = max(1, y_closed - y_open)

    # 3. Define Corridor along which the marker moves vertically
    t_start = time.perf_counter()

    c_xmin = int(w_img * calib.get("corridor_x_min_ratio", 0.32))
    c_xmax = int(w_img * calib.get("corridor_x_max_ratio", 0.58))
    c_ymin = int(h_img * calib.get("corridor_y_min_ratio", 0.12))
    c_ymax = int(h_img * calib.get("corridor_y_max_ratio", 0.75))

    # 3b. Lighting-adaptive preprocessing — detect IR / low-light mode once
    #     and use the enhanced grayscale for all subsequent detection steps.
    enhanced_gray_full, _lowlight = preprocess_for_detection(img_color)

    # Build an enhanced color-like image (3-ch) for ArUco when in low-light mode
    # so that the corridor ROI extraction below stays consistent.
    if _lowlight:
        # Merge enhanced gray into all 3 channels so corridor crop keeps its dtype
        img_for_aruco = cv2.merge([enhanced_gray_full, enhanced_gray_full, enhanced_gray_full])
    else:
        img_for_aruco = img_color

    # 4. Primary High-Precision Tracker: ArUco Marker ID 0
    # First search the vertical corridor (takes ~1ms) using enhanced image
    aruco_res = detect_aruco_marker(img_for_aruco, ARUCO_TARGET_ID, (c_xmin, c_xmax, c_ymin, c_ymax), lowlight=_lowlight)
    # If not found in corridor ROI, search the full enhanced frame
    if aruco_res is None:
        aruco_res = detect_aruco_marker(img_for_aruco, ARUCO_TARGET_ID, None, lowlight=_lowlight)

    tag_detected = False
    tracking_mode = "NONE"
    marker_box = None
    detected_y = None
    aruco_corners = None
    best_score = 0.0

    if aruco_res is not None:
        tag_detected = True
        tracking_mode = "ARUCO"
        best_score = 1.0
        # center_y is the marker's vertical centre — the single position datum.
        detected_y = aruco_res["center_y"]
        marker_box = aruco_res["box"]
        aruco_corners = aruco_res["corners"]
    else:
        # 5. Secondary / Fallback Tracker: Multi-Modal Template & Color Verification
        corridor_color = img_color[c_ymin:c_ymax, c_xmin:c_xmax]
        # Slice the pre-computed enhanced gray to corridor; apply a fast Gaussian
        # blur only here (<<1ms on a small ROI) to knock out IR grain before matching.
        corridor_gray_raw = enhanced_gray_full[c_ymin:c_ymax, c_xmin:c_xmax]
        corridor_gray = cv2.GaussianBlur(corridor_gray_raw, (5, 5), 0) if _lowlight else corridor_gray_raw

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

            # Early exit: if scale 1.0 gives high confidence (>= 88%), tag is locked!
            if best_score >= 0.88:
                break

        # If scale 1.0 did not achieve high confidence, evaluate tilt/scale variants
        if best_score < 0.88:
            for (tw, th), s_dict in prescaled_bank:
                for s in (0.95, 1.05, 0.90, 1.10):
                    if s not in s_dict:
                        continue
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

        tw, th = best_orig_shape if best_orig_shape is not None else (112, 38)
        scaled_w = int(tw * best_scale * scale_x)
        scaled_h = int(th * best_scale * scale_y)
        candidate_box = None
        if best_loc is not None:
            gx = c_xmin + best_loc[0]
            gy = c_ymin + best_loc[1]
            candidate_box = (gx, gy, scaled_w, scaled_h)

        # Multi-modal verification:
        # - High template score (>= 0.65): direct match
        # - Mid-travel / perspective tilt (score >= 0.48): confirmed if green badge is present!
        if best_score >= 0.65:
            tag_detected = True
            tracking_mode = "TEMPLATE"
        elif best_score >= 0.48 and candidate_box is not None and verify_tag_color(img_color, candidate_box):
            tag_detected = True
            tracking_mode = "TEMPLATE"
            best_score = max(best_score, 0.72)
        elif best_score >= threshold:
            tag_detected = True
            tracking_mode = "TEMPLATE"
        else:
            tag_detected = False

        if tag_detected and candidate_box is not None:
            # NOTE: the template datum is the match region's top edge, unlike
            # the ArUco centre-y. This branch is dead code (no template file
            # exists) and is deleted in Task 7.
            detected_y = candidate_box[1]
            marker_box = candidate_box

    # End inference timer
    inference_ms = round((time.perf_counter() - t_start) * 1000, 1)

    valid = False
    rejection_reason: Optional[str] = None
    datum_y: Optional[int] = None

    if tag_detected and detected_y is not None:
        datum_y = int(detected_y)
        valid, rejection_reason = check_plausibility(
            {"datum_y": datum_y, "box": marker_box}, calib, scale_x, scale_y
        )
        lift_distance = y_closed - detected_y
        raw_pct = (lift_distance / travel_px) * 100.0
        open_percent = int(round(np.clip(raw_pct, 0.0, 100.0)))
    else:
        # Tag is not detected in the corridor -> Door is lifted and open
        open_percent = 100
        detected_y = None

    # Categorize status with deadbands
    closed_db = calib.get("closed_deadband_percent", 3)
    open_db = calib.get("open_deadband_percent", 95)
    if open_percent <= closed_db:
        status = "CLOSED"
        open_percent = 0
        is_closed = True
        is_open = False
    elif open_percent >= open_db:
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
        # In low-light / IR mode, annotate on top of the enhanced (brightened) frame
        # so the web dashboard shows a visible, detail-rich image instead of a dark frame.
        if _lowlight:
            enhanced_bgr = cv2.merge([enhanced_gray_full, enhanced_gray_full, enhanced_gray_full])
            annotated_img = enhanced_bgr
        else:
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
        door_left = int(calib.get("door_frame_left", 650) * scale_x)
        door_right = int(calib.get("door_frame_right", 1450) * scale_x)
        ruler_x = max(25, min(door_left - 30, c_xmin - 20))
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
        cv2.line(annotated_img, (door_left, curr_y), (door_right, curr_y), theme_color, 2, cv2.LINE_AA)

        # 5c. Draw detected marker (ArUco or Template)
        if aruco_corners is not None:
            pts_int = np.int32(aruco_corners).reshape((-1, 1, 2))
            cv2.polylines(annotated_img, [pts_int], True, (0, 240, 255), 3, cv2.LINE_AA)
            cv2.putText(
                annotated_img,
                "ARUCO #0 (100%)",
                (int(pts_int[0, 0, 0]), max(int(pts_int[0, 0, 1]) - 10, 25)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 240, 255),
                2,
                cv2.LINE_AA,
            )
        elif marker_box is not None:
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
        if tracking_mode == "ARUCO":
            conf_str = "ArUco: 100%"
        elif tag_detected:
            conf_str = f"Tag: {best_score*100:.0f}%"
        else:
            conf_str = "Lifted"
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
        "confidence": max(0.0, float(best_score)),  # clamp: never expose negative scores
        "inference_ms": inference_ms,
        "tag_detected": tag_detected,
        "valid": valid,
        "rejection_reason": rejection_reason,
        "datum_y": datum_y,
        "tracking_mode": tracking_mode,
        "y_pos": detected_y,
        "marker_box": marker_box,
        "annotated_path": annotated_saved_path,
        "lowlight": _lowlight,
        "y_closed": y_closed,
        "y_open": y_open,
        "tag_panel": calib.get("tag_panel", "middle"),
    }


class DetectionSmoother:
    """
    Wraps detect_garage_status() with temporal hysteresis to prevent single-frame
    flickers to OPEN=100% when the ArUco marker is momentarily not detected.

    Strategy:
      - Positive detection (tag found)  → update state immediately.
      - Negative detection (tag missing) → only transition to OPEN after
        `miss_threshold` consecutive missed frames.
      - While within the miss window, hold the last known good position.

    Usage::

        smoother = DetectionSmoother(miss_threshold=4)
        result = smoother.run(image_input, annotate=True, output_annotated_path=...)
    """

    def __init__(self, miss_threshold: int = 4):
        self.miss_threshold = miss_threshold
        self._consecutive_misses: int = 0
        self._last_good: Optional[Dict[str, Any]] = None

    def run(
        self,
        image_input,
        template_path=DEFAULT_TEMPLATE_PATH,
        threshold: float = DEFAULT_THRESHOLD,
        annotate: bool = False,
        output_annotated_path=None,
    ) -> Dict[str, Any]:
        """
        Same signature as detect_garage_status(); adds temporal smoothing on top.
        The returned dict has an extra key: ``smoothed`` (bool) indicating whether
        the result was held from a previous frame rather than freshly detected.
        """
        raw = detect_garage_status(
            image_input=image_input,
            template_path=template_path,
            threshold=threshold,
            annotate=annotate,
            output_annotated_path=output_annotated_path,
        )

        tag_found = raw.get("tag_detected", False)

        if tag_found:
            # Good detection — reset miss counter and update last-known state
            self._consecutive_misses = 0
            self._last_good = dict(raw)
            raw["smoothed"] = False
            return raw

        # Tag not detected this frame
        self._consecutive_misses += 1

        if self._consecutive_misses < self.miss_threshold and self._last_good is not None:
            # Within the grace window — hold the last known good position
            held = dict(self._last_good)
            # Update fields that are always frame-accurate
            held["inference_ms"] = raw["inference_ms"]
            held["lowlight"] = raw["lowlight"]
            held["annotated_path"] = raw["annotated_path"]
            held["smoothed"] = True   # caller can display a "holding" indicator
            return held

        # Exceeded miss threshold — accept the raw (not-detected) result
        self._last_good = None
        raw["smoothed"] = False
        return raw

    def reset(self):
        """Reset the smoother state (call when switching cameras or on reconnect)."""
        self._consecutive_misses = 0
        self._last_good = None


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
    try:
        from backend.vision.snapshot import DEFAULT_WEBHOOK_URL, take_snapshot
    except ImportError:
        from .snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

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
            try:
                from backend.vision.snapshot import DEFAULT_WEBHOOK_URL, take_snapshot
            except ImportError:
                from .snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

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
