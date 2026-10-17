import React, { useState, useEffect, useRef } from 'react';

export function CameraFeed({ data }) {
  const [currentSrc, setCurrentSrc] = useState('/api/snapshot');
  const bufferRef = useRef(null);
  const frameId = data.frame_id ?? 0;

  // Double-buffering: preloads new snapshot in background before swapping src to prevent blank flicker
  useEffect(() => {
    const nextSrc = `/api/snapshot?t=${Date.now()}`;
    const img = new Image();
    bufferRef.current = img;

    img.onload = () => {
      setCurrentSrc(nextSrc);
    };
    img.src = nextSrc;

    return () => {
      img.onload = null;
    };
  }, [frameId]);

  return (
    <div className="card-panel">
      <div className="panel-header">
        <h2 className="panel-title">LIVE CAMERA FEED</h2>
        <div className="header-status-indicator">
          <span className="live-dot" />
          <span>Live feed</span>
        </div>
      </div>

      <div className="panel-body">
        {/* Aspect-Ratio Guarded Viewport with Zero Cumulative Layout Shift */}
        <div className="video-viewport">
          <img
            src={currentSrc}
            alt=""
            className="video-image"
          />

          {data.lowlight && (
            <div className="overlay-ir-tag">
              <span>IR mode</span>
            </div>
          )}
        </div>

        {/* Clean, Non-Cluttered Telemetry Footer */}
        <div className="feed-footer">
          <div className="feed-footer-item">
            <span className="feed-footer-label">Frame</span>
            <span className="font-mono feed-footer-val">#{frameId}</span>
          </div>
          <div className="feed-footer-item">
            <span className="feed-footer-label">Latency</span>
            <span className="font-mono feed-footer-val">{data.inference_ms?.toFixed(1) || '0.0'} ms</span>
          </div>
          <div className="feed-footer-item">
            <span className="feed-footer-label">Polling</span>
            <span className="font-mono feed-footer-val">
              {(data.current_poll_interval ?? (data.is_fast_mode ? (data.poll_interval_moving ?? 0.8) : (data.poll_interval_idle ?? 3.0))).toFixed(1)}s
            </span>
          </div>
          <div className="feed-footer-item">
            <span className="feed-footer-label">Resolution</span>
            <span className="font-mono feed-footer-val">2304×1296</span>
          </div>
        </div>
      </div>
    </div>
  );
}
