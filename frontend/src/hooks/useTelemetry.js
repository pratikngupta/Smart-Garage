import { useState, useEffect, useRef, useCallback } from 'react';

const INITIAL_STATE = {
  status: 'CLOSED',
  open_percent: 0,
  confidence: 94.0,
  inference_ms: 22.0,
  tag_detected: true,
  y_pos: 1020,
  motion: 'stationary',
  is_fast_mode: false,
  fast_remaining_sec: 0,
  last_updated: null,
  frame_id: 0,
  events: [
    {
      time: new Date().toLocaleTimeString(),
      type: 'system',
      message: 'Vision telemetry connection established',
      status: 'CLOSED',
    },
  ],
  lowlight: false,
  status_disabled: false,
  poll_interval_idle: 3.0,
  poll_interval_moving: 0.8,
  current_poll_interval: 3.0,
  polling_mode: 'idle',
};

export function useTelemetry() {
  const [data, setData] = useState(INITIAL_STATE);
  const [connected, setConnected] = useState(false);
  const [isScanning, setIsScanning] = useState(false);
  const [isOperating, setIsOperating] = useState(false);
  const [command, setCommand] = useState(null);
  const [isTogglingStatus, setIsTogglingStatus] = useState(false);
  const wsRef = useRef(null);
  const reconnectTimerRef = useRef(null);

  const applyData = useCallback((payload) => {
    setData((prev) => ({
      ...prev,
      ...payload,
      events: payload.events || prev.events,
    }));
  }, []);

  // Auto-clear inline command feedback so it doesn't linger
  useEffect(() => {
    if (!command) return undefined;
    const t = setTimeout(() => setCommand(null), 6000);
    return () => clearTimeout(t);
  }, [command]);

  const fetchHttp = useCallback(async () => {
    try {
      const res = await fetch(`/api/status?t=${Date.now()}`);
      if (res.ok) {
        const json = await res.json();
        applyData(json);
        setConnected(true);
      } else {
        setConnected(false);
      }
    } catch {
      setConnected(false);
    }
  }, [applyData]);

  const connectWebSocket = useCallback(() => {
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) return;

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const host = window.location.host;
    const wsUrl = `${protocol}//${host}/api/ws`;

    try {
      const socket = new WebSocket(wsUrl);
      wsRef.current = socket;

      socket.onopen = () => {
        setConnected(true);
      };

      socket.onmessage = (event) => {
        try {
          const parsed = JSON.parse(event.data);
          applyData(parsed);
        } catch (err) {
          console.error('Failed to parse telemetry frame', err);
        }
      };

      socket.onclose = () => {
        setConnected(false);
        // Fallback polling and reconnect attempts
        fetchHttp();
        reconnectTimerRef.current = setTimeout(connectWebSocket, 3000);
      };

      socket.onerror = () => {
        socket.close();
      };
    } catch (e) {
      console.warn('WebSocket setup exception', e);
      fetchHttp();
      reconnectTimerRef.current = setTimeout(connectWebSocket, 3000);
    }
  }, [applyData, fetchHttp]);

  useEffect(() => {
    fetchHttp();
    connectWebSocket();

    // Fallback heartbeat polling interval
    const interval = setInterval(fetchHttp, 2500);

    return () => {
      clearInterval(interval);
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
      if (wsRef.current) wsRef.current.close();
    };
  }, [connectWebSocket, fetchHttp]);

  const scanNow = async () => {
    if (isScanning) return;
    setIsScanning(true);
    try {
      await fetch('/api/scan', { method: 'POST' });
      await fetchHttp();
    } catch (e) {
      console.error('Scan command failed', e);
    } finally {
      setIsScanning(false);
    }
  };

  const operateDoor = async () => {
    if (isOperating) return;
    setIsOperating(true);
    setCommand(null);
    try {
      const res = await fetch('/api/trigger', { method: 'POST' });
      const json = await res.json();
      setCommand(
        json.success
          ? { text: json.message, ok: true }
          : { text: `Trigger failed — ${json.error || 'unknown error'}`, ok: false },
      );
      await fetchHttp();
    } catch (e) {
      setCommand({ text: `Trigger failed — ${e.message}`, ok: false });
    } finally {
      setIsOperating(false);
    }
  };

  const toggleStatusDisabled = async (forceValue) => {
    if (isTogglingStatus) return;
    setIsTogglingStatus(true);
    try {
      const target = forceValue !== undefined ? forceValue : !data.status_disabled;
      const res = await fetch('/api/status/toggle', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ disabled: target }),
      });
      if (res.ok) {
        const json = await res.json();
        if (json.status) {
          applyData(json.status);
        }
      }
    } catch (e) {
      console.error('Failed to toggle status disabled state', e);
    } finally {
      setIsTogglingStatus(false);
    }
  };

  return {
    data,
    connected,
    isScanning,
    isOperating,
    isTogglingStatus,
    command,
    scanNow,
    operateDoor,
    toggleStatusDisabled,
  };
}
