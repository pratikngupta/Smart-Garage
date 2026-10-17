import React from 'react';

export function MetricsGrid({ data }) {
  const percent = data.open_percent ?? 0;
  const confidence = data.confidence ?? 0;
  const latency = data.inference_ms ?? 0;
  const yPos = data.y_pos;
  const motion = data.motion || 'stationary';

  let motionLabel = 'Stationary at baseline floor';
  if (motion === 'opening') motionLabel = 'Rising upwards';
  else if (motion === 'closing') motionLabel = 'Descending';
  else if (percent > 0 && percent < 95) motionLabel = 'Stationary mid-travel';

  return (
    <div className="metrics-grid">
      <div className="metric-cell">
        <span className="metric-label">Door elevation</span>
        <div className="metric-value-row">
          <span className="metric-value font-mono">{percent}%</span>
        </div>
        <div className="metric-bar-track">
          <div
            className="metric-bar-fill"
            style={{ width: `${Math.min(100, Math.max(0, percent))}%` }}
          />
        </div>
        <span className="metric-subtext">{motionLabel}</span>
      </div>

      <div className="metric-cell">
        <span className="metric-label">Confidence score</span>
        <div className="metric-value-row">
          <span className="metric-value font-mono">{confidence.toFixed(1)}%</span>
        </div>
        <div className="metric-bar-track">
          <div
            className="metric-bar-fill"
            style={{ width: `${Math.min(100, Math.max(0, confidence))}%` }}
          />
        </div>
        <span className="metric-subtext">
          {data.tag_detected ? 'Fiducial marker locked' : 'Marker outside active window'}
        </span>
      </div>

      <div className="metric-cell">
        <span className="metric-label">Inference latency</span>
        <div className="metric-value-row">
          <span className="metric-value font-mono">{latency.toFixed(1)} ms</span>
        </div>
        <div className="metric-bar-track">
          <div
            className="metric-bar-fill metric-bar-latency"
            style={{ width: `${Math.min(100, (latency / 50) * 100)}%` }}
          />
        </div>
        <span className="metric-subtext">CPU multi-scale detector</span>
      </div>

      <div className="metric-cell">
        <span className="metric-label">Corridor position</span>
        <div className="metric-value-row">
          <span className="metric-value font-mono">{yPos !== null ? `${yPos} px` : 'Lifted'}</span>
        </div>
        <div className="metric-bar-track">
          <div
            className="metric-bar-fill metric-bar-neutral"
            style={{
              width: `${
                yPos !== null
                  ? Math.min(
                      100,
                      Math.max(
                        0,
                        (((data.y_closed ?? 796) - yPos) /
                          Math.max(1, (data.y_closed ?? 796) - (data.y_open ?? 240))) *
                          100
                      )
                    )
                  : 100
              }%`,
            }}
          />
        </div>
        <span className="metric-subtext">
          Travel: {data.y_open ?? 240}px – {data.y_closed ?? 796}px ({data.tag_panel || 'middle'} panel)
        </span>
      </div>
    </div>
  );
}
