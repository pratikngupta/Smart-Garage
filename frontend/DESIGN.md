# Garage Vision — Design System

Identity: a powder-coated industrial machine panel — the dashboard reads as the control
panel of the machine it watches. Dark steel-tinted zinc base (kept from the original theme),
one safety-amber accent, and pilot lamps for state.

## Color tokens (`src/index.css`)

| Token | Hex | Use |
|---|---|---|
| `--steel-950/900/850/800/750` | `#0C0E11 … #2B323C` | app bg / panels / raised / hover / seams |
| `--seam`, `--seam-dim` | `#262D36`, `#1D232B` | 1px machined seams |
| `--text-1/2/3` | `#EDEFF2 / #9AA3AD / #667080` | primary / secondary / tertiary |
| `--safety` | `#FFB020` | the single accent — actionable + in-motion only (armed buttons, active gauge, focus) |
| `--lamp-green/amber/red/off` | `#46C878 / #FFB020 / #FF5A3C / #39414C` | pilot lamps: secured/online, moving, open/link-lost, muted |
| `--ir` | `#9D8CFF` | IR-mode overlay on the feed only |

State vocabulary lives in `src/lib/status.js` (`doorState`): one source of truth for the
lamp, rail label, elevation headline and log chip across the whole UI.

## Type

- **Big Shoulders Display** (500–800) — wordmark, the one hero numeral, panel titles, headlines
- **Archivo** (400–700) — body and UI labels
- **IBM Plex Mono** (400–600, tabular) — all data, timestamps, frame ids

Sentence case everywhere (no all-caps labels; the only caps are video-overlay tags like
`IR`, `STALE`, `TAG LOST`). The hero elevation numeral is the only oversized type on the page.

## Layout

- **Status rail** — brand, door lamp, camera lamp, ticking clock; maintenance actions
  (print tag, mute/enable tracking) on the right.
- **Hero band** — elevation panel (numeral + headline + tracking mode + operate/scan,
  full-height door stage with ruler and tag chip) beside the 16:9 live feed.
- **Telemetry rail** — one seamed surface (not five cards): polling, confidence, latency,
  corridor, frame.
- **Activity** — log table with status chips.

Responsive: 1080px collapses the hero band to one column (door stage goes full width);
860px/560px wrap the telemetry rail 5→3→2 and the feed footer 4→2.

## UX conventions

- Operate door is a two-stage arm button ("Operate door" → "Confirm operate", 4s disarm)
  instead of `window.confirm`; the trigger response renders as an inline mono line.
- Feed lamp: green `Live` → amber `Feed stale` (>5s without an update) → red `Link lost`.
- Motion is limited to the door-stage transform, lamp color changes and hover states;
  `prefers-reduced-motion` disables it.

## Build

`npm run build` outputs to `frontend/dist`, which `web_dashboard.py` serves at `/`.
Always rebuild after source changes or the running dashboard keeps the old bundle.
