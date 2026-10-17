export function Header({
  connected,
  status,
  statusDisabled,
  isScanning,
  isOperating,
  isTogglingStatus,
  onScan,
  onOperate,
  onToggleStatusDisabled,
  data = {},
}) {
  const isClosed = status === 'CLOSED';
  const isOpen = status === 'OPEN';

  let statusText = 'Closed';
  let statusBadgeClass = 'badge-emerald';

  if (statusDisabled || status === 'DISABLED') {
    statusText = 'Disabled';
    statusBadgeClass = 'badge-amber';
  } else if (isOpen) {
    statusText = 'Open';
    statusBadgeClass = 'badge-rose';
  } else if (!isClosed) {
    statusText = 'Moving';
    statusBadgeClass = 'badge-amber';
  }

  const idlePoll = data.poll_interval_idle ?? 3.0;
  const movingPoll = data.poll_interval_moving ?? 0.8;
  const currentPoll = data.current_poll_interval ?? (data.is_fast_mode ? movingPoll : idlePoll);
  const isMoving = data.polling_mode === 'moving' || data.is_fast_mode;

  return (
    <header className="header-bar">
      <div className="header-left">
        <span className="brand-logo">GV</span>
        <h1 className="header-title">Garage Vision</h1>
        <div className="header-badges">
          <div className={`indicator-badge ${connected ? 'status-online' : 'status-offline'}`}>
            <span className="solid-dot" />
            <span>{connected ? 'Operational' : 'Connecting'}</span>
          </div>
          <div className={`status-badge ${statusBadgeClass}`}>
            <span>{statusText}</span>
          </div>
          <div
            className="indicator-badge"
            title={`Adaptive Polling: Idle = ${idlePoll.toFixed(1)}s, Moving = ${movingPoll.toFixed(1)}s`}
          >
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <circle cx="12" cy="12" r="10" />
              <polyline points="12 6 12 12 16 14" />
            </svg>
            <span className="font-mono">{currentPoll.toFixed(1)}s</span>
            <span className="poll-badge-mode">({isMoving ? 'moving' : 'idle'})</span>
          </div>
        </div>
      </div>

      <div className="header-actions">
        <a
          href="/api/tag/printable.pdf"
          target="_blank"
          rel="noopener noreferrer"
          className="btn btn-secondary"
          title="Download full US Letter ArUco marker PDF (8.5x11 inches)"
        >
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <polyline points="6 9 6 2 18 2 18 9" />
            <path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2" />
            <rect x="6" y="14" width="12" height="8" />
          </svg>
          <span>Print Tag</span>
        </a>

        <button
          type="button"
          className={`btn ${statusDisabled ? 'btn-warning' : 'btn-secondary'}`}
          onClick={onToggleStatusDisabled}
          disabled={isTogglingStatus}
          title={statusDisabled ? "Enable door status tracking" : "Disable door status tracking (prevents dawn/dusk false alarms)"}
        >
          {statusDisabled ? (
            <>
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                <circle cx="12" cy="12" r="3" />
              </svg>
              <span>{isTogglingStatus ? 'Enabling...' : 'Enable status'}</span>
            </>
          ) : (
            <>
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" />
                <line x1="1" y1="1" x2="23" y2="23" />
              </svg>
              <span>{isTogglingStatus ? 'Disabling...' : 'Disable status'}</span>
            </>
          )}
        </button>

        <button
          type="button"
          className="btn btn-secondary"
          onClick={onScan}
          disabled={isScanning}
        >
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/>
          </svg>
          <span>{isScanning ? 'Scanning...' : 'Scan now'}</span>
        </button>

        <button
          type="button"
          className="btn btn-primary"
          onClick={onOperate}
          disabled={isOperating}
        >
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <rect x="3" y="3" width="18" height="18" rx="2"/>
            <circle cx="12" cy="12" r="3"/>
          </svg>
          <span>{isOperating ? 'Triggering...' : 'Operate door'}</span>
        </button>
      </div>
    </header>
  );
}
