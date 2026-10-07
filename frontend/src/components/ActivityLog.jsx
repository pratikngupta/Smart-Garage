import React from 'react';

export function ActivityLog({ events }) {
  const logList = events && events.length > 0 ? events : [];

  return (
    <div className="card-panel flex-1">
      <div className="panel-header">
        <h2 className="panel-title">ACTIVITY LOG</h2>
        <span className="panel-subtext font-mono">{logList.length} entries</span>
      </div>

      <div className="panel-body no-padding">
        <div className="log-table-wrapper">
          <table className="log-table">
            <thead>
              <tr>
                <th style={{ width: '85px' }}>Timestamp</th>
                <th style={{ width: '70px' }}>Type</th>
                <th>Message</th>
                <th style={{ width: '70px', textAlign: 'right' }}>Status</th>
              </tr>
            </thead>
            <tbody>
              {logList.map((item, idx) => (
                <tr key={`${item.time}-${idx}`}>
                  <td className="font-mono text-tertiary">{item.time}</td>
                  <td className="text-secondary">{item.type || 'system'}</td>
                  <td className="log-message text-primary">{item.message}</td>
                  <td className="text-right">
                    <span className="log-tag font-mono">{item.status || 'LOG'}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
