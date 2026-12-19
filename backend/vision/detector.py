"""Garage Door ArUco Marker Detector & Height Calculator.

Detects ArUco marker #0 (DICT_4X4_50) in a camera frame, validates its position
and size against calibration.json, converts its vertical centre to an open
percentage (0–100%), and optionally renders an annotated HUD image.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

import cv2
import numpy as np

from backend.resilience.persistence import read_json_strict, write_json_atomic

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALIBRATION_PATH = PROJECT_ROOT / "calibration.json"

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
    "closed_deadband_percent": 3.0,
    "open_deadband_percent": 95.0,
    "confirm_closed_frames": 3,
    "confirm_open_frames": 2,
    "miss_hold_frames": 4,
    "motion_deadband_percent": 2.0,
    "settle_frames": 3,
    "open_grace_sec": 10.0,
    "close_grace_sec": 15.0,
    "position_window": 3,
    "y_plausibility_margin_ratio": 0.15,
    "marker_size_tolerance": 0.35,
    "health_window": 20,
    "min_detection_rate": 0.6,
}

_CALIBRATION_CACHE: Dict[str, Any] = {}
_CALIBRATION_MTIME: float = 0.0
_CALIBRATION_WARNED_MTIME: float | None = 0.0


def load_calibration(path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Load calibration.json with mtime caching and last-known-good fallback."""
    global _CALIBRATION_CACHE, _CALIBRATION_MTIME, _CALIBRATION_WARNED_MTIME
    calib_file = Path(path or os.environ.get("CALIBRATION_FILE") or DEFAULT_CALIBRATION_PATH).resolve()

    if not calib_file.exists():
        return dict(DEFAULT_CALIBRATION)

    mtime: float | None = None
    try:
        mtime = calib_file.stat().st_mtime
        if _CALIBRATION_CACHE and mtime == _CALIBRATION_MTIME:
            return _CALIBRATION_CACHE

        data = read_json_strict(calib_file)
        if not isinstance(data, dict):
            raise TypeError(f"calibration file must contain a JSON object, got {type(data).__name__}")
        merged = dict(DEFAULT_CALIBRATION)
        merged.update(data)
        _CALIBRATION_CACHE = merged
        _CALIBRATION_MTIME = mtime
        return _CALIBRATION_CACHE
    except Exception as e:
        if mtime != _CALIBRATION_WARNED_MTIME:
            _CALIBRATION_WARNED_MTIME = mtime
            print(f"[Detector] Warning: failed to read calibration file {calib_file}: {e}", file=sys.stderr)
        return _CALIBRATION_CACHE if _CALIBRATION_CACHE else dict(DEFAULT_CALIBRATION)


def save_calibration(new_data: Dict[str, Any], path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Atomically save updated calibration settings to calibration.json."""
    global _CALIBRATION_CACHE, _CALIBRATION_MTIME
    calib_file = Path(path or os.environ.get("CALIBRATION_FILE") or DEFAULT_CALIBRATION_PATH).resolve()

    current = load_calibration(calib_file)
    current.update(new_data)
    current["updated_at"] = datetime.now().isoformat()

    calib_file.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(calib_file, current)

    _CALIBRATION_CACHE = current
    _CALIBRATION_MTIME = calib_file.stat().st_mtime
    return _CALIBRATION_CACHE


# ---------------------------------------------------------------------------
# ArUco detectors & lighting-adaptive preprocessing
# ---------------------------------------------------------------------------

ARUCO_TARGET_ID = 0
_ARUCO_DICT = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50) if hasattr(cv2, "aruco") else None

_ARUCO_PARAMS = cv2.aruco.DetectorParameters() if _ARUCO_DICT is not None else None
if _ARUCO_PARAMS is not None and hasattr(cv2.aruco, "CORNER_REFINE_SUBPIX"):
    _ARUCO_PARAMS.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
_ARUCO_DETECTOR = (
    cv2.aruco.ArucoDetector(_ARUCO_DICT, _ARUCO_PARAMS)
    if (_ARUCO_DICT is not None and hasattr(cv2.aruco, "ArucoDetector"))
    else None
)

_ARUCO_PARAMS_LOWLIGHT = cv2.aruco.DetectorParameters() if _ARUCO_DICT is not None else None
if _ARUCO_PARAMS_LOWLIGHT is not None:
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshWinSizeMin = 3
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshWinSizeMax = 73
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshWinSizeStep = 10
    _ARUCO_PARAMS_LOWLIGHT.adaptiveThreshConstant = 5
    _ARUCO_PARAMS_LOWLIGHT.minMarkerPerimeterRate = 0.01
    _ARUCO_PARAMS_LOWLIGHT.errorCorrectionRate = 0.9
    if hasattr(cv2.aruco, "CORNER_REFINE_SUBPIX"):
        _ARUCO_PARAMS_LOWLIGHT.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
_ARUCO_DETECTOR_LOWLIGHT = (
    cv2.aruco.ArucoDetector(_ARUCO_DICT, _ARUCO_PARAMS_LOWLIGHT)
    if (_ARUCO_DICT is not None and hasattr(cv2.aruco, "ArucoDetector"))
    else None
)

_CLAHE = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
_CLAHE_LOWLIGHT = cv2.createCLAHE(clipLimit=4.0, tileGridSize=(4, 4))
LOWLIGHT_BRIGHTNESS_THRESHOLD = 80
_GAMMA_LUT: np.ndarray = np.array(
    [min(255, int((i / 255.0) ** 0.55 * 255)) for i in range(256)], dtype=np.uint8
)


def _to_gray(img: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img


def preprocess_for_detection(img_color: np.ndarray) -> Tuple[np.ndarray, bool]:
    """Apply CLAHE (normal) or gamma lift + aggressive CLAHE (low-light/IR)."""
    gray = _to_gray(img_color)
    if float(np.mean(gray)) >= LOWLIGHT_BRIGHTNESS_THRESHOLD:
        return _CLAHE.apply(gray), False
    return _CLAHE_LOWLIGHT.apply(_GAMMA_LUT[gray]), True


def _detect_marker(
    img: np.ndarray,
    target_id: int = ARUCO_TARGET_ID,
    c_bounds: Optional[Tuple[int, int, int, int]] = None,
    lowlight: bool = False,
) -> Optional[Dict[str, Any]]:
    """Detect ArUco marker in an image or ROI, returning geometry in full-frame coords."""
    if _ARUCO_DICT is None:
        return None

    if c_bounds is not None:
        x0, x1, y0, y1 = c_bounds
        roi = img[y0:y1, x0:x1]
        x_off, y_off = x0, y0
    else:
        roi = img
        x_off, y_off = 0, 0

    gray = _to_gray(roi)
    if lowlight:
        gray = cv2.GaussianBlur(gray, (5, 5), 0)

    detector = _ARUCO_DETECTOR_LOWLIGHT if (lowlight and _ARUCO_DETECTOR_LOWLIGHT is not None) else _ARUCO_DETECTOR
    if detector is not None:
        corners, ids, _ = detector.detectMarkers(gray)
    else:
        params = _ARUCO_PARAMS_LOWLIGHT if lowlight else _ARUCO_PARAMS
        corners, ids, _ = cv2.aruco.detectMarkers(gray, _ARUCO_DICT, parameters=params)

    if ids is None:
        return None

    for idx, mid in enumerate(ids.flatten()):
        if mid == target_id or target_id < 0:
            pts = corners[idx][0] + np.array([x_off, y_off], dtype=np.float32)
            x_min, x_max = float(np.min(pts[:, 0])), float(np.max(pts[:, 0]))
            y_min, y_max = float(np.min(pts[:, 1])), float(np.max(pts[:, 1]))
            width = max(1, int(round(x_max - x_min)))
            height = max(1, int(round(y_max - y_min)))
            return {
                "id": int(mid),
                "center_x": int(round(float(np.mean(pts[:, 0])))),
                "center_y": int(round(float(np.mean(pts[:, 1])))),
                "width": width,
                "height": height,
                "box": (int(x_min), int(y_min), width, height),
                "corners": pts,
                "confidence": 1.0,
            }
    return None


def find_aruco_marker(img: np.ndarray, target_id: int = ARUCO_TARGET_ID) -> Optional[Dict[str, Any]]:
    """Detect an ArUco fiducial marker in a raw image frame."""
    return _detect_marker(img, target_id=target_id)


def check_plausibility(
    detection: Dict[str, Any],
    calib: Mapping[str, Any],
    scale_x: float,
    scale_y: float,
) -> Tuple[bool, Optional[str]]:
    """Validate that a detected marker lies within the calibrated door bounds and size."""
    def _get(name: str) -> Any:
        return calib.get(name, DEFAULT_CALIBRATION[name])

    y_closed = float(_get("y_closed"))
    y_open = float(_get("y_open"))
    if y_closed <= y_open:
        return False, "degenerate_calibration"

    travel = (y_closed - y_open) * scale_y
    margin = float(_get("y_plausibility_margin_ratio")) * travel
    datum_y = detection["datum_y"]
    if datum_y < y_open * scale_y - margin or datum_y > y_closed * scale_y + margin:
        return False, "out_of_travel"

    box_x, _, box_w, _ = detection["box"]
    if box_x < float(_get("door_frame_left")) * scale_x or box_x + box_w > float(_get("door_frame_right")) * scale_x:
        return False, "outside_door_frame"

    marker_width_px = calib.get("marker_width_px")
    if marker_width_px is not None:
        expected_w = float(marker_width_px) * scale_x
        if abs(box_w - expected_w) > float(_get("marker_size_tolerance")) * expected_w:
            return False, "implausible_size"

    return True, None


# ---------------------------------------------------------------------------
# Image loading & HUD annotation
# ---------------------------------------------------------------------------

def _load_image(image_input: Union[str, Path, bytes, np.ndarray]) -> np.ndarray:
    if isinstance(image_input, (str, Path)):
        img = cv2.imread(str(image_input))
        if img is None:
            raise FileNotFoundError(f"Could not read image file: {image_input}")
        return img
    if isinstance(image_input, bytes):
        img = cv2.imdecode(np.frombuffer(image_input, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("Could not decode image from provided bytes.")
        return img
    if isinstance(image_input, np.ndarray):
        return image_input.copy()
    raise TypeError(f"Unsupported image input type: {type(image_input)}")


def _annotate_frame(
    img_color: np.ndarray,
    enhanced_gray: np.ndarray,
    lowlight: bool,
    status: str,
    open_percent: Optional[int],
    valid: bool,
    tracking_mode: str,
    inference_ms: float,
    detected_y: Optional[int],
    aruco_corners: Optional[np.ndarray],
    y_closed: int,
    y_open: int,
    c_xmin: int,
    calib: Mapping[str, Any],
    scale_x: float,
    output_path: Optional[Union[str, Path]],
) -> Optional[str]:
    """Render elevation ruler, marker outline, and status card onto the frame."""
    annotated = cv2.merge([enhanced_gray, enhanced_gray, enhanced_gray]) if lowlight else img_color.copy()
    travel_px = max(1, y_closed - y_open)

    theme_map = {
        "CLOSED": ((60, 210, 80), "DOOR CLOSED"),
        "OPEN": ((60, 70, 240), "DOOR OPEN"),
        "UNKNOWN": ((130, 130, 130), "DOOR UNKNOWN"),
    }
    theme_color, status_text = theme_map.get(status, ((0, 190, 255), f"DOOR {open_percent}%"))

    # Vertical height ruler
    door_left = int(calib.get("door_frame_left", 650) * scale_x)
    door_right = int(calib.get("door_frame_right", 1450) * scale_x)
    ruler_x = max(25, min(door_left - 30, c_xmin - 20))
    cv2.line(annotated, (ruler_x, y_open), (ruler_x, y_closed), (220, 220, 220), 2)
    for pct_tick in (0, 25, 50, 75, 100):
        tick_y = int(y_closed - (pct_tick / 100.0) * travel_px)
        cv2.line(annotated, (ruler_x - 8, tick_y), (ruler_x + 8, tick_y), (220, 220, 220), 2)
        cv2.putText(annotated, f"{pct_tick}%", (ruler_x - 48, tick_y + 5),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (230, 230, 230), 1, cv2.LINE_AA)

    # Horizontal door position line
    curr_y = detected_y if detected_y is not None else (
        int(y_closed - (open_percent / 100.0) * travel_px) if open_percent is not None else None
    )
    if curr_y is not None:
        cv2.line(annotated, (door_left, curr_y), (door_right, curr_y), theme_color, 2, cv2.LINE_AA)

    # ArUco marker polygon
    if aruco_corners is not None:
        pts_int = np.int32(aruco_corners).reshape((-1, 1, 2))
        cv2.polylines(annotated, [pts_int], True, (0, 240, 255), 3, cv2.LINE_AA)
        cv2.putText(annotated, "ARUCO #0 (100%)",
                    (int(pts_int[0, 0, 0]), max(int(pts_int[0, 0, 1]) - 10, 25)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 240, 255), 2, cv2.LINE_AA)

    # Status card & progress bar
    card_x, card_y, card_w, card_h = 20, 75, 490, 100
    overlay = annotated.copy()
    cv2.rectangle(overlay, (card_x, card_y), (card_x + card_w, card_y + card_h), (20, 24, 33), -1)
    cv2.addWeighted(overlay, 0.85, annotated, 0.15, 0, annotated)
    cv2.rectangle(annotated, (card_x, card_y), (card_x + card_w, card_y + card_h), theme_color, 2)

    title = status_text if open_percent is None else f"{status_text} ({open_percent}%)"
    cv2.putText(annotated, title, (card_x + 15, card_y + 38),
                cv2.FONT_HERSHEY_SIMPLEX, 0.85, theme_color, 2, cv2.LINE_AA)

    conf_str = "ArUco: 100%" if (tracking_mode == "ARUCO" and valid) else (
        "Tag rejected" if tracking_mode == "ARUCO" else "No tag"
    )
    cv2.putText(annotated, f"{conf_str} | {inference_ms:.0f}ms", (card_x + 285, card_y + 35),
                cv2.FONT_HERSHEY_SIMPLEX, 0.48, (210, 215, 225), 1, cv2.LINE_AA)

    bar_x, bar_y, bar_w, bar_h = card_x + 15, card_y + 55, card_w - 30, 24
    cv2.rectangle(annotated, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (40, 45, 58), -1)
    if open_percent is not None:
        fill_w = int(bar_w * (open_percent / 100.0))
        if fill_w > 0:
            cv2.rectangle(annotated, (bar_x, bar_y), (bar_x + fill_w, bar_y + bar_h), theme_color, -1)
    cv2.rectangle(annotated, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (160, 165, 180), 1)
    bar_text = f"{open_percent}% OPEN" if open_percent is not None else "NO POSITION"
    cv2.putText(annotated, bar_text, (bar_x + bar_w // 2 - 45, bar_y + 17),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)

    if not output_path:
        return None
    save_path = Path(output_path)
    save_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(save_path), annotated)
    return str(save_path)


# ---------------------------------------------------------------------------
# Public detection entry point
# ---------------------------------------------------------------------------

def detect_garage_status(
    image_input: Union[str, Path, bytes, np.ndarray],
    annotate: bool = False,
    output_annotated_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Detect ArUco marker #0 in a frame and compute door open percentage."""
    img_color = _load_image(image_input)
    h_img, w_img = img_color.shape[:2]

    calib = load_calibration()
    ref_w, ref_h = calib.get("reference_resolution", [2304, 1296])
    scale_x = w_img / float(ref_w)
    scale_y = h_img / float(ref_h)

    y_closed = int(calib.get("y_closed", 796) * scale_y)
    y_open = int(calib.get("y_open", 240) * scale_y)
    travel_px = max(1, y_closed - y_open)

    t_start = time.perf_counter()
    c_xmin = int(w_img * calib.get("corridor_x_min_ratio", 0.32))
    c_xmax = int(w_img * calib.get("corridor_x_max_ratio", 0.58))
    c_ymin = int(h_img * calib.get("corridor_y_min_ratio", 0.12))
    c_ymax = int(h_img * calib.get("corridor_y_max_ratio", 0.75))

    enhanced_gray, lowlight = preprocess_for_detection(img_color)
    detect_img = enhanced_gray if lowlight else img_color

    # Search the fast corridor ROI first, then fall back to the full frame
    aruco = _detect_marker(detect_img, ARUCO_TARGET_ID, (c_xmin, c_xmax, c_ymin, c_ymax), lowlight=lowlight)
    if aruco is None:
        aruco = _detect_marker(detect_img, ARUCO_TARGET_ID, None, lowlight=lowlight)

    inference_ms = round((time.perf_counter() - t_start) * 1000, 1)

    tag_detected = aruco is not None
    tracking_mode = "ARUCO" if tag_detected else "NONE"
    detected_y: Optional[int] = aruco["center_y"] if aruco else None
    marker_box = aruco["box"] if aruco else None
    aruco_corners = aruco["corners"] if aruco else None

    valid = False
    rejection_reason: Optional[str] = None
    if tag_detected and detected_y is not None:
        valid, rejection_reason = check_plausibility(
            {"datum_y": detected_y, "box": marker_box}, calib, scale_x, scale_y
        )

    if not valid:
        open_percent: Optional[int] = None
        status = "UNKNOWN"
        is_closed = False
        is_open = False
    else:
        raw_pct = ((y_closed - detected_y) / travel_px) * 100.0
        open_percent = int(round(np.clip(raw_pct, 0.0, 100.0)))
        if open_percent <= calib.get("closed_deadband_percent", 3.0):
            status, open_percent, is_closed, is_open = "CLOSED", 0, True, False
        elif open_percent >= calib.get("open_deadband_percent", 95.0):
            status, open_percent, is_closed, is_open = "OPEN", 100, False, True
        else:
            status, is_closed, is_open = "PARTIALLY_OPEN", False, False

    annotated_saved_path = None
    if annotate or output_annotated_path:
        annotated_saved_path = _annotate_frame(
            img_color=img_color,
            enhanced_gray=enhanced_gray,
            lowlight=lowlight,
            status=status,
            open_percent=open_percent,
            valid=valid,
            tracking_mode=tracking_mode,
            inference_ms=inference_ms,
            detected_y=detected_y,
            aruco_corners=aruco_corners,
            y_closed=y_closed,
            y_open=y_open,
            c_xmin=c_xmin,
            calib=calib,
            scale_x=scale_x,
            output_path=output_annotated_path,
        )

    return {
        "status": status,
        "open_percent": open_percent,
        "is_closed": is_closed,
        "is_open": is_open,
        "confidence": 1.0 if tag_detected else 0.0,
        "inference_ms": inference_ms,
        "tag_detected": tag_detected,
        "valid": valid,
        "rejection_reason": rejection_reason,
        "datum_y": detected_y,
        "tracking_mode": tracking_mode,
        "y_pos": detected_y,
        "marker_box": marker_box,
        "annotated_path": annotated_saved_path,
        "lowlight": lowlight,
        "y_closed": y_closed,
        "y_open": y_open,
        "tag_panel": calib.get("tag_panel", "middle"),
    }
