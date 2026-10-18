import { useNow } from '../hooks/useNow';
import { doorState } from '../lib/status';
import { PrinterIcon, EyeIcon, EyeOffIcon, SlatMark } from './icons';

export function StatusRail({ data, connected, isTogglingStatus, onToggleStatusDisabled }) {
  const st = doorState(data);
  const now = useNow(1000);
  const clock = now.toLocaleTimeString([], { hour12: false });
  const muted = st.key === 'muted';

  // Count active Scrypted motion cameras
  const activeCameras = data.scrypted_motion_devices
    ? Object.values(data.scrypted_motion_devices).filter(Boolean).length
    : 0;

  return (
    <header className="status-rail">
      <div className="rail-brand">
        <span className="brand-mark">
          <SlatMark />
        </span>
        <span className="brand-name">Garage Vision</span>
      </div>

      <div className="rail-status">
        <span className="lamp-group">
          <span className={`lamp ${st.lamp !== 'off' ? `lamp-${st.lamp} breathing` : ''}`} aria-hidden="true" />
          {st.label}
        </span>
        <span className="lamp-group">
          <span className={`lamp ${connected ? 'lamp-green breathing' : 'lamp-red'}`} aria-hidden="true" />
          {connected ? 'Camera online' : 'Camera link lost'}
        </span>
        <span className="lamp-group">
          <span className={`lamp ${data.motion === 'motion_detected' ? 'lamp-red breathing' : ''}`} aria-hidden="true" />
          {data.motion === 'motion_detected'
            ? `Motion${activeCameras > 0 ? ` (${activeCameras} cam)` : ''}`
            : 'No motion'}
        </span>
        <span className="rail-clock" title="Local time">
          {clock}
        </span>
      </div>

      <div className="rail-actions">
        <a
          href="/api/tag/printable.pdf"
          target="_blank"
          rel="noopener noreferrer"
          className="btn btn-ghost"
          title="Download the full US Letter ArUco tag — print at 100% scale"
        >
          <PrinterIcon />
          <span>Print tag</span>
        </a>
        <button
          type="button"
          className={`btn btn-ghost ${muted ? 'btn-armed' : ''}`}
          onClick={onToggleStatusDisabled}
          disabled={isTogglingStatus}
          title={
            muted
              ? 'Resume door status tracking'
              : 'Pause status tracking — prevents dawn and dusk false alarms'
          }
        >
          {muted ? <EyeIcon /> : <EyeOffIcon />}
          <span>{isTogglingStatus ? 'Updating…' : muted ? 'Enable tracking' : 'Mute tracking'}</span>
        </button>
      </div>
    </header>
  );
}
