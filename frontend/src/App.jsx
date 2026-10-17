import React from 'react';
import { useTelemetry } from './hooks/useTelemetry';
import { Header } from './components/Header';
import { MetricsGrid } from './components/MetricsGrid';
import { DoorVisualizer } from './components/DoorVisualizer';
import { ActivityLog } from './components/ActivityLog';
import { CameraFeed } from './components/CameraFeed';
import './App.css';

export default function App() {
  const {
    data,
    connected,
    isScanning,
    isOperating,
    isTogglingStatus,
    scanNow,
    operateDoor,
    toggleStatusDisabled,
  } = useTelemetry();

  return (
    <div className="dashboard-container">
      <Header
        connected={connected}
        status={data.status}
        statusDisabled={data.status_disabled}
        isScanning={isScanning}
        isOperating={isOperating}
        isTogglingStatus={isTogglingStatus}
        onScan={scanNow}
        onOperate={operateDoor}
        onToggleStatusDisabled={() => toggleStatusDisabled()}
        data={data}
      />

      {data.status_disabled && (
        <div className="status-disabled-banner">
          <div className="banner-content">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <circle cx="12" cy="12" r="10" />
              <line x1="12" y1="8" x2="12" y2="12" />
              <line x1="12" y1="16" x2="12.01" y2="16" />
            </svg>
            <span>
              <strong>Door status tracking is disabled</strong> (dawn / manual override). Door state is locked closed to prevent morning false alarms.
            </span>
          </div>
          <button
            type="button"
            className="btn btn-xs btn-warning"
            onClick={() => toggleStatusDisabled(false)}
            disabled={isTogglingStatus}
          >
            Enable now
          </button>
        </div>
      )}

      <MetricsGrid data={data} />

      <main className="dashboard-main-grid">
        <div className="column-left">
          <DoorVisualizer data={data} />
          <ActivityLog events={data.events} />
        </div>

        <div className="column-right">
          <CameraFeed data={data} />
        </div>
      </main>
    </div>
  );
}
