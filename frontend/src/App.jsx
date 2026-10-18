import React from 'react';
import { useTelemetry } from './hooks/useTelemetry';
import { StatusRail } from './components/StatusRail';
import { ElevationPanel } from './components/ElevationPanel';
import { TelemetryRail } from './components/TelemetryRail';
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
    command,
    scanNow,
    operateDoor,
    toggleStatusDisabled,
  } = useTelemetry();

  return (
    <div className="app-shell">
      <StatusRail
        data={data}
        connected={connected}
        isTogglingStatus={isTogglingStatus}
        onToggleStatusDisabled={() => toggleStatusDisabled()}
      />

      <div className="hero-band">
        <ElevationPanel
          data={data}
          connected={connected}
          isScanning={isScanning}
          isOperating={isOperating}
          isTogglingStatus={isTogglingStatus}
          command={command}
          onOperate={operateDoor}
          onScan={scanNow}
          onEnableTracking={() => toggleStatusDisabled(false)}
        />
        <CameraFeed data={data} connected={connected} />
      </div>

      <TelemetryRail data={data} />
      <ActivityLog events={data.events} />
    </div>
  );
}
