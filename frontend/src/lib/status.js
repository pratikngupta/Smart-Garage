// Shared door-state vocabulary: one source of truth for lamp, label,
// headline and detail across the rail, elevation panel and log chips.

export function doorState(data = {}) {
  const status = data.status || 'CLOSED';
  const percent = data.open_percent ?? 0;
  const motion = data.motion || 'stationary';

  if (data.status_disabled || status === 'DISABLED') {
    return {
      key: 'muted',
      lamp: 'off',
      label: 'Muted',
      headline: 'Status tracking muted',
      detail: 'Door state locked to closed — dawn override active',
    };
  }

  if (status === 'OPEN' || percent >= 95) {
    return {
      key: 'open',
      lamp: 'red',
      label: 'Open',
      headline: 'Fully open',
      detail: 'Resting at top travel limit',
    };
  }

  if (percent > 0 || motion !== 'stationary') {
    const headline =
      motion === 'opening'
        ? 'Door is rising'
        : motion === 'closing'
          ? 'Door is descending'
          : `Held at ${Math.round(percent)}%`;
    return {
      key: 'moving',
      lamp: 'amber',
      label: 'Moving',
      headline,
      detail: 'Adaptive fast tracking active',
    };
  }

  return {
    key: 'closed',
    lamp: 'green',
    label: 'Secured',
    headline: 'Secured and closed',
    detail: 'Stationary at floor',
  };
}

export function statusChipClass(status) {
  switch (status) {
    case 'CLOSED':
      return 'chip chip-green';
    case 'OPEN':
      return 'chip chip-red';
    case 'OPENING':
    case 'CLOSING':
      return 'chip chip-amber';
    default:
      return 'chip';
  }
}
