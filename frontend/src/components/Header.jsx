import React from 'react';

export function Header({ connected, status, isScanning, isOperating, onScan, onOperate }) {
  const isClosed = status === 'CLOSED';
  const isOpen = status === 'OPEN';

  let statusText = 'Closed';
  let statusBadgeClass = 'badge-emerald';

  if (isOpen) {
    statusText = 'Open';
    statusBadgeClass = 'badge-rose';
  } else if (!isClosed) {
    statusText = 'Moving';
    statusBadgeClass = 'badge-amber';
  }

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
        </div>
      </div>

      <div className="header-actions">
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
