import { useState, useEffect, useRef } from 'react';
import { useNow } from '../hooks/useNow';

export function CameraFeed({ data, connected }) {
  const [currentSrc, setCurrentSrc] = useState('/api/snapshot');
  const bufferRef = useRef(null);
  const frameId = data.frame_id ?? 0;
  const now = useNow(1000);

  // Double-buffering: preloads the next snapshot before swapping src to avoid blank flicker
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

  const lastTs = data.last_updated ? new Date(data.last_updated).getTime() : null;
  const stale = Boolean(connected && lastTs && now.getTime() - lastTs > 5000);
  const feedLamp = !connected ? 'red' : stale ? 'amber' : 'green';
  const feedLabel = !connected ? 'Link lost' : stale ? 'Feed stale' : 'Live';

  const pollInterval =
    data.current_poll_interval ?? (data.is_fast_mode ? (data.poll_interval_moving ?? 0.8) : (data.poll_interval_idle ?? 3.0));

  return (
    <section className="panel" aria-label="Live camera feed">
      <div className="panel-head">
        <h2 className="panel-title">Live feed</h2>
        <span className="lamp-group">
          <span className={`lamp lamp-${feedLamp}`} aria-hidden="true" />
          {feedLabel}
        </span>
      </div>

      <div className="panel-body feed-body">
        <div className="feed-viewport">
          <img
            src={currentSrc}
            alt="Live view of the garage door from the overhead camera"
            className="feed-image"
          />

          <div className="feed-tags">
            {data.lowlight && <span className="feed-tag ir">IR</span>}
            {connected && !data.tag_detected && <span className="feed-tag warn">TAG LOST</span>}
            {stale && <span className="feed-tag alert">STALE</span>}

            {/* HUD corner marks — precision instrument aesthetic */}
            <div className="hud-corners" aria-hidden="true">
              <span className="hud-corner tl" />
              <span className="hud-corner tr" />
              <span className="hud-corner bl" />
              <span className="hud-corner br" />
            </div>

            {/* Timestamp overlay */}
            <div className="feed-timestamp">{lastTs ? new Date(lastTs).toLocaleTimeString([], { hour12: false }) : '--:--:--'}</div>
          </div>
        </div>
        <div className="feed-footer">
          <div className="feed-footer-item">
            <span className="feed-footer-label">Frame</span>
            <span className="feed-footer-val">#{String(frameId).padStart(4, '0')}</span>
          </div>
          <div className="feed-footer-item">
            <span className="feed-footer-label">Latency</span>
            <span className="feed-footer-val">{(data.inference_ms ?? 0).toFixed(1)} ms</span>
          </div>
          <div className="feed-footer-item">
            <span className="feed-footer-label">Polling</span>
            <span className="feed-footer-val">{pollInterval.toFixed(1)}s</span>
          </div>
          <div className="feed-footer-item">
            <span className="feed-footer-label">Resolution</span>
            <span className="feed-footer-val">2304×1296</span>
          </div>
        </div>
      </div>
    </section>
  );
}
