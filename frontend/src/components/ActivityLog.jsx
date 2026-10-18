import { statusChipClass } from '../lib/status';

export function ActivityLog({ events }) {
  const logList = events && events.length > 0 ? events : [];

  return (
    <section className="panel" aria-label="Activity log">
      <div className="panel-head">
        <h2 className="panel-title">Activity</h2>
        <span className="panel-meta">{logList.length} entries</span>
      </div>

      <div className="log-body">
        <table className="log-table">
          <thead>
            <tr>
              <th style={{ width: 74 }}>Time</th>
              <th style={{ width: 92 }}>Type</th>
              <th>Message</th>
              <th style={{ width: 84, textAlign: 'right' }}>Status</th>
            </tr>
          </thead>
          <tbody>
            {logList.map((item, idx) => (
              <tr key={`${item.time}-${idx}`}>
                <td className="log-time">{item.time}</td>
                <td className="log-type">{item.type || 'system'}</td>
                <td className="log-message" title={item.message}>
                  {item.message}
                </td>
                <td style={{ textAlign: 'right' }}>
                  <span className={statusChipClass(item.status)}>{item.status || 'LOG'}</span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
