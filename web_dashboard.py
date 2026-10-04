#!/usr/bin/env python3
"""
Garage Camera Vision - Modern Live Web Dashboard

Provides a sleek, responsive, glassmorphic web dashboard for monitoring the garage
door in real-time, streaming camera frames with computer vision HUD overlays,
displaying live door height percentage, inference benchmarks, and triggering door controls.
"""

import argparse
import base64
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

    def register_trigger_callback(self, cb):
        self.on_trigger_callbacks.append(cb)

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
  <title>Smart Garage AI | Live Vision Dashboard</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600;700;800&family=JetBrains+Mono:wght@400;500;700&family=Inter:wght@300;400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg-primary: #070A12;
      --bg-secondary: #0D1322;
      --bg-card: rgba(17, 24, 43, 0.75);
      --bg-card-hover: rgba(23, 33, 58, 0.85);
      --border-subtle: rgba(255, 255, 255, 0.08);
      --border-glow: rgba(56, 189, 248, 0.25);
      
      --accent-emerald: #10B981;
      --accent-emerald-glow: rgba(16, 185, 129, 0.35);
      --accent-amber: #F59E0B;
      --accent-amber-glow: rgba(245, 158, 11, 0.35);
      --accent-crimson: #EF4444;
      --accent-crimson-glow: rgba(239, 68, 68, 0.35);
      --accent-cyan: #06B6D4;
      --accent-cyan-glow: rgba(6, 182, 212, 0.35);
      
      --text-main: #F8FAFC;
      --text-muted: #94A3B8;
      --text-dark: #64748B;
      
      --theme-current: var(--accent-emerald);
      --theme-glow: var(--accent-emerald-glow);
    }

    * {
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }

    body {
      background-color: var(--bg-primary);
      background-image: 
        radial-gradient(circle at 15% 15%, rgba(6, 182, 212, 0.07) 0%, transparent 45%),
        radial-gradient(circle at 85% 85%, rgba(16, 185, 129, 0.07) 0%, transparent 45%),
        radial-gradient(circle at 50% 50%, rgba(15, 23, 42, 0.5) 0%, transparent 100%);
      color: var(--text-main);
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      min-height: 100vh;
      overflow-x: hidden;
      padding: 24px;
      display: flex;
      flex-direction: column;
      gap: 24px;
    }

    /* Ambient top glow */
    .top-glow-bar {
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      height: 3px;
      background: linear-gradient(90deg, #06B6D4, var(--theme-current), #3B82F6);
      box-shadow: 0 0 16px var(--theme-current);
      transition: background 0.5s ease, box-shadow 0.5s ease;
      z-index: 1000;
    }

    /* Header Nav */
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: var(--bg-card);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      border: 1px solid var(--border-subtle);
      border-radius: 18px;
      padding: 16px 24px;
      box-shadow: 0 8px 32px 0 rgba(0, 0, 0, 0.36);
    }

    .brand-section {
      display: flex;
      align-items: center;
      gap: 16px;
    }

    .brand-icon {
      width: 44px;
      height: 44px;
      border-radius: 12px;
      background: linear-gradient(135deg, rgba(6, 182, 212, 0.2), rgba(16, 185, 129, 0.2));
      border: 1px solid var(--border-glow);
      display: flex;
      align-items: center;
      justify-content: center;
      color: var(--theme-current);
      transition: all 0.3s ease;
    }

    .brand-text h1 {
      font-family: 'Outfit', sans-serif;
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .brand-text p {
      font-size: 0.8rem;
      color: var(--text-muted);
      letter-spacing: 0.05em;
      text-transform: uppercase;
      font-family: 'JetBrains Mono', monospace;
    }

    .header-actions {
      display: flex;
      align-items: center;
      gap: 14px;
    }

    .pill-badge {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 14px;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid var(--border-subtle);
      border-radius: 9999px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.78rem;
      color: var(--text-muted);
    }

    .pulse-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background-color: var(--theme-current);
      box-shadow: 0 0 10px var(--theme-current);
      animation: pulseAnimation 2s infinite;
    }

    @keyframes pulseAnimation {
      0% { transform: scale(0.95); box-shadow: 0 0 0 0 var(--theme-glow); }
      70% { transform: scale(1.1); box-shadow: 0 0 0 8px rgba(0, 0, 0, 0); }
      100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(0, 0, 0, 0); }
    }

    .btn {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 8px 18px;
      border-radius: 12px;
      font-family: 'Inter', sans-serif;
      font-weight: 600;
      font-size: 0.85rem;
      cursor: pointer;
      border: 1px solid transparent;
      transition: all 0.25s cubic-bezier(0.16, 1, 0.3, 1);
      outline: none;
    }

    .btn-primary {
      background: linear-gradient(135deg, #1E293B, #0F172A);
      border-color: rgba(255, 255, 255, 0.12);
      color: var(--text-main);
    }

    .btn-primary:hover {
      background: linear-gradient(135deg, #334155, #1E293B);
      border-color: var(--accent-cyan);
      box-shadow: 0 0 16px var(--accent-cyan-glow);
      transform: translateY(-1px);
    }

    .btn-trigger {
      background: linear-gradient(135deg, #0284C7, #0369A1);
      color: #FFFFFF;
      box-shadow: 0 4px 14px rgba(2, 132, 199, 0.35);
    }

    .btn-trigger:hover {
      background: linear-gradient(135deg, #0EA5E9, #0284C7);
      box-shadow: 0 6px 20px rgba(14, 165, 233, 0.5);
      transform: translateY(-1px);
    }

    /* Main Grid */
    .dashboard-grid {
      display: grid;
      grid-template-columns: 1fr 1.35fr;
      gap: 24px;
    }

    @media (max-width: 1024px) {
      .dashboard-grid {
        grid-template-columns: 1fr;
      }
    }

    /* Card styling */
    .glass-card {
      background: var(--bg-card);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      border: 1px solid var(--border-subtle);
      border-radius: 20px;
      padding: 24px;
      box-shadow: 0 12px 36px 0 rgba(0, 0, 0, 0.35);
      display: flex;
      flex-direction: column;
      gap: 20px;
      position: relative;
      overflow: hidden;
      transition: border-color 0.3s ease, box-shadow 0.3s ease;
    }

    .glass-card:hover {
      border-color: rgba(255, 255, 255, 0.12);
    }

    .card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }

    .card-title {
      font-family: 'Outfit', sans-serif;
      font-size: 1.1rem;
      font-weight: 600;
      color: var(--text-main);
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .badge-status {
      font-family: 'Outfit', sans-serif;
      font-size: 0.82rem;
      font-weight: 700;
      letter-spacing: 0.05em;
      text-transform: uppercase;
      padding: 4px 12px;
      border-radius: 9999px;
      background: rgba(16, 185, 129, 0.15);
      color: var(--theme-current);
      border: 1px solid var(--theme-current);
      box-shadow: 0 0 12px var(--theme-glow);
      transition: all 0.3s ease;
    }

    /* Visualizer Section */
    .visualizer-container {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 24px;
      padding: 10px 0;
    }

    /* 3D Garage Door Simulation */
    .garage-simulation-frame {
      width: 100%;
      max-width: 380px;
      height: 260px;
      background: linear-gradient(180deg, #0F172A 0%, #090D1A 100%);
      border: 3px solid #1E293B;
      border-radius: 16px;
      position: relative;
      overflow: hidden;
      box-shadow: inset 0 10px 30px rgba(0, 0, 0, 0.7), 0 8px 24px rgba(0, 0, 0, 0.4);
    }

    /* Garage Interior Background */
    .garage-interior {
      position: absolute;
      inset: 0;
      background: radial-gradient(circle at 50% 70%, #1E293B 0%, #0F172A 80%);
      display: flex;
      flex-direction: column;
      justify-content: flex-end;
      align-items: center;
      padding-bottom: 20px;
    }

    .car-silhouette {
      width: 160px;
      height: 55px;
      opacity: 0.35;
      fill: #38BDF8;
    }

    /* Garage Door Slats (Sliding Upwards) */
    .garage-door-assembly {
      position: absolute;
      top: 0;
      left: 12px;
      right: 12px;
      height: 236px;
      transition: transform 0.6s cubic-bezier(0.2, 0.8, 0.2, 1);
      display: flex;
      flex-direction: column;
      gap: 3px;
      transform: translateY(0%);
    }

    .door-slat {
      flex: 1;
      background: linear-gradient(180deg, #334155 0%, #1E293B 100%);
      border-radius: 4px;
      border: 1px solid rgba(255, 255, 255, 0.08);
      box-shadow: 0 2px 4px rgba(0, 0, 0, 0.3);
      position: relative;
      display: flex;
      align-items: center;
      justify-content: center;
    }

    .door-slat::after {
      content: '';
      position: absolute;
      width: 30px;
      height: 3px;
      background: rgba(255, 255, 255, 0.15);
      border-radius: 2px;
    }

    /* Tracking Tag on Bottom Slat */
    .tag-marker-sim {
      width: 28px;
      height: 14px;
      background: #FFFFFF;
      border: 2px solid #000;
      border-radius: 2px;
      box-shadow: 0 0 8px #FFFFFF;
      position: absolute;
      right: 24px;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 8px;
      font-weight: 900;
      color: #000;
    }

    /* Floor line */
    .door-frame-floor {
      position: absolute;
      bottom: 0;
      left: 0;
      right: 0;
      height: 12px;
      background: #111827;
      border-top: 2px solid #374151;
    }

    /* Circular Door Percentage Gauge */
    .percentage-meter-wrap {
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 28px;
      width: 100%;
    }

    .circle-meter {
      position: relative;
      width: 110px;
      height: 110px;
      border-radius: 50%;
      background: conic-gradient(var(--theme-current) calc(var(--pct, 0) * 1%), rgba(255, 255, 255, 0.06) 0);
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 0 20px var(--theme-glow);
      transition: background 0.4s ease, box-shadow 0.4s ease;
    }

    .circle-meter-inner {
      width: 88px;
      height: 88px;
      border-radius: 50%;
      background: var(--bg-secondary);
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
    }

    .circle-value {
      font-family: 'Outfit', sans-serif;
      font-size: 1.6rem;
      font-weight: 800;
      color: var(--text-main);
      line-height: 1;
    }

    .circle-unit {
      font-size: 0.7rem;
      color: var(--text-muted);
      text-transform: uppercase;
      font-weight: 600;
      margin-top: 2px;
    }

    .state-details {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .state-big-label {
      font-family: 'Outfit', sans-serif;
      font-size: 1.5rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--text-main);
    }

    .state-subtext {
      font-size: 0.85rem;
      color: var(--text-muted);
      display: flex;
      align-items: center;
      gap: 6px;
    }

    /* Live Feed Card */
    .feed-container {
      position: relative;
      width: 100%;
      aspect-ratio: 16 / 9;
      background: #000;
      border-radius: 16px;
      overflow: hidden;
      border: 1px solid var(--border-subtle);
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5);
    }

    .feed-img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
      transition: opacity 0.2s ease;
    }

    .feed-overlay-tag {
      position: absolute;
      top: 12px;
      left: 12px;
      background: rgba(10, 15, 28, 0.8);
      backdrop-filter: blur(8px);
      padding: 6px 12px;
      border-radius: 8px;
      border: 1px solid rgba(255, 255, 255, 0.1);
      font-family: 'JetBrains Mono', monospace;
      font-size: 0.75rem;
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .feed-live-rec {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #EF4444;
      box-shadow: 0 0 8px #EF4444;
      animation: pulseAnimation 1.5s infinite;
    }

    .feed-controls {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }

    .select-rate {
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid var(--border-subtle);
      color: var(--text-main);
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 0.8rem;
      outline: none;
      font-family: 'Inter', sans-serif;
    }

    /* Metrics Grid */
    .metrics-row {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 16px;
    }

    @media (max-width: 768px) {
      .metrics-row {
        grid-template-columns: repeat(2, 1fr);
      }
    }

    .metric-card {
      background: var(--bg-card);
      backdrop-filter: blur(12px);
      border: 1px solid var(--border-subtle);
      border-radius: 16px;
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      transition: transform 0.2s ease, border-color 0.2s ease;
    }

    .metric-card:hover {
      transform: translateY(-2px);
      border-color: rgba(255, 255, 255, 0.15);
    }

    .metric-header {
      font-size: 0.78rem;
      color: var(--text-muted);
      text-transform: uppercase;
      font-weight: 600;
      letter-spacing: 0.05em;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }

    .metric-value {
      font-family: 'Outfit', sans-serif;
      font-size: 1.5rem;
      font-weight: 700;
      color: var(--text-main);
    }

    .metric-footer {
      font-size: 0.72rem;
      color: var(--text-dark);
      font-family: 'JetBrains Mono', monospace;
    }

    /* Event Timeline */
    .timeline-list {
      display: flex;
      flex-direction: column;
      gap: 10px;
      max-height: 220px;
      overflow-y: auto;
      padding-right: 6px;
    }

    .timeline-list::-webkit-scrollbar {
      width: 5px;
    }
    .timeline-list::-webkit-scrollbar-thumb {
      background: rgba(255, 255, 255, 0.1);
      border-radius: 10px;
    }

    .timeline-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 10px 14px;
      background: rgba(255, 255, 255, 0.02);
      border: 1px solid rgba(255, 255, 255, 0.04);
      border-radius: 10px;
      font-size: 0.82rem;
    }

    .timeline-left {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .timeline-time {
      font-family: 'JetBrains Mono', monospace;
      color: var(--text-dark);
      font-size: 0.75rem;
    }

    .timeline-msg {
      color: var(--text-main);
    }

    .timeline-badge {
      font-size: 0.7rem;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 6px;
      background: rgba(255, 255, 255, 0.06);
      color: var(--text-muted);
    }
  </style>
</head>
<body>
  <div class="top-glow-bar" id="glowBar"></div>

  <!-- Header -->
  <header>
    <div class="brand-section">
      <div class="brand-icon">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"></path>
          <polyline points="9 22 9 12 15 12 15 22"></polyline>
        </svg>
      </div>
      <div class="brand-text">
        <h1>GARAGE VISION <span style="font-size:0.65em; background:rgba(6,182,212,0.2); color:#38BDF8; padding:2px 8px; border-radius:6px;">LIVE</span></h1>
        <p>Real Time Garage Tracking</p>
      </div>
    </div>

    <div class="header-actions">
      <div class="pill-badge">
        <div class="pulse-dot" id="headerDot"></div>
        <span id="headerStatusText">CONNECTED</span>
      </div>
      <button class="btn btn-primary" id="btnScan" onclick="forceScan()">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/>
        </svg>
        Scan Now
      </button>
      <button class="btn btn-trigger" id="btnTrigger" onclick="triggerDoor()">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <rect x="3" y="3" width="18" height="18" rx="2" ry="2"/>
          <circle cx="12" cy="12" r="3"/>
        </svg>
        Operate Door
      </button>
    </div>
  </header>

  <!-- Metrics Row -->
  <div class="metrics-row">
    <div class="metric-card">
      <div class="metric-header">
        <span>Door Height</span>
        <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M12 5v14M5 12l7 7 7-7"/></svg>
      </div>
      <div class="metric-value" id="valPercent">0%</div>
      <div class="metric-footer" id="valMotion">Motion: Stationary</div>
    </div>

    <div class="metric-card">
      <div class="metric-header">
        <span>CV Confidence</span>
        <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/></svg>
      </div>
      <div class="metric-value" id="valConfidence">94.1%</div>
      <div class="metric-footer" id="valTagStatus">Tracking Tag: Locked</div>
    </div>

    <div class="metric-card">
      <div class="metric-header">
        <span>Inference Latency</span>
        <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
      </div>
      <div class="metric-value" id="valInference">22.4 ms</div>
      <div class="metric-footer">Hardware: CPU Multi-scale</div>
    </div>

    <div class="metric-card">
      <div class="metric-header">
        <span>Y Position Track</span>
        <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/></svg>
      </div>
      <div class="metric-value" id="valYPos">1020 px</div>
      <div class="metric-footer">Travel Corridor: 420-1020px</div>
    </div>
  </div>

  <!-- Main Split Grid -->
  <div class="dashboard-grid">
    <!-- Left: Door Visualizer & Status -->
    <div class="glass-card">
      <div class="card-header">
        <div class="card-title">
          <svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/></svg>
          Door State & Telemetry
        </div>
        <div class="badge-status" id="badgeStatus">CLOSED</div>
      </div>

      <div class="visualizer-container">
        <!-- 3D Door Simulation -->
        <div class="garage-simulation-frame">
          <div class="garage-interior">
            <svg class="car-silhouette" viewBox="0 0 240 80">
              <path d="M15 55 L35 25 L85 15 L160 15 L195 28 L230 45 L235 60 L220 60 C215 50 195 50 190 60 L60 60 C55 50 35 50 30 60 Z"/>
            </svg>
          </div>

          <!-- Door Slats -->
          <div class="garage-door-assembly" id="doorAssembly">
            <div class="door-slat"></div>
            <div class="door-slat"></div>
            <div class="door-slat"></div>
            <div class="door-slat">
              <div class="tag-marker-sim" id="tagSim">TAG</div>
            </div>
          </div>

          <div class="door-frame-floor"></div>
        </div>

        <!-- Circular Gauge & Readout -->
        <div class="percentage-meter-wrap">
          <div class="circle-meter" id="circleMeter" style="--pct: 0;">
            <div class="circle-meter-inner">
              <span class="circle-value" id="circleValue">0</span>
              <span class="circle-unit">percent</span>
            </div>
          </div>

          <div class="state-details">
            <div class="state-big-label" id="stateBigLabel">Secured & Closed</div>
            <div class="state-subtext">
              <span id="motionIcon">●</span>
              <span id="stateSubtext">Stationary at baseline floor</span>
            </div>
          </div>
        </div>
      </div>

      <!-- Activity Timeline -->
      <div style="border-top: 1px solid var(--border-subtle); padding-top: 16px;">
        <div style="font-size: 0.85rem; font-weight: 600; margin-bottom: 12px; color: var(--text-muted);">
          Recent Vision Activity
        </div>
        <div class="timeline-list" id="timelineList">
          <div class="timeline-item">
            <div class="timeline-left">
              <span class="timeline-time">--:--:--</span>
              <span class="timeline-msg">Initializing live activity feed...</span>
            </div>
            <span class="timeline-badge">SYSTEM</span>
          </div>
        </div>
      </div>
    </div>

    <!-- Right: Live Camera Stream with HUD -->
    <div class="glass-card">
      <div class="card-header">
        <div class="card-title">
          <svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><polygon points="23 7 16 12 23 17 23 7"/><rect x="1" y="5" width="15" height="14" rx="2" ry="2"/></svg>
          Live Annotated Camera Feed
        </div>
        <div class="feed-controls">
          <select class="select-rate" id="streamRate" onchange="changePollRate(this.value)">
            <option value="500">Live (0.5s)</option>
            <option value="1000" selected>Standard (1.0s)</option>
            <option value="2500">Eco (2.5s)</option>
            <option value="0">Paused</option>
          </select>
        </div>
      </div>

      <div class="feed-container">
        <img class="feed-img" id="liveFeedImg" src="/api/snapshot" alt="Camera Stream" onerror="handleImageError(this)">
        <div class="feed-overlay-tag">
          <div class="feed-live-rec"></div>
          <span>VISION HUD ACTIVE</span>
        </div>
        <div id="irBadge" style="display:none; position:absolute; top:12px; right:12px;
             background:rgba(88,28,135,0.85); backdrop-filter:blur(8px);
             padding:5px 11px; border-radius:8px; border:1px solid rgba(167,139,250,0.5);
             font-family:'JetBrains Mono',monospace; font-size:0.72rem; color:#DDD6FE;
             display:none; align-items:center; gap:6px;">
          <span style="font-size:0.9em;">🌙</span>
          <span>IR ENHANCED</span>
        </div>
      </div>

      <div style="display:flex; justify-content:space-between; align-items:center; font-size:0.75rem; color:var(--text-dark); font-family:'JetBrains Mono',monospace;">
        <span id="lastUpdatedTime">Last sync: --</span>
        <span id="feedModeLabel">Resolution: 2304x1296 (Corridor ROI)</span>
      </div>
    </div>
  </div>

  <script>
    let pollInterval = 1000;
    let pollTimer = null;
    let isFetching = false;

    // Theme color updating based on state
    function updateTheme(status, percent) {
      const root = document.documentElement;
      let color = '#10B981';
      let glow = 'rgba(16, 185, 129, 0.35)';

      if (status === 'CLOSED' || percent <= 3) {
        color = '#10B981'; // Emerald
        glow = 'rgba(16, 185, 129, 0.35)';
      } else if (status === 'OPEN' || percent >= 95) {
        color = '#EF4444'; // Crimson
        glow = 'rgba(239, 68, 68, 0.35)';
      } else {
        color = '#F59E0B'; // Amber
        glow = 'rgba(245, 158, 11, 0.35)';
      }

      root.style.setProperty('--theme-current', color);
      root.style.setProperty('--theme-glow', glow);
    }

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
        document.getElementById('headerStatusText').innerText = 'OFFLINE';
      } finally {
        isFetching = false;
      }
    }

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
      document.getElementById('valConfidence').innerText = conf.toFixed(1) + '%';
      document.getElementById('valInference').innerText = inf.toFixed(1) + ' ms';
      document.getElementById('valYPos').innerText = y;
      document.getElementById('valMotion').innerText = 'Motion: ' + motion.toUpperCase();
      document.getElementById('valTagStatus').innerText = data.tag_detected ? 'Tracking Tag: Locked' : 'Tag Lifted beyond corridor';

      // Badge status
      const badge = document.getElementById('badgeStatus');
      badge.innerText = status;

      // Circle meter
      const meter = document.getElementById('circleMeter');
      meter.style.setProperty('--pct', pct);
      document.getElementById('circleValue').innerText = pct;

      // Big label
      const bigLabel = document.getElementById('stateBigLabel');
      const subtext = document.getElementById('stateSubtext');
      const motionIcon = document.getElementById('motionIcon');

      if (status === 'CLOSED') {
        bigLabel.innerText = 'Secured & Closed';
        subtext.innerText = 'Stationary at baseline floor';
        motionIcon.innerText = '●';
      } else if (status === 'OPEN') {
        bigLabel.innerText = 'Fully Open (100%)';
        subtext.innerText = 'Door resting at top ceiling curve';
        motionIcon.innerText = '▲';
      } else {
        bigLabel.innerText = `Partially Open (${pct}%)`;
        subtext.innerText = motion === 'opening' ? 'Door is rising upwards' : (motion === 'closing' ? 'Door is descending' : 'Door stopped mid-travel');
        motionIcon.innerText = motion === 'opening' ? '▲' : (motion === 'closing' ? '▼' : '●');
      }

      // Simulation door translateY: 0% closed, -78% open
      const simAssembly = document.getElementById('doorAssembly');
      const liftAmount = (pct / 100.0) * 78;
      simAssembly.style.transform = `translateY(-${liftAmount}%)`;

      // Header status
      document.getElementById('headerStatusText').innerText = 'CONNECTED';

      // Last updated
      if (data.last_updated) {
        const dt = new Date(data.last_updated);
        document.getElementById('lastUpdatedTime').innerText = 'Last sync: ' + dt.toLocaleTimeString();
      }

      // Timeline events
      if (data.events && data.events.length > 0) {
        const list = document.getElementById('timelineList');
        list.innerHTML = data.events.map(ev => `
          <div class="timeline-item">
            <div class="timeline-left">
              <span class="timeline-time">${ev.time}</span>
              <span class="timeline-msg">${ev.message}</span>
            </div>
            <span class="timeline-badge">${ev.status || 'EVENT'}</span>
          </div>
        `).join('');
      }

      // IR badge + feed mode label
      const irBadge = document.getElementById('irBadge');
      const feedModeLabel = document.getElementById('feedModeLabel');
      if (data.lowlight) {
        irBadge.style.display = 'flex';
        feedModeLabel.innerText = '🌙 Low-Light Enhanced · 2304x1296';
        feedModeLabel.style.color = '#A78BFA';
      } else {
        irBadge.style.display = 'none';
        feedModeLabel.innerText = 'Resolution: 2304x1296 (Corridor ROI)';
        feedModeLabel.style.color = '';
      }

      // Refresh camera image
      refreshCameraImage();
    }

    function refreshCameraImage() {
      const img = document.getElementById('liveFeedImg');
      img.src = '/api/snapshot?t=' + Date.now();
    }

    function handleImageError(img) {
      // Avoid broken image display
      img.style.opacity = '0.5';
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
      btn.innerText = 'Scanning...';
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
      if (!confirm('Operate the garage door?')) return;
      const btn = document.getElementById('btnTrigger');
      const originalText = btn.innerHTML;
      btn.innerText = 'Triggering...';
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

    // Initialize loop
    fetchStatus();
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
