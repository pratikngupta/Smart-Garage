export function TelemetryRail({ data }) {
  const idle = data.poll_interval_idle ?? 3.0;
  const moving = data.poll_interval_moving ?? 0.8;
  const current = data.current_poll_interval ?? (data.is_fast_mode ? moving : idle);
  const fastMode = data.polling_mode === 'moving' || data.is_fast_mode;
  const updated = data.last_updated ? data.last_updated.slice(11, 19) : '—';

  return (
    <section className="telemetry-rail" aria-label="Telemetry">
      <div className="tele-cell">
        <span className="tele-label">Polling</span>
        <span className="tele-value">
          {current.toFixed(1)}
          <span className="unit">s</span>
          <span className={`mode-chip ${fastMode ? 'fast' : ''}`}>{fastMode ? 'moving' : 'idle'}</span>
        </span>
        <span className="tele-sub">
          idle {idle.toFixed(1)}s · moving {moving.toFixed(1)}s
        </span>
      </div>

      <div className="tele-cell">
        <span className="tele-label">Confidence</span>
        <span className="tele-value">
          {(data.confidence ?? 0).toFixed(1)}
          <span className="unit">%</span>
        </span>
        <span className="tele-sub">
          {data.tag_detected ? 'fiducial locked' : 'marker out of window'}
        </span>
      </div>

      <div className="tele-cell">
        <span className="tele-label">Latency</span>
        <span className="tele-value">
          {(data.inference_ms ?? 0).toFixed(1)}
          <span className="unit">ms</span>
        </span>
        <span className="tele-sub">edge CPU detector</span>
      </div>

      <div className="tele-cell">
        <span className="tele-label">Corridor</span>
        <span className="tele-value">
          {data.y_pos !== null && data.y_pos !== undefined ? (
            <>
              {data.y_pos}
              <span className="unit">px</span>
            </>
          ) : (
            'lifted'
          )}
        </span>
        <span className="tele-sub">
          travel {data.y_open ?? '—'}–{data.y_closed ?? '—'} px
        </span>
      </div>

      <div className="tele-cell">
        <span className="tele-label">Frame</span>
        <span className="tele-value">#{String(data.frame_id ?? 0).padStart(4, '0')}</span>
        <span className="tele-sub">updated {updated}</span>
      </div>
    </section>
  );
}
