#!/usr/bin/env python3
"""
Garage Camera Vision - Modern Live Web Dashboard

Provides a sleek, responsive, glassmorphic web dashboard for monitoring the garage
door in real-time, streaming camera frames with computer vision HUD overlays,
displaying live door height percentage, inference benchmarks, and triggering door controls.
"""

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import sys
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np

from detector import detect_garage_status, DetectionSmoother

from snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

DEFAULT_PORT = int(os.environ.get("WEB_PORT", "8080"))
DEFAULT_HOST = os.environ.get("WEB_HOST", "0.0.0.0")


def make_ws_frame(message: str) -> bytes:
    """Encode a text message into an unmasked RFC 6455 WebSocket frame (server to client)."""
    payload = message.encode("utf-8")
    length = len(payload)
    if length <= 125:
        header = bytes([0x81, length])
    elif length <= 65535:
        header = bytes([0x81, 126]) + length.to_bytes(2, "big")
    else:
        header = bytes([0x81, 127]) + length.to_bytes(8, "big")
    return header + payload


def generate_standby_frame() -> bytes:
    """Generate a clean 16:9 dark neutral standby frame with CV reticle for initial state or gaps."""
    img = np.zeros((720, 1280, 3), dtype=np.uint8)
    img[:] = (15, 15, 18)  # dark zinc #121215
    # Technical coordinate grid
    for x in range(0, 1280, 80):
        cv2.line(img, (x, 0), (x, 720), (28, 28, 34), 1)
    for y in range(0, 720, 80):
        cv2.line(img, (0, y), (1280, y), (28, 28, 34), 1)
    # Technical center reticle
    cv2.drawMarker(img, (640, 360), (70, 70, 80), cv2.MARKER_CROSS, 36, 1)
    cv2.circle(img, (640, 360), 48, (45, 45, 55), 1)
    cv2.putText(img, "GARAGE VISION // STANDBY - AWAITING CAMERA STREAM", (330, 365), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (150, 150, 160), 1, cv2.LINE_AA)
    cv2.putText(img, "RESOLUTION: 2304x1296 (CORRIDOR ROI)", (455, 395), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (95, 95, 105), 1, cv2.LINE_AA)
    ret, jpeg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return jpeg.tobytes() if ret else b""


class DashboardState:
    """Thread-safe state container for real-time telemetry and camera frames."""

    def __init__(self):
        self.lock = threading.Lock()
        self.status = "CLOSED"
        self.open_percent = 0
        self.is_closed = True
        self.is_open = False
        self.confidence = 94.0
        self.inference_ms = 22.0
        self.tag_detected = True
        self.y_pos = 1020
        self.motion = "stationary"
        self.last_updated = datetime.now().isoformat()
        self.latest_frame_jpeg: Optional[bytes] = None
        self.frame_id = 0
        self.lowlight = False
        self.events: List[Dict[str, Any]] = [
            {
                "time": datetime.now().strftime("%H:%M:%S"),
                "type": "system",
                "message": "Vision tracker dashboard initialized",
                "status": "CLOSED",
            }
        ]
        self.ha_configured = False
        self.fast_polling_until = 0.0
        self.wake_event = threading.Event()
        self.on_trigger_callbacks: List[Any] = []
        self.ws_clients: List[Any] = []
        self.ws_lock = threading.Lock()

    def register_trigger_callback(self, cb):
        self.on_trigger_callbacks.append(cb)

    def add_ws_client(self, sock):
        with self.ws_lock:
            if sock not in self.ws_clients:
                self.ws_clients.append(sock)

    def remove_ws_client(self, sock):
        with self.ws_lock:
            if sock in self.ws_clients:
                self.ws_clients.remove(sock)

    def broadcast_ws(self, data: Optional[Dict[str, Any]] = None):
        if data is None:
            data = self.get_status_dict()
        try:
            frame = make_ws_frame(json.dumps(data))
        except Exception:
            return
        with self.ws_lock:
            dead = []
            for sock in self.ws_clients:
                try:
                    sock.sendall(frame)
                except Exception:
                    dead.append(sock)
            for s in dead:
                if s in self.ws_clients:
                    self.ws_clients.remove(s)

    def trigger_fast_polling(self, duration: float = 30.0):
        with self.lock:
            self.fast_polling_until = max(self.fast_polling_until, time.time() + duration)
            self.events.insert(0, {
                "time": datetime.now().strftime("%H:%M:%S"),
                "type": "trigger",
                "message": f"Door button triggered - Switched to FAST polling ({duration:.0f}s)",
                "status": self.status,
            })
            self.events = self.events[:50]
        self.wake_event.set()
        for cb in self.on_trigger_callbacks:
            try:
                cb(duration)
            except TypeError:
                try:
                    cb()
                except Exception:
                    pass
            except Exception:
                pass
        self.broadcast_ws()

    def update(self, detection: Dict[str, Any], motion: str = "stationary", jpeg_bytes: Optional[bytes] = None):
        with self.lock:
            prev_status = self.status
            prev_pct = self.open_percent

            self.status = detection.get("status", self.status)
            self.open_percent = int(detection.get("open_percent", self.open_percent))
            self.is_closed = bool(detection.get("is_closed", self.open_percent <= 3))
            self.is_open = bool(detection.get("is_open", self.open_percent >= 95))
            self.confidence = float(detection.get("confidence", 0.0)) * 100.0 if detection.get("confidence", 0.0) <= 1.0 else float(detection.get("confidence", 0.0))
            self.inference_ms = float(detection.get("inference_ms", 0.0))
            self.tag_detected = bool(detection.get("tag_detected", False))
            self.y_pos = detection.get("y_pos")
            self.motion = motion
            self.last_updated = datetime.now().isoformat()
            self.frame_id += 1
            self.lowlight = bool(detection.get("lowlight", False))

            if jpeg_bytes:
                self.latest_frame_jpeg = jpeg_bytes

            # Log significant events
            if prev_status != self.status or abs(prev_pct - self.open_percent) >= 15:
                event_type = "status_change" if prev_status != self.status else "motion"
                msg = f"Door status changed to {self.status} ({self.open_percent}%)" if prev_status != self.status else f"Door moved to {self.open_percent}%"
                self.events.insert(0, {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "type": event_type,
                    "message": msg,
                    "status": self.status,
                })
                # Keep last 50 events
                self.events = self.events[:50]

        self.broadcast_ws()

    def get_status_dict(self) -> Dict[str, Any]:
        with self.lock:
            now_ts = time.time()
            is_fast = (now_ts < self.fast_polling_until) or (self.motion != "stationary")
            rem = max(0, int(self.fast_polling_until - now_ts))
            return {
                "status": self.status,
                "open_percent": self.open_percent,
                "is_closed": self.is_closed,
                "is_open": self.is_open,
                "confidence": round(self.confidence, 1),
                "inference_ms": round(self.inference_ms, 1),
                "tag_detected": self.tag_detected,
                "y_pos": self.y_pos,
                "motion": self.motion,
                "is_fast_mode": is_fast,
                "fast_remaining_sec": rem,
                "last_updated": self.last_updated,
                "frame_id": self.frame_id,
                "events": self.events[:15],
                "ha_configured": self.ha_configured,
                "lowlight": self.lowlight,
            }

    def get_latest_jpeg(self) -> Optional[bytes]:
        with self.lock:
            return self.latest_frame_jpeg


GLOBAL_STATE = DashboardState()
# Shared temporal smoother — prevents single-frame flicker to OPEN=100%
_SMOOTHER = DetectionSmoother(miss_threshold=4)


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Garage Vision HUD // System Node 01</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Geist+Mono:wght@300;400;500;600;700&family=Geist:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      /* Foundation Palette: Zinc / Slate Dark Mode */
      --bg-canvas: #09090b;       /* bg-zinc-950 */
      --bg-panel: #111114;        /* Deep structural panel */
      --bg-surface: #18181b;      /* bg-zinc-900 surface */
      --bg-surface-hover: #222226;
      --bg-subtle: #141417;

      /* Sharp 1px Structural Borders (No diffuse glows) */
      --border-primary: #27272a;   /* border-zinc-800 */
      --border-secondary: #1f1f23;
      --border-active: #3f3f46;    /* border-zinc-700 */

      /* High-contrast Typographic Hierarchy */
      --text-main: #f4f4f5;        /* text-zinc-100 */
      --text-muted: #a1a1aa;       /* text-zinc-400 */
      --text-dim: #71717a;         /* text-zinc-500 */
      --text-dark: #52525b;        /* text-zinc-600 */

      /* Technical Status Colors (Flat, sharp borders) */
      --state-closed: #34d399;     /* Emerald */
      --state-closed-bg: rgba(16, 185, 129, 0.08);
      --state-closed-border: rgba(16, 185, 129, 0.35);

      --state-open: #f87171;       /* Crimson */
      --state-open-bg: rgba(239, 68, 68, 0.08);
      --state-open-border: rgba(239, 68, 68, 0.35);

      --state-moving: #fbbf24;     /* Amber */
      --state-moving-bg: rgba(245, 158, 11, 0.08);
      --state-moving-border: rgba(245, 158, 11, 0.35);

      --state-sky: #38bdf8;        /* Sky Blue */
      --state-sky-bg: rgba(56, 189, 248, 0.08);
      --state-sky-border: rgba(56, 189, 248, 0.35);

      --state-purple: #c084fc;     /* Violet IR */
      --state-purple-bg: rgba(192, 132, 252, 0.08);
      --state-purple-border: rgba(192, 132, 252, 0.35);

      --theme-current: var(--state-closed);
      --theme-bg: var(--state-closed-bg);
      --theme-border: var(--state-closed-border);

      --font-sans: 'Geist', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      --font-mono: 'Geist Mono', 'JetBrains Mono', 'SF Mono', Consolas, monospace;
    }

    * {
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }

    body {
      background-color: var(--bg-canvas);
      color: var(--text-main);
      font-family: var(--font-sans);
      -webkit-font-smoothing: antialiased;
      -moz-osx-font-smoothing: grayscale;
      padding: 14px;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    /* Monospace Utility Class */
    .mono {
      font-family: var(--font-mono);
      font-feature-settings: 'tnum' 1;
      font-variant-numeric: tabular-nums;
    }

    /* Compact Hard-Edged Technical Status Tag (Zero Rounded Pills) */
    .status-tag {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 2px 7px;
      font-family: var(--font-mono);
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      border-radius: 2px;
      border: 1px solid var(--border-primary);
      background: var(--bg-surface);
      color: var(--text-muted);
      line-height: 1.25;
      white-space: nowrap;
      user-select: none;
    }
    .status-tag.tag-emerald {
      color: var(--state-closed);
      background: var(--state-closed-bg);
      border-color: var(--state-closed-border);
    }
    .status-tag.tag-rose {
      color: var(--state-open);
      background: var(--state-open-bg);
      border-color: var(--state-open-border);
    }
    .status-tag.tag-amber {
      color: var(--state-moving);
      background: var(--state-moving-bg);
      border-color: var(--state-moving-border);
    }
    .status-tag.tag-cyan {
      color: var(--state-sky);
      background: var(--state-sky-bg);
      border-color: var(--state-sky-border);
    }
    .status-tag.tag-purple {
      color: var(--state-purple);
      background: var(--state-purple-bg);
      border-color: var(--state-purple-border);
    }
    .status-tag.tag-zinc {
      color: var(--text-muted);
      background: var(--bg-surface);
      border-color: var(--border-primary);
    }

    .glyph-square {
      display: inline-block;
      width: 5px;
      height: 5px;
      background: currentColor;
      border-radius: 1px;
      flex-shrink: 0;
    }

    /* Top Developer Bar / Header */
    header.dev-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: var(--bg-panel);
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      padding: 8px 14px;
      gap: 12px;
    }

    .dev-brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .monogram-box {
      font-family: var(--font-mono);
      font-size: 11px;
      font-weight: 700;
      padding: 3px 6px;
      background: var(--bg-surface);
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      color: var(--text-main);
      letter-spacing: 0.05em;
    }

    .brand-meta {
      display: flex;
      flex-direction: column;
      gap: 1px;
    }

    .brand-path {
      font-family: var(--font-mono);
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.02em;
      color: var(--text-main);
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .brand-path .sep {
      color: var(--text-dark);
    }

    .brand-subline {
      font-family: var(--font-mono);
      font-size: 10px;
      color: var(--text-dim);
      letter-spacing: 0.04em;
    }

    .dev-controls {
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      font-family: var(--font-mono);
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      border-radius: 2px;
      cursor: pointer;
      border: 1px solid var(--border-primary);
      background: var(--bg-surface);
      color: var(--text-main);
      transition: background 0.15s ease, border-color 0.15s ease, transform 0.05s ease;
      line-height: 1.4;
      outline: none;
      white-space: nowrap;
    }
    .btn:hover:not(:disabled) {
      border-color: var(--border-active);
      background: var(--bg-surface-hover);
    }
    .btn:active:not(:disabled) {
      transform: translateY(1px);
    }
    .btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }

    .btn-action-primary {
      background: #f4f4f5;
      color: #09090b;
      border-color: #f4f4f5;
    }
    .btn-action-primary:hover:not(:disabled) {
      background: #e4e4e7;
      border-color: #e4e4e7;
    }

    /* Metrics Grid: Visible 1px Structural Borders (Linear / Vercel pattern) */
    .metrics-strip {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 1px;
      background: var(--border-primary);
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      overflow: hidden;
    }
    @media (max-width: 900px) {
      .metrics-strip {
        grid-template-columns: repeat(2, 1fr);
      }
    }
    @media (max-width: 520px) {
      .metrics-strip {
        grid-template-columns: 1fr;
      }
    }

    .metric-cell {
      background: var(--bg-panel);
      padding: 10px 14px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .metric-cell-top {
      font-family: var(--font-mono);
      font-size: 10px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-dim);
      display: flex;
      justify-content: space-between;
      align-items: center;
    }

    .metric-cell-val {
      font-family: var(--font-mono);
      font-size: 20px;
      font-weight: 600;
      letter-spacing: -0.02em;
      color: var(--text-main);
      line-height: 1.15;
    }

    .metric-cell-meta {
      font-family: var(--font-mono);
      font-size: 10px;
      color: var(--text-muted);
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-top: 2px;
    }

    .metric-line-meter {
      height: 2px;
      background: var(--border-secondary);
      width: 100%;
      margin-top: 4px;
      border-radius: 1px;
      overflow: hidden;
    }
    .metric-line-fill {
      height: 100%;
      background: var(--theme-current);
      width: 0%;
      transition: width 0.3s cubic-bezier(0.16, 1, 0.3, 1), background-color 0.3s ease;
    }

    /* Main Split Grid */
    .main-workspace {
      display: grid;
      grid-template-columns: 1fr 1.35fr;
      gap: 10px;
      flex: 1;
    }
    @media (max-width: 1024px) {
      .main-workspace {
        grid-template-columns: 1fr;
      }
    }

    /* Structural Panel */
    .dev-panel {
      background: var(--bg-panel);
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }

    .dev-panel-header {
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border-primary);
      padding: 6px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      min-height: 34px;
    }

    .dev-panel-title {
      font-family: var(--font-mono);
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--text-muted);
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .dev-panel-body {
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      flex: 1;
    }

    /* Architectural Elevation Schematic View */
    .schematic-viewport {
      width: 100%;
      height: 220px;
      background: #050507;
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      position: relative;
      overflow: hidden;
      display: flex;
    }

    .schematic-ruler {
      width: 76px;
      height: 100%;
      border-right: 1px solid var(--border-primary);
      background: #0d0d10;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      padding: 6px 8px;
      font-family: var(--font-mono);
      font-size: 9px;
      color: var(--text-dim);
      user-select: none;
      flex-shrink: 0;
    }

    .ruler-tick-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .ruler-tick-line {
      width: 6px;
      height: 1px;
      background: var(--border-active);
    }

    .schematic-canvas {
      flex: 1;
      height: 100%;
      position: relative;
      background-image: 
        linear-gradient(to right, rgba(255, 255, 255, 0.02) 1px, transparent 1px),
        linear-gradient(to bottom, rgba(255, 255, 255, 0.02) 1px, transparent 1px);
      background-size: 20px 20px;
      overflow: hidden;
    }

    .schematic-ceiling-bar {
      position: absolute;
      top: 0;
      left: 0;
      right: 0;
      height: 6px;
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border-primary);
    }

    .schematic-floor-bar {
      position: absolute;
      bottom: 0;
      left: 0;
      right: 0;
      height: 8px;
      background: var(--bg-surface);
      border-top: 1px solid var(--border-active);
    }

    .bay-vehicle-silhouette {
      position: absolute;
      bottom: 8px;
      left: 50%;
      transform: translateX(-50%);
      width: 130px;
      height: 42px;
      opacity: 0.12;
      fill: var(--text-muted);
      pointer-events: none;
    }

    .garage-door-assembly {
      position: absolute;
      top: 6px;
      left: 14px;
      right: 14px;
      height: 196px;
      display: flex;
      flex-direction: column;
      gap: 2px;
      transform: translateY(0%);
      transition: transform 0.4s cubic-bezier(0.16, 1, 0.3, 1);
      will-change: transform;
    }

    .door-slat {
      flex: 1;
      background: #19191d;
      border: 1px solid #2e2e34;
      border-radius: 1px;
      position: relative;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .door-slat::after {
      content: '';
      position: absolute;
      width: 24px;
      height: 1px;
      background: #3f3f46;
    }

    .tag-marker-sim {
      position: absolute;
      right: 14px;
      background: #ffffff;
      color: #000000;
      border: 1px solid #000000;
      font-family: var(--font-mono);
      font-size: 8px;
      font-weight: 700;
      padding: 1px 4px;
      border-radius: 1px;
      line-height: 1;
      letter-spacing: 0.05em;
    }

    /* Spatial Telemetry Readout Strip */
    .telemetry-summary-row {
      display: grid;
      grid-template-columns: auto 1fr;
      gap: 14px;
      align-items: center;
      padding: 8px 12px;
      background: var(--bg-surface);
      border: 1px solid var(--border-primary);
      border-radius: 2px;
    }

    .circle-meter {
      width: 68px;
      height: 68px;
      border-radius: 50%;
      background: conic-gradient(var(--theme-current) calc(var(--pct, 0) * 1%), #27272a 0);
      display: flex;
      align-items: center;
      justify-content: center;
      position: relative;
      border: 1px solid var(--border-active);
      flex-shrink: 0;
    }
    .circle-meter-inner {
      width: 54px;
      height: 54px;
      border-radius: 50%;
      background: var(--bg-panel);
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
    }
    .circle-value {
      font-family: var(--font-mono);
      font-size: 17px;
      font-weight: 700;
      color: var(--text-main);
      line-height: 1;
    }
    .circle-unit {
      font-family: var(--font-mono);
      font-size: 8px;
      font-weight: 600;
      text-transform: uppercase;
      color: var(--text-dim);
      margin-top: 1px;
    }

    .state-details {
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .state-big-label {
      font-family: var(--font-mono);
      font-size: 13px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--text-main);
    }
    .state-subtext {
      font-family: var(--font-mono);
      font-size: 11px;
      color: var(--text-muted);
      display: flex;
      align-items: center;
      gap: 6px;
    }

    /* High-Density CV Audit Log Terminal */
    .timeline-container {
      display: flex;
      flex-direction: column;
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      background: #050507;
      overflow: hidden;
    }

    .timeline-table-header {
      display: grid;
      grid-template-columns: 74px 90px 1fr 64px;
      gap: 8px;
      padding: 5px 10px;
      background: var(--bg-surface);
      border-bottom: 1px solid var(--border-primary);
      font-family: var(--font-mono);
      font-size: 9px;
      font-weight: 600;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--text-dim);
      user-select: none;
    }

    .timeline-list {
      display: flex;
      flex-direction: column;
      max-height: 170px;
      min-height: 170px;
      overflow-y: auto;
      font-family: var(--font-mono);
    }
    .timeline-list::-webkit-scrollbar {
      width: 4px;
    }
    .timeline-list::-webkit-scrollbar-thumb {
      background: var(--border-primary);
    }

    .timeline-item {
      display: grid;
      grid-template-columns: 74px 90px 1fr 64px;
      gap: 8px;
      align-items: center;
      padding: 5px 10px;
      font-size: 11px;
      border-bottom: 1px solid var(--border-secondary);
      line-height: 1.3;
    }
    .timeline-item:last-child {
      border-bottom: none;
    }
    .timeline-time {
      color: var(--text-dim);
    }
    .timeline-type {
      color: var(--text-muted);
      font-size: 10px;
      text-transform: uppercase;
    }
    .timeline-msg {
      color: var(--text-main);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .timeline-badge {
      font-size: 9px;
      font-weight: 600;
      padding: 1px 5px;
      border: 1px solid var(--border-primary);
      background: var(--bg-surface);
      color: var(--text-muted);
      border-radius: 2px;
      text-align: center;
      text-transform: uppercase;
    }

    /* Live Video Feed (Zero Layout Shifts) */
    .feed-container {
      width: 100%;
      aspect-ratio: 16 / 9;
      background: #000000;
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      position: relative;
      overflow: hidden;
      contain: layout size;
    }

    .feed-img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }

    .feed-overlay-tag {
      position: absolute;
      top: 8px;
      left: 8px;
      z-index: 10;
    }

    .feed-overlay-ir {
      position: absolute;
      top: 8px;
      right: 8px;
      z-index: 10;
    }

    .feed-meta-strip {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 6px 10px;
      background: var(--bg-surface);
      border: 1px solid var(--border-primary);
      border-radius: 2px;
      font-family: var(--font-mono);
      font-size: 10px;
      color: var(--text-dim);
      gap: 8px;
    }

    .tech-select {
      background: var(--bg-surface);
      border: 1px solid var(--border-primary);
      color: var(--text-main);
      font-family: var(--font-mono);
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 2px;
      outline: none;
      cursor: pointer;
    }
    .tech-select:focus {
      border-color: var(--border-active);
    }
  </style>
</head>
<body>
  <!-- Invisible compatibility hooks -->
  <div id="glowBar" style="display:none;"></div>

  <!-- Developer Toolbar / Header -->
  <header class="dev-header">
    <div class="dev-brand">
      <div class="monogram-box">GV</div>
      <div class="brand-meta">
        <div class="brand-path">
          <span>GARAGE-VISION</span>
          <span class="sep">/</span>
          <span>CAM-01</span>
          <span class="status-tag tag-cyan">LIVE HUD</span>
        </div>
        <div class="brand-subline">REAL-TIME EDGE COMPUTER VISION INFERENCE</div>
      </div>
    </div>

    <div class="dev-controls">
      <div class="status-tag tag-emerald" id="headerTag">
        <span class="glyph-square" id="headerDot">■</span>
        <span id="headerStatusText">CONNECTED</span>
      </div>

      <button class="btn" id="btnScan" onclick="forceScan()">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
          <path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/>
        </svg>
        SCAN NOW
      </button>

      <button class="btn btn-action-primary" id="btnTrigger" onclick="triggerDoor()">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
          <rect x="3" y="3" width="18" height="18" rx="2"/>
          <circle cx="12" cy="12" r="3"/>
        </svg>
        OPERATE DOOR
      </button>
    </div>
  </header>

  <!-- Visible 1px Structural Borders Metrics Strip -->
  <div class="metrics-strip">
    <div class="metric-cell">
      <div class="metric-cell-top">
        <span>01 // DOOR ELEVATION</span>
        <span class="mono">PERCENT</span>
      </div>
      <div class="metric-cell-val mono" id="valPercent">0%</div>
      <div class="metric-line-meter">
        <div class="metric-line-fill" id="valPercentBar"></div>
      </div>
      <div class="metric-cell-meta">
        <span id="valMotion">MOTION: STATIONARY</span>
        <span id="elevationMeta">0.0 mm</span>
      </div>
    </div>

    <div class="metric-cell">
      <div class="metric-cell-top">
        <span>02 // CV CONFIDENCE</span>
        <span class="mono">ACCURACY</span>
      </div>
      <div class="metric-cell-val mono" id="valConfidence">94.1%</div>
      <div class="metric-line-meter">
        <div class="metric-line-fill" id="confidenceBar" style="width: 94%;"></div>
      </div>
      <div class="metric-cell-meta">
        <span id="valTagStatus">TAG: LOCKED</span>
        <span>DICT_4X4_50</span>
      </div>
    </div>

    <div class="metric-cell">
      <div class="metric-cell-top">
        <span>03 // INFERENCE LATENCY</span>
        <span class="mono">EXECUTION</span>
      </div>
      <div class="metric-cell-val mono" id="valInference">22.4 ms</div>
      <div class="metric-line-meter">
        <div class="metric-line-fill" id="latencyBar" style="width: 22%; background:#38bdf8;"></div>
      </div>
      <div class="metric-cell-meta">
        <span>HARDWARE: CPU MULTI-SCALE</span>
        <span class="status-tag tag-cyan" style="font-size:9px; padding:1px 4px;">PASS</span>
      </div>
    </div>

    <div class="metric-cell">
      <div class="metric-cell-top">
        <span>04 // CORRIDOR Y-POS</span>
        <span class="mono">PIXELS</span>
      </div>
      <div class="metric-cell-val mono" id="valYPos">1020 px</div>
      <div class="metric-line-meter">
        <div class="metric-line-fill" id="yPosBar" style="width: 100%; background:#a1a1aa;"></div>
      </div>
      <div class="metric-cell-meta">
        <span>TRAVEL: 420 - 1020 px</span>
        <span id="yPosStatus">FLOOR (0%)</span>
      </div>
    </div>
  </div>

  <!-- Main Workspace Grid -->
  <main class="main-workspace">
    <!-- Left Column: Spatial Geometry & Telemetry Logs -->
    <div style="display:flex; flex-direction:column; gap:10px;">
      <!-- Door Spatial Geometry Panel -->
      <section class="dev-panel">
        <div class="dev-panel-header">
          <div class="dev-panel-title">
            <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
              <rect x="3" y="3" width="18" height="18" rx="2"/>
            </svg>
            01 // DOOR STATE & SPATIAL GEOMETRY
          </div>
          <div class="status-tag tag-emerald" id="badgeStatus">CLOSED</div>
        </div>

        <div class="dev-panel-body">
          <!-- Architectural Elevation Schematic -->
          <div class="schematic-viewport">
            <!-- Left Precision Ruler -->
            <div class="schematic-ruler">
              <div class="ruler-tick-row">
                <span>100% (420p)</span>
                <div class="ruler-tick-line"></div>
              </div>
              <div class="ruler-tick-row">
                <span>75% (570p)</span>
                <div class="ruler-tick-line"></div>
              </div>
              <div class="ruler-tick-row">
                <span>50% (720p)</span>
                <div class="ruler-tick-line"></div>
              </div>
              <div class="ruler-tick-row">
                <span>25% (870p)</span>
                <div class="ruler-tick-line"></div>
              </div>
              <div class="ruler-tick-row">
                <span>0% (1020p)</span>
                <div class="ruler-tick-line"></div>
              </div>
            </div>

            <!-- Elevation Stage -->
            <div class="schematic-canvas">
              <div class="schematic-ceiling-bar"></div>
              
              <!-- Subtle Vehicle Bay Outline -->
              <svg class="bay-vehicle-silhouette" viewBox="0 0 240 80">
                <path d="M15 55 L35 25 L85 15 L160 15 L195 28 L230 45 L235 60 L220 60 C215 50 195 50 190 60 L60 60 C55 50 35 50 30 60 Z"/>
              </svg>

              <!-- Mechanical Slat Assembly -->
              <div class="garage-door-assembly" id="doorAssembly">
                <div class="door-slat"></div>
                <div class="door-slat"></div>
                <div class="door-slat"></div>
                <div class="door-slat">
                  <div class="tag-marker-sim" id="tagSim">TAG:0</div>
                </div>
              </div>

              <div class="schematic-floor-bar"></div>
            </div>
          </div>

          <!-- Digital Telemetry Gauge & State Description -->
          <div class="telemetry-summary-row">
            <div class="circle-meter" id="circleMeter" style="--pct: 0;">
              <div class="circle-meter-inner">
                <span class="circle-value mono" id="circleValue">0</span>
                <span class="circle-unit">PCT</span>
              </div>
            </div>

            <div class="state-details">
              <div class="state-big-label mono" id="stateBigLabel">SECURED & CLOSED</div>
              <div class="state-subtext mono">
                <span id="motionIcon">■</span>
                <span id="stateSubtext">Stationary at baseline floor</span>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- Real-Time CV Event Stream / Audit Log -->
      <section class="dev-panel" style="flex:1;">
        <div class="dev-panel-header">
          <div class="dev-panel-title">
            <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
              <polyline points="4 17 10 11 4 5"/>
              <line x1="12" y1="19" x2="20" y2="19"/>
            </svg>
            02 // EVENT STREAM & AUDIT LOG
          </div>
          <div class="status-tag tag-zinc">LIVE TAIL</div>
        </div>

        <div class="dev-panel-body" style="padding: 10px;">
          <div class="timeline-container">
            <div class="timeline-table-header">
              <span>TIME</span>
              <span>SOURCE</span>
              <span>AUDIT MESSAGE</span>
              <span style="text-align:right;">STATUS</span>
            </div>
            <div class="timeline-list" id="timelineList">
              <div class="timeline-item">
                <span class="timeline-time">--:--:--</span>
                <span class="timeline-type">SYSTEM</span>
                <span class="timeline-msg">Initializing real-time telemetry stream...</span>
                <span class="timeline-badge">INIT</span>
              </div>
            </div>
          </div>
        </div>
      </section>
    </div>

    <!-- Right Column: Annotated Vision Stream & Telemetry HUD -->
    <section class="dev-panel">
      <div class="dev-panel-header">
        <div class="dev-panel-title">
          <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
            <polygon points="23 7 16 12 23 17 23 7"/>
            <rect x="1" y="5" width="15" height="14" rx="2"/>
          </svg>
          03 // ANNOTATED VISION STREAM
        </div>

        <div style="display:flex; align-items:center; gap:6px;">
          <span class="mono" style="font-size:10px; color:var(--text-dim);">STREAM RATE:</span>
          <select class="tech-select" id="streamRate" onchange="changePollRate(this.value)">
            <option value="500">500 ms (Fast)</option>
            <option value="1000" selected>1000 ms (Standard)</option>
            <option value="2500">2500 ms (Eco)</option>
            <option value="0">Paused</option>
          </select>
        </div>
      </div>

      <div class="dev-panel-body">
        <!-- Viewport Container with Zero Layout Shifts -->
        <div class="feed-container">
          <img class="feed-img" id="liveFeedImg" src="/api/snapshot" alt="" onerror="handleImageError(this)">

          <div class="feed-overlay-tag">
            <div class="status-tag tag-emerald">
              <span class="glyph-square">■</span>
              <span>VISION HUD ACTIVE</span>
            </div>
          </div>

          <div class="feed-overlay-ir" id="irBadge" style="display:none;">
            <div class="status-tag tag-purple">
              <span class="glyph-square">■</span>
              <span>🌙 IR ENHANCED</span>
            </div>
          </div>
        </div>

        <!-- Telemetry Diagnostic Sub-Strip -->
        <div class="feed-meta-strip">
          <span id="lastUpdatedTime">SYNC: --</span>
          <span id="feedModeLabel">RES: 2304x1296 (CORRIDOR ROI)</span>
          <span id="feedTransport">TRANSPORT: WEBSOCKET</span>
          <span id="feedFrameCounter">FRAME: #0</span>
        </div>
      </div>
    </section>
  </main>

  <script>
    let pollInterval = 1000;
    let pollTimer = null;
    let isFetching = false;
    let isBufferingImage = false;
    let ws = null;
    let wsReconnectTimeout = null;

    // Theme state updates (Flat, sharp technical palette)
    function updateTheme(status, percent) {
      const root = document.documentElement;
      let color = 'var(--state-closed)';
      let bg = 'var(--state-closed-bg)';
      let border = 'var(--state-closed-border)';

      if (status === 'CLOSED' || percent <= 3) {
        color = 'var(--state-closed)';
        bg = 'var(--state-closed-bg)';
        border = 'var(--state-closed-border)';
      } else if (status === 'OPEN' || percent >= 95) {
        color = 'var(--state-open)';
        bg = 'var(--state-open-bg)';
        border = 'var(--state-open-border)';
      } else {
        color = 'var(--state-moving)';
        bg = 'var(--state-moving-bg)';
        border = 'var(--state-moving-border)';
      }

      root.style.setProperty('--theme-current', color);
      root.style.setProperty('--theme-bg', bg);
      root.style.setProperty('--theme-border', border);
    }

    // Double-buffered frame loader: Swaps image only after new frame finishes decoding to prevent blanking & shifts
    function refreshCameraImage() {
      if (isBufferingImage) return;
      isBufferingImage = true;

      const img = document.getElementById('liveFeedImg');
      const buffer = new Image();
      const targetSrc = '/api/snapshot?t=' + Date.now();

      buffer.onload = () => {
        img.src = targetSrc;
        isBufferingImage = false;
      };
      buffer.onerror = () => {
        isBufferingImage = false;
      };
      buffer.src = targetSrc;
    }

    function handleImageError(img) {
      img.style.opacity = '0.5';
    }

    // Render incoming state onto high-density dashboard
    function renderDashboard(data) {
      const status = data.status || 'CLOSED';
      const pct = data.open_percent || 0;
      const conf = data.confidence || 0;
      const inf = data.inference_ms || 0;
      const y = data.y_pos !== null ? data.y_pos + ' px' : 'Ceiling (Lifted)';
      const motion = data.motion || 'stationary';

      updateTheme(status, pct);

      // Top metrics
      document.getElementById('valPercent').innerText = pct + '%';
      const pctBar = document.getElementById('valPercentBar');
      if (pctBar) pctBar.style.width = pct + '%';

      document.getElementById('valConfidence').innerText = conf.toFixed(1) + '%';
      const confBar = document.getElementById('confidenceBar');
      if (confBar) confBar.style.width = Math.min(100, Math.max(0, conf)) + '%';

      document.getElementById('valInference').innerText = inf.toFixed(1) + ' ms';
      document.getElementById('valYPos').innerText = y;
      document.getElementById('valMotion').innerText = 'MOTION: ' + motion.toUpperCase();
      document.getElementById('valTagStatus').innerText = data.tag_detected ? 'TAG: LOCKED' : 'TAG: UNLOCKED';

      const elevationMeta = document.getElementById('elevationMeta');
      if (elevationMeta) {
        elevationMeta.innerText = ((pct / 100.0) * 2100).toFixed(0) + ' mm';
      }

      const yPosStatus = document.getElementById('yPosStatus');
      if (yPosStatus) {
        yPosStatus.innerText = data.tag_detected ? `CORRIDOR (${pct}%)` : 'LIFTED PAST ROI';
      }

      // Status Badge (Hard-edged technical tag)
      const badge = document.getElementById('badgeStatus');
      badge.innerText = status;
      if (status === 'CLOSED') {
        badge.className = 'status-tag tag-emerald';
      } else if (status === 'OPEN') {
        badge.className = 'status-tag tag-rose';
      } else {
        badge.className = 'status-tag tag-amber';
      }

      // Circular Dial & Telemetry
      const meter = document.getElementById('circleMeter');
      if (meter) meter.style.setProperty('--pct', pct);
      document.getElementById('circleValue').innerText = pct;

      const bigLabel = document.getElementById('stateBigLabel');
      const subtext = document.getElementById('stateSubtext');
      const motionIcon = document.getElementById('motionIcon');

      if (status === 'CLOSED') {
        bigLabel.innerText = 'SECURED & CLOSED';
        subtext.innerText = 'Stationary at baseline floor';
        motionIcon.innerText = '■';
      } else if (status === 'OPEN') {
        bigLabel.innerText = 'FULLY OPEN (100%)';
        subtext.innerText = 'Door resting at ceiling boundary';
        motionIcon.innerText = '▲';
      } else {
        bigLabel.innerText = `PARTIALLY OPEN (${pct}%)`;
        subtext.innerText = motion === 'opening' ? 'Door rising upwards' : (motion === 'closing' ? 'Door descending' : 'Door stopped mid-travel');
        motionIcon.innerText = motion === 'opening' ? '▲' : (motion === 'closing' ? '▼' : '■');
      }

      // Door schematic translateY (0% closed -> 78% lifted)
      const simAssembly = document.getElementById('doorAssembly');
      if (simAssembly) {
        const liftAmount = (pct / 100.0) * 78;
        simAssembly.style.transform = `translateY(-${liftAmount}%)`;
      }

      // Sync & Frame Metadata
      if (data.last_updated) {
        const dt = new Date(data.last_updated);
        document.getElementById('lastUpdatedTime').innerText = 'SYNC: ' + dt.toLocaleTimeString();
      }
      const frameEl = document.getElementById('feedFrameCounter');
      if (frameEl) {
        frameEl.innerText = 'FRAME: #' + (data.frame_id || 0);
      }

      // Activity Timeline (Table/Terminal format)
      if (data.events && data.events.length > 0) {
        const list = document.getElementById('timelineList');
        list.innerHTML = data.events.map(ev => `
          <div class="timeline-item">
            <span class="timeline-time">${ev.time}</span>
            <span class="timeline-type">${(ev.type || 'EVENT').toUpperCase()}</span>
            <span class="timeline-msg">${ev.message}</span>
            <span class="timeline-badge">${ev.status || 'LOG'}</span>
          </div>
        `).join('');
      }

      // IR badge + mode label
      const irBadge = document.getElementById('irBadge');
      const feedModeLabel = document.getElementById('feedModeLabel');
      if (data.lowlight) {
        irBadge.style.display = 'block';
        feedModeLabel.innerText = '🌙 IR ENHANCED · 2304x1296';
        feedModeLabel.style.color = 'var(--state-purple)';
      } else {
        irBadge.style.display = 'none';
        feedModeLabel.innerText = 'RES: 2304x1296 (CORRIDOR ROI)';
        feedModeLabel.style.color = '';
      }

      // Frame refresh
      refreshCameraImage();
    }

    // Polling fallback
    async function fetchStatus() {
      if (isFetching) return;
      isFetching = true;
      try {
        const res = await fetch('/api/status?t=' + Date.now());
        if (!res.ok) throw new Error('Network error: ' + res.status);
        const data = await res.json();
        renderDashboard(data);
      } catch (err) {
        console.warn('Status fetch error:', err);
        const headerTag = document.getElementById('headerTag');
        const headerText = document.getElementById('headerStatusText');
        if (headerTag && headerText) {
          headerTag.className = 'status-tag tag-rose';
          headerText.innerText = 'OFFLINE';
        }
      } finally {
        isFetching = false;
      }
    }

    // Native WebSocket connection with auto-reconnect
    function initWebSocket() {
      if (wsReconnectTimeout) {
        clearTimeout(wsReconnectTimeout);
        wsReconnectTimeout = null;
      }

      const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${protocol}//${location.host}/api/ws`;

      try {
        ws = new WebSocket(wsUrl);
      } catch (e) {
        console.warn('WebSocket init exception:', e);
        fallbackToPolling();
        return;
      }

      ws.onopen = () => {
        const headerTag = document.getElementById('headerTag');
        const headerText = document.getElementById('headerStatusText');
        const transportEl = document.getElementById('feedTransport');
        if (headerTag && headerText) {
          headerTag.className = 'status-tag tag-emerald';
          headerText.innerText = 'WS CONNECTED';
        }
        if (transportEl) {
          transportEl.innerText = 'TRANSPORT: WEBSOCKET';
        }
      };

      ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          renderDashboard(data);
        } catch (e) {
          console.error('WebSocket parse error:', e);
        }
      };

      ws.onerror = (err) => {
        // Handled in onclose
      };

      ws.onclose = () => {
        const headerTag = document.getElementById('headerTag');
        const headerText = document.getElementById('headerStatusText');
        const transportEl = document.getElementById('feedTransport');
        if (headerTag && headerText) {
          headerTag.className = 'status-tag tag-amber';
          headerText.innerText = 'POLLING ACTIVE';
        }
        if (transportEl) {
          transportEl.innerText = 'TRANSPORT: HTTP FALLBACK';
        }

        // Try reconnecting after 3 seconds
        wsReconnectTimeout = setTimeout(initWebSocket, 3000);
      };
    }

    function fallbackToPolling() {
      const headerTag = document.getElementById('headerTag');
      const headerText = document.getElementById('headerStatusText');
      if (headerTag && headerText) {
        headerTag.className = 'status-tag tag-amber';
        headerText.innerText = 'POLLING ACTIVE';
      }
    }

    function changePollRate(rateStr) {
      const rate = parseInt(rateStr, 10);
      clearInterval(pollTimer);
      pollInterval = rate;
      if (rate > 0) {
        pollTimer = setInterval(fetchStatus, pollInterval);
      }
    }

    async function forceScan() {
      const btn = document.getElementById('btnScan');
      const originalText = btn.innerHTML;
      btn.innerText = 'SCANNING...';
      btn.disabled = true;
      try {
        await fetch('/api/scan', { method: 'POST' });
        await fetchStatus();
      } catch (e) {
        console.error(e);
      } finally {
        btn.innerHTML = originalText;
        btn.disabled = false;
      }
    }

    async function triggerDoor() {
      if (!confirm('Operate the garage door actuator?')) return;
      const btn = document.getElementById('btnTrigger');
      const originalText = btn.innerHTML;
      btn.innerText = 'TRIGGERING...';
      btn.disabled = true;
      try {
        const res = await fetch('/api/trigger', { method: 'POST' });
        const resJson = await res.json();
        alert(resJson.message || 'Trigger command dispatched.');
        await fetchStatus();
      } catch (e) {
        alert('Trigger failed: ' + e);
      } finally {
        btn.innerHTML = originalText;
        btn.disabled = false;
      }
    }

    // Startup lifecycle
    fetchStatus();
    initWebSocket();
    pollTimer = setInterval(fetchStatus, pollInterval);
  </script>
</body>
</html>
"""


class DashboardHTTPHandler(BaseHTTPRequestHandler):
    """HTTP request handler for webview UI and REST API."""

    def log_message(self, format, *args):
        # Silence default HTTP access logs unless error
        if args and str(args[1]).startswith(("4", "5")):
            super().log_message(format, *args)

    def do_HEAD(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ["/", "/index.html"]:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
        elif path == "/api/status":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
        elif path in ["/api/snapshot", "/api/live.jpg"]:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.end_headers()
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ["/", "/index.html"]:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(HTML_PAGE.encode("utf-8"))

        elif path == "/api/ws":
            self.handle_websocket()

        elif path == "/api/status":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            status_data = GLOBAL_STATE.get_status_dict()
            self.wfile.write(json.dumps(status_data).encode("utf-8"))

        elif path in ["/api/snapshot", "/api/live.jpg"]:
            jpeg_bytes = GLOBAL_STATE.get_latest_jpeg()

            # If no cached frame in memory, try reading from snapshots/ directory
            if not jpeg_bytes:
                for candidate in [
                    Path("snapshots/ha_latest_annotated.jpg"),
                    Path("snapshots/ha_live.jpg"),
                    Path("snapshots/live_tracking_annotated.jpg"),
                    Path("snapshots/snapshot_20261004_141957.jpg"),
                ]:
                    if candidate.exists():
                        try:
                            jpeg_bytes = candidate.read_bytes()
                            break
                        except Exception:
                            pass

            if not jpeg_bytes:
                jpeg_bytes = generate_standby_frame()

            if jpeg_bytes:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Content-Length", str(len(jpeg_bytes)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(jpeg_bytes)
            else:
                self.send_error(HTTPStatus.NOT_FOUND, "No snapshot available yet")

        else:
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def handle_websocket(self):
        """RFC 6455 WebSocket handshake and real-time event pump."""
        ws_key = self.headers.get("Sec-WebSocket-Key")
        if not ws_key:
            self.send_error(HTTPStatus.BAD_REQUEST, "Missing Sec-WebSocket-Key")
            return

        guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1((ws_key + guid).encode("utf-8")).digest()).decode("utf-8")

        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()

        sock = self.request
        sock.setblocking(True)
        GLOBAL_STATE.add_ws_client(sock)

        # Immediately send current state snapshot over WebSocket
        try:
            initial_msg = json.dumps(GLOBAL_STATE.get_status_dict())
            sock.sendall(make_ws_frame(initial_msg))
        except Exception:
            GLOBAL_STATE.remove_ws_client(sock)
            return

        try:
            while True:
                header = sock.recv(2)
                if not header or len(header) < 2:
                    break
                b1, b2 = header[0], header[1]
                opcode = b1 & 0x0F
                if opcode == 0x8:  # Close frame
                    try:
                        sock.sendall(bytes([0x88, 0x00]))
                    except Exception:
                        pass
                    break
                masked = bool(b2 & 0x80)
                pay_len = b2 & 0x7F
                if pay_len == 126:
                    ext = sock.recv(2)
                    if len(ext) < 2:
                        break
                    pay_len = int.from_bytes(ext, "big")
                elif pay_len == 127:
                    ext = sock.recv(8)
                    if len(ext) < 8:
                        break
                    pay_len = int.from_bytes(ext, "big")

                mask_key = sock.recv(4) if masked else None
                payload = bytearray()
                while len(payload) < pay_len:
                    chunk = sock.recv(min(pay_len - len(payload), 4096))
                    if not chunk:
                        break
                    payload.extend(chunk)

                if masked and mask_key:
                    for i in range(len(payload)):
                        payload[i] ^= mask_key[i % 4]

                if opcode == 0x9:  # Ping -> reply Pong
                    pong = bytes([0x8A, len(payload)]) + payload
                    sock.sendall(pong)
        except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError):
            pass
        finally:
            GLOBAL_STATE.remove_ws_client(sock)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/scan":
            # Force immediate scan
            try:
                img_path = take_snapshot(output_dir="snapshots", custom_filename="ha_live.jpg", timeout=5)
                res = _SMOOTHER.run(
                    img_path,
                    annotate=True,
                    output_annotated_path="snapshots/ha_latest_annotated.jpg",
                )
                annotated_file = Path("snapshots/ha_latest_annotated.jpg")
                img_bytes = annotated_file.read_bytes() if annotated_file.exists() else None
                GLOBAL_STATE.update(res, motion="manual_scan", jpeg_bytes=img_bytes)

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "result": res}).encode("utf-8"))
            except Exception as e:
                self.send_response(HTTPStatus.INTERNAL_SERVER_ERROR)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": False, "error": str(e)}).encode("utf-8"))

        elif path == "/api/trigger":
            # Switch to fast polling mode immediately upon button trigger
            fast_duration = float(os.environ.get("TRIGGER_FAST_POLL_DURATION", "30.0"))
            GLOBAL_STATE.trigger_fast_polling(duration=fast_duration)

            # Optional HA trigger
            ha_url = os.environ.get("HA_URL", "")
            ha_token = os.environ.get("HA_TOKEN", "")
            ha_button = os.environ.get("HA_TRIGGER_BUTTON", "button.garage_smart_garage_garage_door_trigger")

            if ha_url and ha_token:
                try:
                    import requests
                    resp = requests.post(
                        f"{ha_url.rstrip('/')}/api/services/button/press",
                        headers={"Authorization": f"Bearer {ha_token}", "Content-Type": "application/json"},
                        json={"entity_id": ha_button},
                        timeout=5,
                    )
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "success": True,
                        "message": f"Button {ha_button} pressed via HA API. Fast tracking enabled for {fast_duration:.0f}s.",
                    }).encode("utf-8"))
                    return
                except Exception as e:
                    self.send_response(HTTPStatus.INTERNAL_SERVER_ERROR)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"success": False, "error": str(e)}).encode("utf-8"))
                    return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "success": True,
                "message": f"Trigger received! Fast vision tracking enabled for {fast_duration:.0f}s.",
            }).encode("utf-8"))


def run_standalone_updater(webhook_url: str = DEFAULT_WEBHOOK_URL, poll_interval: float = 2.0):
    """Background loop that captures frames and updates GLOBAL_STATE when running standalone."""
    print(f"[Dashboard Background Updater] Starting loop with camera {webhook_url}...", flush=True)
    temp_annotated = Path("snapshots/ha_latest_annotated.jpg")
    last_pct = None

    idle_interval = float(os.environ.get("POLL_INTERVAL_IDLE", str(poll_interval)))
    moving_interval = float(os.environ.get("POLL_INTERVAL_MOVING", "0.8"))

    while True:
        try:
            img_path = take_snapshot(
                base_url=webhook_url,
                output_dir="snapshots",
                custom_filename="ha_live.jpg",
                timeout=5,
            )
            res = _SMOOTHER.run(
                img_path,
                annotate=True,
                output_annotated_path=temp_annotated,
            )
            pct = res["open_percent"]
            motion = "stationary"
            if last_pct is not None:
                if pct > last_pct + 1:
                    motion = "opening"
                elif pct < last_pct - 1:
                    motion = "closing"
            last_pct = pct

            img_bytes = temp_annotated.read_bytes() if temp_annotated.exists() else None
            GLOBAL_STATE.update(res, motion=motion, jpeg_bytes=img_bytes)
        except Exception as e:
            _SMOOTHER.reset()  # camera gap — don't hold stale state
            sample = Path("snapshots/snapshot_20261004_141957.jpg")
            if sample.exists():
                try:
                    res = detect_garage_status(sample, annotate=True, output_annotated_path=temp_annotated)
                    img_bytes = temp_annotated.read_bytes() if temp_annotated.exists() else None
                    GLOBAL_STATE.update(res, motion="stationary", jpeg_bytes=img_bytes)
                except Exception:
                    pass

        # Switch to moving interval if motion detected or recently triggered
        is_fast = (time.time() < GLOBAL_STATE.fast_polling_until) or (last_pct is not None and motion != "stationary")
        sleep_time = moving_interval if is_fast else idle_interval
        GLOBAL_STATE.wake_event.wait(timeout=sleep_time)
        GLOBAL_STATE.wake_event.clear()


def start_web_server(port: int = DEFAULT_PORT, host: str = DEFAULT_HOST, start_updater: bool = False, webhook_url: str = DEFAULT_WEBHOOK_URL) -> ThreadingHTTPServer:
    """Starts the ThreadingHTTPServer."""
    server = ThreadingHTTPServer((host, port), DashboardHTTPHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    print(f"\n=======================================================", flush=True)
    print(f"  GARAGE CAMERA VISION - LIVE WEB DASHBOARD LAUNCHED", flush=True)
    print(f"  URL: http://{host if host != '0.0.0.0' else 'localhost'}:{port}", flush=True)
    print(f"=======================================================\n", flush=True)

    if start_updater:
        updater_thread = threading.Thread(
            target=run_standalone_updater,
            args=(webhook_url,),
            daemon=True,
        )
        updater_thread.start()

    return server


def main():
    parser = argparse.ArgumentParser(description="Run the Modern Garage Camera Web Dashboard.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default: {DEFAULT_PORT})")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"HTTP host (default: {DEFAULT_HOST})")
    parser.add_argument("--url", default=DEFAULT_WEBHOOK_URL, help="Camera webhook URL")
    parser.add_argument("--no-updater", action="store_true", help="Do not run standalone camera polling loop")

    args = parser.parse_args()

    # Pre-populate state from any local sample snapshot if available
    sample = Path("snapshots/snapshot_20261004_141957.jpg")
    if sample.exists():
        temp_annotated = Path("snapshots/ha_latest_annotated.jpg")
        res = detect_garage_status(sample, annotate=True, output_annotated_path=temp_annotated)
        img_bytes = temp_annotated.read_bytes() if temp_annotated.exists() else None
        GLOBAL_STATE.update(res, motion="stationary", jpeg_bytes=img_bytes)

    server = start_web_server(
        port=args.port,
        host=args.host,
        start_updater=not args.no_updater,
        webhook_url=args.url,
    )

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping web dashboard...")
        server.shutdown()


if __name__ == "__main__":
    main()
