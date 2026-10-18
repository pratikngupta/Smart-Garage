// Minimal 13px stroke icons, sized to the 12.5px button label.

const base = {
  width: 13,
  height: 13,
  viewBox: '0 0 24 24',
  fill: 'none',
  stroke: 'currentColor',
  strokeWidth: 2,
  strokeLinecap: 'round',
  strokeLinejoin: 'round',
  'aria-hidden': true,
};

export function SwapIcon() {
  return (
    <svg {...base}>
      <path d="M8 20V4M8 4L4 8M8 4l4 4" />
      <path d="M16 4v16M16 20l-4-4M16 20l4-4" />
    </svg>
  );
}

export function ScanIcon() {
  return (
    <svg {...base}>
      <path d="M21 12a9 9 0 1 1-2.64-6.36" />
      <polyline points="21 3 21 9 15 9" />
    </svg>
  );
}

export function PrinterIcon() {
  return (
    <svg {...base}>
      <polyline points="6 9 6 2 18 2 18 9" />
      <path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2" />
      <rect x="6" y="14" width="12" height="8" />
    </svg>
  );
}

export function EyeIcon() {
  return (
    <svg {...base}>
      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
  );
}

export function EyeOffIcon() {
  return (
    <svg {...base}>
      <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" />
      <line x1="1" y1="1" x2="23" y2="23" />
    </svg>
  );
}

// Four slats of a sectional door, one slat in safety amber.
export function SlatMark() {
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <rect x="1.5" y="1.5" width="13" height="2.6" rx="0.5" fill="var(--text-2)" />
      <rect x="1.5" y="5.6" width="13" height="2.6" rx="0.5" fill="var(--text-2)" />
      <rect x="1.5" y="9.7" width="13" height="2.6" rx="0.5" fill="var(--safety)" />
      <rect x="1.5" y="13.8" width="13" height="1.2" rx="0.5" fill="var(--steel-750)" />
    </svg>
  );
}
