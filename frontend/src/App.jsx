import React from 'react';
import { useTelemetry } from './hooks/useTelemetry';
import { Header } from './components/Header';
import { MetricsGrid } from './components/MetricsGrid';
import { DoorVisualizer } from './components/DoorVisualizer';
import { ActivityLog } from './components/ActivityLog';
import { CameraFeed } from './components/CameraFeed';
import './App.css';

export default function App() {
  const { data, connected, isScanning, isOperating, scanNow, operateDoor } = useTelemetry();

  return (
    <div className="dashboard-container">
      <Header
        connected={connected}
        status={data.status}
        isScanning={isScanning}
        isOperating={isOperating}
        onScan={scanNow}
        onOperate={operateDoor}
      />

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
