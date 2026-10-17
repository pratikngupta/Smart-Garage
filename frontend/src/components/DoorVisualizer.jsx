import React from 'react';

export function DoorVisualizer({ data }) {
  const percent = data.open_percent ?? 0;
  const status = data.status || 'CLOSED';
  const motion = data.motion || 'stationary';

  // Translate door assembly upwards by percentage (0% = closed, 78% = open)
  const liftAmount = (percent / 100) * 78;

  let headline = 'Secured and closed';
  let detail = 'Stationary at baseline floor';

  if (data.status_disabled || status === 'DISABLED') {
    headline = 'Status tracking disabled';
    detail = 'Muted (dawn/lighting override active)';
  } else if (status === 'OPEN' || percent >= 95) {
    headline = 'Fully open';
    detail = 'Resting at top ceiling limit';
  } else if (percent > 0) {
    headline = `Partially open (${percent}%)`;
    if (motion === 'opening') detail = 'Door is rising';
    else if (motion === 'closing') detail = 'Door is descending';
    else detail = 'Stopped mid-travel';
  }

  return (
    <div className="card-panel">
      <div className="panel-header">
        <h2 className="panel-title">DOOR STATUS & ELEVATION</h2>
        <span className="panel-header-badge font-mono">{percent}%</span>
      </div>

      <div className="panel-body">
        {/* Architectural Elevation Schematic */}
        <div className="elevation-viewport">
          <div className="elevation-ruler">
            <div className="ruler-item">
              <span className="font-mono">100%</span>
              <span className="ruler-tick" />
            </div>
            <div className="ruler-item">
              <span className="font-mono">75%</span>
              <span className="ruler-tick" />
            </div>
            <div className="ruler-item">
              <span className="font-mono">50%</span>
              <span className="ruler-tick" />
            </div>
            <div className="ruler-item">
              <span className="font-mono">25%</span>
              <span className="ruler-tick" />
            </div>
            <div className="ruler-item">
              <span className="font-mono">0%</span>
              <span className="ruler-tick" />
            </div>
          </div>

          <div className="elevation-stage">
            <div className="stage-ceiling" />

            {/* Subtle Car Outline */}
            <svg className="stage-car-silhouette" viewBox="0 0 240 80">
              <path d="M15 55 L35 25 L85 15 L160 15 L195 28 L230 45 L235 60 L220 60 C215 50 195 50 190 60 L60 60 C55 50 35 50 30 60 Z" />
            </svg>

            {/* Door Slat Assembly (4 Panels: Top, Upper-Mid, Lower-Mid, Bottom) */}
            <div
              className="door-assembly"
              style={{ transform: `translateY(-${liftAmount}%)` }}
            >
              <div className="slat">
                {data.tag_panel === 'top' && (
                  <span className="tag-box font-mono">TAG:0</span>
                )}
              </div>
              <div className="slat">
                {(data.tag_panel === 'middle' || !data.tag_panel) && (
                  <span className="tag-box font-mono">TAG:0</span>
                )}
              </div>
              <div className="slat" />
              <div className="slat">
                {data.tag_panel === 'bottom' && (
                  <span className="tag-box font-mono">TAG:0</span>
                )}
              </div>
            </div>

            <div className="stage-floor" />
          </div>
        </div>

        {/* Status Readout Banner */}
        <div className="status-readout">
          <div className="status-readout-dial">
            <span className="font-mono readout-dial-val">{percent}</span>
            <span className="readout-dial-unit font-mono">%</span>
          </div>
          <div className="status-readout-text">
            <h3 className="status-headline">{headline}</h3>
            <p className="status-description">{detail}</p>
          </div>
        </div>
      </div>
    </div>
  );
}
