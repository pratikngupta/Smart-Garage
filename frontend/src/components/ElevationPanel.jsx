import { useEffect, useState } from 'react';
import { doorState } from '../lib/status';
import { SwapIcon, ScanIcon, EyeIcon } from './icons';

export function ElevationPanel({
  data,
  connected,
  isScanning,
  isOperating,
  isTogglingStatus,
  command,
  onOperate,
  onScan,
  onEnableTracking,
}) {
  const st = doorState(data);
  const percent = data.open_percent ?? 0;
  const lift = (percent / 100) * 78;
  const fastActive = Boolean(data.is_fast_mode) || (data.fast_remaining_sec ?? 0) > 0;
  const doorActive = isOperating || st.key === 'moving';
  const [armed, setArmed] = useState(false);

  // Armed confirm state disarms itself after 4s
  useEffect(() => {
    if (!armed) return undefined;
    const t = setTimeout(() => setArmed(false), 4000);
    return () => clearTimeout(t);
  }, [armed]);

  // Disarm once the command has been sent
  useEffect(() => {
    if (armed && command) setArmed(false);
  }, [armed, command]);

  const tagPanelLabel = data.tag_panel || 'middle';

  return (
    <section className="panel" aria-label="Door elevation">
      <div className="panel-head">
        <h2 className="panel-title">Door elevation</h2>
        <span className={`panel-meta ${data.tag_detected ? '' : 'warn'}`}>
          {data.tag_detected ? `TAG:0 · ${tagPanelLabel} panel` : 'Tag not visible'}
        </span>
      </div>

      <div className="panel-body elevation-body">
        <div className="elevation-left">
          <div className="hero-numeral" aria-hidden="true">
            {Math.round(percent)}
            <span className="unit">%</span>
          </div>

          <div>
            <h3 className="elevation-headline">{st.headline}</h3>
            <p className="elevation-detail">{st.detail}</p>
            <p className="elevation-meta">
              {fastActive
                ? `Fast tracking · ${data.fast_remaining_sec ?? 0}s remaining`
                : `Idle tracking · ${(data.poll_interval_idle ?? 3.0).toFixed(1)}s`}
            </p>
          </div>

          <div className="elevation-actions">
            <button
              type="button"
              className={`btn btn-operate ${armed ? 'btn-armed' : ''}`}
              onClick={() => (armed ? onOperate() : setArmed(true))}
              disabled={!connected || isOperating}
              title="Sends the door trigger and switches to fast tracking for 30 seconds"
            >
              <SwapIcon />
              <span>{isOperating ? 'Sending…' : armed ? 'Confirm operate' : 'Operate door'}</span>
            </button>
            <button
              type="button"
              className="btn"
              onClick={onScan}
              disabled={!connected || isScanning}
              title="Capture one snapshot and run detection immediately"
            >
              <ScanIcon />
              <span>{isScanning ? 'Scanning…' : 'Scan now'}</span>
            </button>
            {st.key === 'muted' && (
              <button
                type="button"
                className="btn btn-armed"
                onClick={onEnableTracking}
                disabled={isTogglingStatus}
                title="Resume door status tracking"
              >
                <EyeIcon />
                <span>Enable tracking</span>
              </button>
            )}
          </div>

          <div className={`command-line ${command && !command.ok ? 'error' : ''}`} role="status">
            {command ? command.text : ' '}
          </div>

          {/* Scrypted motion source indicator */}
          {data.last_motion_device && data.motion === 'motion_detected' && (
            <div className="panel-meta">
              <span style={{ color: 'var(--safety)' }}>◉</span>{' '}
              Motion from camera {data.last_motion_device}
            </div>
          )}
        </div>

        <div className={`door-stage${st.key === 'muted' ? ' muted' : ''}${doorActive ? ' operating' : ''}`}>
          <div className="stage-ruler" aria-hidden="true">
            {[100, 75, 50, 25, 0].map((v) => (
              <span className="ruler-item" key={v}>
                <span>{v}</span>
                <span className="ruler-tick" />
              </span>
            ))}
          </div>
          <div className="stage-frame" role="img" aria-label={`Door elevation ${Math.round(percent)} percent`}>
            <div className="stage-ceiling" />
            <svg className="stage-car" viewBox="0 0 240 80" aria-hidden="true">
              <path d="M15 55 L35 25 L85 15 L160 15 L195 28 L230 45 L235 60 L220 60 C215 50 195 50 190 60 L60 60 C55 50 35 50 30 60 Z" />
            </svg>
            <div className="door-assembly" style={{ transform: `translateY(-${lift}%)` }}>
              <div className="slat">
                {data.tag_panel === 'top' && <span className="tag-chip">TAG:0</span>}
              </div>
              <div className="slat">
                {(data.tag_panel === 'middle' || !data.tag_panel) && <span className="tag-chip">TAG:0</span>}
              </div>
              <div className="slat" />
              <div className="slat">
                {data.tag_panel === 'bottom' && <span className="tag-chip">TAG:0</span>}
              </div>
            </div>
            <div className="stage-floor" />
          </div>
        </div>
      </div>
    </section>
  );
}
