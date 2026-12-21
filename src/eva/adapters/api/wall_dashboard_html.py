"""Customizable Skylight / The Burrow-style Family Wall Dashboard HTML (`/wand`).

Designed for Ubiquiti UniFi Connect Display (`UC-Display21`, 1920x1080 touchscreen, landscape &
portrait) as well as any household tablet or browser. Zero external CDN dependencies, 60 FPS
CSS grid, always-on offline "Hey Eva" wake-word dock (`/internal/v1/appliance/living/wake-check`),
live sync with Eva's `beheer_wandscherm` & `beheer_gezinsbord`, and direct touch customizer.
"""

from __future__ import annotations

from pathlib import Path

from eva.adapters.api.wall_light_rooms import WALL_LIGHT_ROOMS_JS

WALL_DASHBOARD_HTML = """<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<title>Eva · Gezins-Hoofdscherm</title>
<script src="/internal/v1/appliance/static/eva-voice.js"></script><script src="/internal/v1/appliance/static/eva-wall-live.js"></script><script src="/internal/v1/appliance/static/eva-wall-view.js"></script><script src="/internal/v1/appliance/static/eva-wall-overlay.js" defer></script>
<style>
  :root {
    --bg: #070c18;
    --bg-accent: radial-gradient(circle at 12% 8%, rgba(56, 189, 248, 0.16), transparent 42%),
                 radial-gradient(circle at 88% 12%, rgba(16, 185, 129, 0.12), transparent 38%);
    --card: rgba(15, 23, 42, 0.86);
    --card-solid: #0f172a;
    --card-border: rgba(148, 163, 184, 0.18);
    --surface: rgba(30, 41, 59, 0.72);
    --text: #f8fafc;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #34d399;
    --danger: #f87171;
    --shadow: 0 12px 32px rgba(2, 6, 23, 0.45);
    --radius: 20px;
  }

  body[data-theme="skylight-light"] {
    --bg: #f3f6fb;
    --bg-accent: radial-gradient(circle at 10% 0%, rgba(59, 130, 246, 0.08), transparent 45%),
                 radial-gradient(circle at 92% 10%, rgba(236, 72, 153, 0.07), transparent 40%);
    --card: #ffffff;
    --card-solid: #ffffff;
    --card-border: rgba(15, 23, 42, 0.09);
    --surface: #f1f5f9;
    --text: #0f172a;
    --muted: #64748b;
    --accent: #2563eb;
    --accent-2: #059669;
    --danger: #dc2626;
    --shadow: 0 8px 26px rgba(15, 23, 42, 0.07);
  }

  body[data-theme="warm-linen"] {
    --bg: #f6f1e7;
    --bg-accent: radial-gradient(circle at 15% 0%, rgba(217, 119, 6, 0.09), transparent 45%),
                 radial-gradient(circle at 88% 12%, rgba(16, 185, 129, 0.07), transparent 40%);
    --card: #fffdf9;
    --card-solid: #fffdf9;
    --card-border: rgba(120, 92, 60, 0.14);
    --surface: #efe7da;
    --text: #292118;
    --muted: #786a58;
    --accent: #c2592c;
    --accent-2: #2f7d57;
    --danger: #b91c1c;
    --shadow: 0 8px 24px rgba(68, 45, 20, 0.07);
  }

  body[data-theme="forest-burrow"] {
    --bg: #0b1410;
    --bg-accent: radial-gradient(circle at 14% 8%, rgba(52, 211, 153, 0.15), transparent 42%),
                 radial-gradient(circle at 86% 14%, rgba(251, 191, 36, 0.11), transparent 40%);
    --card: rgba(18, 32, 25, 0.9);
    --card-solid: #122019;
    --card-border: rgba(134, 239, 172, 0.16);
    --surface: rgba(27, 46, 36, 0.85);
    --text: #ecfdf5;
    --muted: #93b5a4;
    --accent: #34d399;
    --accent-2: #fbbf24;
    --danger: #f87171;
    --shadow: 0 12px 30px rgba(0, 0, 0, 0.45);
  }

  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: var(--bg);
    background-image: var(--bg-accent);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    overflow: hidden;
  }

  .wall-shell {
    display: flex;
    flex-direction: column;
    height: 100vh;
    width: 100vw;
    padding: 16px 20px 18px;
    gap: 14px;
  }

  /* Top Command & Voice Bar */
  .topbar {
    display: grid;
    grid-template-columns: auto 1fr auto;
    align-items: center;
    gap: 16px;
    background: var(--card);
    border: 1px solid var(--card-border);
    border-radius: var(--radius);
    padding: 10px 18px;
    box-shadow: var(--shadow);
    flex-shrink: 0;
  }

  .brand-clock {
    display: flex;
    align-items: baseline;
    gap: 14px;
    min-width: 240px;
  }
  .clock-big {
    font-size: 2rem;
    font-weight: 800;
    letter-spacing: -0.03em;
    font-variant-numeric: tabular-nums;
  }
  .date-stack {
    display: flex;
    flex-direction: column;
    line-height: 1.18;
  }
  .board-title {
    font-size: 0.95rem;
    font-weight: 700;
    color: var(--accent);
  }
  .date-text {
    font-size: 0.86rem;
    color: var(--muted);
    text-transform: capitalize;
  }

  /* Always-on Hey Eva Voice Dock */
  .eva-dock {
    display: flex;
    align-items: center;
    gap: 12px;
    background: var(--surface);
    border: 1px solid var(--card-border);
    border-radius: 999px;
    padding: 6px 10px 6px 8px;
    min-width: 280px;
    max-width: 720px;
    width: 100%;
    justify-self: center;
  }
  .eva-orb-btn {
    width: 44px;
    height: 44px;
    border-radius: 50%;
    border: none;
    cursor: pointer;
    flex-shrink: 0;
    background: radial-gradient(circle at 30% 30%, #7dd3fc, #2563eb 65%, #1e1b4b);
    box-shadow: 0 0 0 0 rgba(56, 189, 248, 0.55);
    color: #fff;
    font-size: 1.15rem;
    display: flex;
    align-items: center;
    justify-content: center;
    transition: transform 0.16s ease;
  }
  .eva-orb-btn:active { transform: scale(0.94); }
  .eva-orb-btn.listening {
    animation: evaPulse 2.2s infinite;
  }
  .eva-orb-btn.active {
    background: radial-gradient(circle at 30% 30%, #6ee7b7, #059669 65%, #064e3b);
    animation: evaPulseFast 1.1s infinite;
  }
  @keyframes evaPulse {
    0% { box-shadow: 0 0 0 0 rgba(56, 189, 248, 0.55); }
    70% { box-shadow: 0 0 0 12px rgba(56, 189, 248, 0); }
    100% { box-shadow: 0 0 0 0 rgba(56, 189, 248, 0); }
  }
  @keyframes evaPulseFast {
    0% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.7); }
    70% { box-shadow: 0 0 0 14px rgba(52, 211, 153, 0); }
    100% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0); }
  }
  .eva-dock-main {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
  }
  .eva-status-line {
    font-size: 0.78rem;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .eva-quick-input {
    width: 100%;
    border: none;
    outline: none;
    background: transparent;
    color: var(--text);
    font-size: 0.96rem;
    padding: 2px 0;
  }
  .eva-quick-input::placeholder { color: var(--muted); opacity: 0.85; }
  .dock-chip-btn {
    border: 1px solid var(--card-border);
    background: var(--card);
    color: var(--text);
    border-radius: 999px;
    padding: 7px 12px;
    font-size: 0.8rem;
    font-weight: 600;
    cursor: pointer;
    white-space: nowrap;
  }
  .dock-chip-btn.on {
    border-color: var(--accent);
    color: var(--accent);
  }

  .top-actions {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .btn {
    border: 1px solid var(--card-border);
    background: var(--surface);
    color: var(--text);
    border-radius: 12px;
    padding: 10px 14px;
    font-size: 0.88rem;
    font-weight: 600;
    cursor: pointer;
    text-decoration: none;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    white-space: nowrap;
  }
  .btn-primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #04111f;
  }
  body[data-theme="skylight-light"] .btn-primary,
  body[data-theme="warm-linen"] .btn-primary { color: #ffffff; }
  .btn-sm { padding: 6px 10px; font-size: 0.8rem; border-radius: 10px; }

  /* Floating Eva Answer Banner */
  .eva-reply-banner {
    display: none;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    background: var(--card);
    border: 1px solid var(--accent);
    border-radius: 16px;
    padding: 12px 18px;
    box-shadow: var(--shadow);
    flex-shrink: 0;
  }
  .eva-reply-banner.show { display: flex; }
  .eva-reply-text {
    font-size: 1rem;
    line-height: 1.4;
    color: var(--text);
    flex: 1;
  }

  /* Live Autonomous Work Progress Panel */
  .eva-live-work {
    display: none;
    flex-direction: column;
    gap: 8px;
    background: var(--card);
    border: 1px solid rgba(56, 189, 248, 0.55);
    border-radius: 16px;
    padding: 12px 16px;
    box-shadow: var(--shadow);
    flex-shrink: 0;
  }
  .eva-live-work.show { display: flex; }
  .eva-live-work-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .eva-live-work-title {
    display: flex;
    align-items: center;
    gap: 9px;
    font-weight: 700;
    font-size: 0.96rem;
    color: var(--text);
  }
  .eva-work-pulse {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: #38bdf8;
    box-shadow: 0 0 0 0 rgba(56, 189, 248, 0.7);
    animation: evaWorkPulse 1.4s infinite;
    flex-shrink: 0;
  }
  .eva-work-pulse.done { background: #10b981; animation: none; }
  .eva-work-pulse.failed { background: #f59e0b; animation: none; }
  @keyframes evaWorkPulse {
    0% { box-shadow: 0 0 0 0 rgba(56, 189, 248, 0.65); }
    70% { box-shadow: 0 0 0 9px rgba(56, 189, 248, 0); }
    100% { box-shadow: 0 0 0 0 rgba(56, 189, 248, 0); }
  }
  .eva-live-work-act {
    font-size: 0.86rem;
    color: #7dd3fc;
  }
  .eva-live-steps {
    display: flex;
    flex-direction: column;
    gap: 4px;
    max-height: 132px;
    overflow-y: auto;
    padding-right: 4px;
  }
  .eva-live-step {
    display: flex;
    align-items: baseline;
    gap: 8px;
    font-size: 0.83rem;
    color: var(--text);
    line-height: 1.3;
  }
  .eva-live-step .step-meta {
    color: var(--muted);
    font-size: 0.76rem;
    margin-left: auto;
    white-space: nowrap;
  }
  .eva-live-outcome {
    font-size: 0.88rem;
    color: var(--text);
    padding-top: 4px;
    border-top: 1px solid rgba(148, 163, 184, 0.22);
  }

  /* Main Board Layouts */
  .board-main {
    flex: 1;
    min-height: 0;
    display: grid;
    gap: 14px;
    overflow: hidden;
  }
  .board-main[data-layout="agenda-focus"] {
    grid-template-columns: minmax(0, 1.65fr) minmax(320px, 1fr);
  }
  .board-main[data-layout="burrow-grid"] {
    grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr) minmax(290px, 0.9fr);
  }
  .board-main[data-layout="compact-portrait"] {
    grid-template-columns: 1fr;
    overflow-y: auto;
  }
  @media (max-width: 980px) {
    .board-main[data-layout="agenda-focus"],
    .board-main[data-layout="burrow-grid"] {
      grid-template-columns: 1fr;
      overflow-y: auto;
    }
    .topbar { grid-template-columns: 1fr; }
    .brand-clock { justify-content: space-between; }
  }

  .column-stack {
    display: flex;
    flex-direction: column;
    gap: 14px;
    min-height: 0;
    overflow-y: auto;
    padding-right: 2px;
  }
  .column-stack::-webkit-scrollbar { width: 5px; }
  .column-stack::-webkit-scrollbar-thumb { background: var(--card-border); border-radius: 99px; }

  .widget-card {
    background: var(--card);
    border: 1px solid var(--card-border);
    border-radius: var(--radius);
    padding: 16px 18px;
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .widget-card.size-large {
    flex: 1 0 auto;
    min-height: 360px;
  }
  .widget-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .widget-title {
    font-size: 1.05rem;
    font-weight: 700;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .pill-row {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }
  .chip {
    border: 1px solid var(--card-border);
    background: var(--surface);
    color: var(--text);
    border-radius: 999px;
    padding: 5px 11px;
    font-size: 0.78rem;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .chip.active {
    border-color: var(--accent);
    background: rgba(56, 189, 248, 0.16);
    color: var(--accent);
  }
  .dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    display: inline-block;
  }

  /* Skylight Calendar Grid */
  .cal-grid {
    display: grid;
    gap: 10px;
    flex: 1;
    min-height: 260px;
  }
  .cal-grid.days-1 { grid-template-columns: 1fr; }
  .cal-grid.days-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .cal-grid.days-7 { grid-template-columns: repeat(7, minmax(0, 1fr)); }
  .cal-day {
    background: var(--surface);
    border: 1px solid var(--card-border);
    border-radius: 14px;
    padding: 10px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-height: 150px;
  }
  .cal-day.today {
    border-color: var(--accent);
    box-shadow: inset 0 0 0 1px var(--accent);
  }
  .cal-day-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    border-bottom: 1px solid var(--card-border);
    padding-bottom: 6px;
  }
  .cal-dow { font-size: 0.78rem; font-weight: 700; color: var(--muted); text-transform: uppercase; }
  .cal-num { font-size: 1.15rem; font-weight: 800; }
  .cal-day.today .cal-num { color: var(--accent); }
  .cal-event {
    border-left: 4px solid var(--accent);
    background: var(--card);
    border-radius: 10px;
    padding: 7px 9px;
    display: flex;
    flex-direction: column;
    gap: 2px;
    cursor: pointer;
  }
  .cal-event-title { font-size: 0.85rem; font-weight: 700; line-height: 1.25; }
  .cal-event-meta { font-size: 0.72rem; color: var(--muted); }
  .cal-empty { font-size: 0.76rem; color: var(--muted); opacity: 0.65; margin-top: 4px; }

  /* Lists (Groceries / Tasks) */
  .check-list {
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .check-row {
    display: flex;
    align-items: center;
    gap: 10px;
    background: var(--surface);
    border: 1px solid var(--card-border);
    border-radius: 12px;
    padding: 9px 12px;
    cursor: pointer;
  }
  .check-row.done { opacity: 0.52; text-decoration: line-through; }
  .check-box {
    width: 22px;
    height: 22px;
    border-radius: 7px;
    border: 2px solid var(--accent);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    font-size: 0.85rem;
    font-weight: 800;
  }
  .check-row.done .check-box {
    background: var(--accent-2);
    border-color: var(--accent-2);
    color: #04111f;
  }
  .check-label { flex: 1; font-size: 0.92rem; font-weight: 600; }
  .check-meta { font-size: 0.75rem; color: var(--muted); }

  .inline-form {
    display: flex;
    gap: 8px;
  }
  .input {
    flex: 1;
    min-width: 0;
    background: var(--surface);
    border: 1px solid var(--card-border);
    color: var(--text);
    border-radius: 11px;
    padding: 9px 12px;
    font-size: 0.9rem;
    outline: none;
  }
  .input:focus { border-color: var(--accent); }

  /* Note Box */
  .note-box {
    background: var(--surface);
    border-left: 4px solid var(--accent-2);
    border-radius: 12px;
    padding: 12px 14px;
    font-size: 0.98rem;
    line-height: 1.45;
  }

  /* Weather & Presence */
  .weather-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .weather-temp { font-size: 2.1rem; font-weight: 800; }
  .weather-cond { font-size: 0.9rem; color: var(--muted); text-transform: capitalize; }

  /* Timers */
  .timer-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    background: var(--surface);
    border: 1px solid var(--card-border);
    border-radius: 12px;
    padding: 10px 12px;
  }
  .timer-time {
    font-size: 1.35rem;
    font-weight: 800;
    font-variant-numeric: tabular-nums;
    color: var(--accent);
  }
  .timer-row.ringing {
    border-color: var(--danger);
    animation: evaPulseFast 0.9s infinite;
  }

  /* Home Assistant Tiles */
  .ha-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
    gap: 8px;
  }
  .ha-tile {
    border: 1px solid var(--card-border);
    background: var(--surface);
    color: var(--text);
    border-radius: 14px;
    padding: 11px 12px;
    text-align: left;
    cursor: pointer;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .ha-tile.is-on {
    border-color: var(--accent-2);
    background: rgba(52, 211, 153, 0.16);
  }
  .ha-tile-name { font-size: 0.85rem; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .ha-tile-state { font-size: 0.74rem; color: var(--muted); }

  /* Slide-over Customizer & Event Modals */
  .drawer-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(2, 6, 23, 0.68);
    display: none;
    justify-content: flex-end;
    z-index: 40;
  }
  .drawer-backdrop.open { display: flex; }
  .drawer-panel {
    width: min(520px, 95vw);
    height: 100%;
    background: var(--card-solid);
    border-left: 1px solid var(--card-border);
    padding: 22px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 18px;
  }
  .drawer-section {
    background: var(--surface);
    border: 1px solid var(--card-border);
    border-radius: 14px;
    padding: 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .drawer-section h3 {
    margin: 0;
    font-size: 0.95rem;
    color: var(--accent);
  }
  .widget-cfg-row {
    display: flex;
    align-items: center;
    gap: 8px;
    justify-content: space-between;
    padding: 6px 0;
    border-bottom: 1px solid var(--card-border);
  }
  .widget-cfg-row:last-child { border-bottom: none; }

  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(2, 6, 23, 0.72);
    display: none;
    align-items: center;
    justify-content: center;
    z-index: 50;
  }
  .modal-backdrop.open { display: flex; }
  .modal-card {
    width: min(460px, 92vw);
    background: var(--card-solid);
    border: 1px solid var(--card-border);
    border-radius: 20px;
    padding: 22px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    box-shadow: var(--shadow);
  }

  /* Calm Ambient Screensaver & Live Music Equalizer */
  .screensaver { position: fixed; inset: 0; background: radial-gradient(circle at 30% 25%, #0f172a, #020617 75%); color: #f8fafc; display: none; flex-direction: column; align-items: center; justify-content: center; gap: 14px; z-index: 60; cursor: pointer; }
  .screensaver.open { display: flex; }
  .ss-clock { font-size: clamp(4.5rem, 11vw, 8.5rem); font-weight: 800; letter-spacing: -0.04em; font-variant-numeric: tabular-nums; }
  .ss-date { font-size: 1.6rem; color: #94a3b8; text-transform: capitalize; }
  .ss-meta { font-size: 1.15rem; color: #38bdf8; }
  .ss-hint { margin-top: 24px; font-size: 0.9rem; color: #64748b; }
  .music-row { display: flex; align-items: center; gap: 12px; padding: 10px; border-radius: 14px; background: var(--chip-bg); border: 1px solid var(--card-border); }
  .music-art { width: 54px; height: 54px; border-radius: 12px; object-fit: cover; flex-shrink: 0; background: rgba(56,189,248,0.16); display: flex; align-items: center; justify-content: center; font-size: 1.5rem; }
  .eq-bars { display: inline-flex; align-items: flex-end; gap: 2px; height: 14px; margin-right: 6px; }
  .eq-bars i { width: 3px; background: var(--accent); border-radius: 2px; animation: eqb 0.75s ease-in-out infinite alternate; }
  .eq-bars i:nth-child(2) { animation-delay: 0.18s; } .eq-bars i:nth-child(3) { animation-delay: 0.34s; } .eq-bars i:nth-child(4) { animation-delay: 0.5s; }
  @keyframes eqb { 0% { height: 3px; } 100% { height: 14px; } }
  .eva-orb-btn.grooving { box-shadow: 0 0 22px rgba(244,114,182,0.65), 0 0 12px rgba(56,189,248,0.5); animation: orbGroove 1.05s ease-in-out infinite alternate; }
  @keyframes orbGroove { 0% { transform: scale(1); } 100% { transform: scale(1.07); } }
</style>
</head>
<body data-theme="midnight-glass">
<div class="wall-shell">
  <header class="topbar">
    <div class="brand-clock">
      <span class="clock-big" id="wall-clock">--:--</span>
      <div class="date-stack">
        <span class="board-title" id="board-title">Gezinsbord</span>
        <span class="date-text" id="wall-date">Laden…</span>
      </div>
    </div>

    <div class="eva-dock">
      <button type="button" class="eva-orb-btn" id="eva-orb-btn" title="Spreek met Eva">🎙️</button>
      <div class="eva-dock-main">
        <span class="eva-status-line" id="eva-voice-status">Zeg "Hé Eva" of tik op de microfoon</span>
        <input type="text" class="eva-quick-input" id="eva-quick-input" placeholder="Vraag Eva iets of pas het scherm aan… (Enter)" />
      </div>
      <button type="button" class="dock-chip-btn" id="wake-toggle-btn">👂 Hé Eva</button><span class="dock-chip-btn" id="eva-speaker-pill" hidden style="pointer-events:none;"></span>
    </div>

    <div class="top-actions">
      <a class="btn" id="btn-open-3d-stage" href="/?kiosk=1&stage=1">✨ 3D Eva</a>
      <button type="button" class="btn" id="btn-wall-reload" title="Herlaad wandscherm zonder opnieuw opstarten">🔄</button>
      <button type="button" class="btn" id="btn-screensaver" title="Ruststand">🌙</button>
      <button type="button" class="btn btn-primary" id="btn-customize">🎨 Aanpassen</button>
    </div>
  </header>

  <section class="eva-reply-banner" id="eva-reply-banner" aria-live="polite">
    <div class="eva-reply-text" id="eva-reply-text"></div>
    <button type="button" class="btn btn-sm" id="eva-reply-close">Sluit</button>
  </section>
  <section class="eva-live-work" id="eva-live-work" aria-live="polite">
    <div class="eva-live-work-head">
      <div class="eva-live-work-title">
        <span class="eva-work-pulse" id="eva-work-pulse"></span>
        <span id="eva-work-title">Eva is bezig…</span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        <span class="muted" id="eva-work-elapsed" style="font-size:0.82rem;"></span>
        <button type="button" class="btn btn-sm" id="eva-work-close">✕</button>
      </div>
    </div>
    <div class="eva-live-work-act" id="eva-work-activity"></div>
    <div class="eva-live-steps" id="eva-work-steps"></div>
    <div class="eva-live-outcome" id="eva-work-outcome" hidden></div>
  </section>
  <audio id="wall-rt-audio" autoplay playsinline hidden></audio>

  <main class="board-main" id="board-main" data-layout="agenda-focus"></main>
</div>

<!-- Touch Customizer Drawer -->
<div class="drawer-backdrop" id="drawer-backdrop">
  <aside class="drawer-panel">
    <div class="widget-head">
      <div class="widget-title">🎨 Wandscherm Aanpassen</div>
      <button type="button" class="btn btn-sm" id="drawer-close">Sluiten ✕</button>
    </div>
    <p style="margin:0;font-size:0.84rem;color:var(--muted);">
      Alle wijzigingen worden direct opgeslagen. Je kunt dit ook met spraak via Eva doen (bijv. <em>"Eva, schakel naar Skylight Licht"</em>).
    </p>

    <div class="drawer-section">
      <h3>Titel, Thema &amp; Indeling</h3>
      <input type="text" class="input" id="cfg-title" placeholder="Titel van het wandscherm" />
      <div class="pill-row" id="cfg-themes"></div>
      <div class="pill-row" id="cfg-layouts"></div>
      <div class="pill-row"><label style="font-size:0.84rem;display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" id="cfg-default-kiosk" /> Open Wandscherm standaard op <code>/?kiosk=1</code> (UC-Display21)</label></div>
      <div class="pill-row" style="justify-content:space-between;"><span style="font-size:0.84rem;color:var(--muted);">Ruststand na inactiviteit</span><select class="input" id="cfg-screensaver" style="max-width:150px;"><option value="0">Uit</option><option value="5">5 minuten</option><option value="15">15 minuten</option><option value="30">30 minuten</option><option value="60">60 minuten</option></select></div>
    </div>
    <div class="drawer-section"><h3>Widgets (aan/uit, kolom &amp; volgorde)</h3><div id="cfg-widgets"></div></div>
    <div class="drawer-section">
      <h3>Gezinsleden &amp; Agendakleuren</h3>
      <div id="cfg-members"></div>
      <div class="inline-form"><input type="text" class="input" id="new-member-name" placeholder="Naam (bijv. Gezin)" /><input type="color" id="new-member-color" value="#38BDF8" style="width:44px;height:40px;border:none;border-radius:10px;background:transparent;cursor:pointer;" /><button type="button" class="btn btn-primary btn-sm" id="add-member-btn">+</button></div>
    </div>
    <div class="drawer-section" id="native-apk-section" style="display:none;"><h3>UniFi Connect Display APK</h3><div id="native-apk-meta" style="font-size:0.82rem;color:var(--muted);"></div><button type="button" class="btn" id="native-open-setup">🖥️ Eva-server &amp; Netwerk kiezen</button></div>

    <div class="drawer-section" id="wall-voice-section">
      <h3>🎙️ Eva-stem &amp; Taal</h3>
      <div id="wall-live-trial" hidden>
        <p>Start één gesprek met Eva. Na afloop werkt “Hé Eva” weer met ChatGPT.</p>
        <div class="inline-form">
          <button type="button" class="btn btn-sm" id="wall-start-chat">ChatGPT Realtime</button>
          <button type="button" class="btn btn-sm" id="wall-start-live">Gemini Live · eigen proef</button>
        </div>
        <p>Alleen voor de volwassen ontwikkelaar. Bij Gemini gaat dit gesprek naar Google.</p>
      </div>
      <div class="inline-form">
        <select class="input" id="wall-lang-sel" style="max-width:140px;"><option value="nl-NL">🇳🇱 NL</option><option value="en-US">🇺🇸 EN</option><option value="de-DE">🇩🇪 DE</option><option value="fr-FR">🇫🇷 FR</option><option value="es-ES">🇪🇸 ES</option></select>
        <select class="input" id="wall-voice-sel" style="flex:1;"></select>
        <button type="button" class="btn btn-sm" id="wall-voice-test-btn">🔊 Test stem</button>
        <button type="button" class="btn btn-sm" id="wall-voice-save-btn">💾 Bewaar</button>
      </div>
      <div id="wall-voice-msg" style="font-size:0.8rem;color:var(--muted);"></div>
    </div>

    <div class="drawer-section" id="wall-system-section">
      <h3>Systeem &amp; Services</h3>
      <div id="sys-status-line" style="font-size:0.82rem;color:var(--muted);">Versie en service-status laden…</div>
      <div id="sys-reality-badges" class="pill-row" style="margin:6px 0 8px 0;"></div>
      <div class="pill-row">
        <button type="button" class="btn btn-sm" id="sys-reload-page-btn">🔄 Scherm herladen</button>
        <button type="button" class="btn btn-sm" id="sys-restart-services-btn">🛠️ Services herstarten</button>
        <button type="button" class="btn btn-sm" id="sys-update-btn">⬆️ Bijwerken</button>
      </div>
    </div>

    <button type="button" class="btn btn-primary" id="cfg-save-btn">💾 Wijzigingen bewaren</button>
  </aside>
</div>

<!-- Quick Add Event & Active-Screen Encrypted Kluis Modals -->
<div class="modal-backdrop" id="event-modal"><div class="modal-card">
  <div class="widget-head"><div class="widget-title">📅 Nieuwe afspraak</div><button type="button" class="btn btn-sm" id="event-modal-close">✕</button></div>
  <input type="text" class="input" id="evt-title" placeholder="Titel (bijv. Zwemles, Eten met vrienden)" />
  <div class="inline-form"><input type="date" class="input" id="evt-date" /><select class="input" id="evt-member"></select></div>
  <div class="inline-form"><input type="time" class="input" id="evt-start" placeholder="Start" /><input type="time" class="input" id="evt-end" placeholder="Einde" /></div>
  <input type="text" class="input" id="evt-note" placeholder="Optionele notitie of locatie" />
  <div class="inline-form" style="justify-content:flex-end;"><button type="button" class="btn" id="event-modal-cancel">Annuleren</button><button type="button" class="btn btn-primary" id="event-modal-save">Toevoegen</button></div>
</div></div>
<div class="modal-backdrop" id="vault-modal"><div class="modal-card">
  <div class="widget-head"><div class="widget-title" id="vlt-modal-title">🔐 Veilig Koppelen in Kluis</div><button type="button" class="btn btn-sm" id="vault-modal-close">✕</button></div>
  <p id="vlt-modal-instr" style="margin:0 0 10px;font-size:0.86rem;color:var(--muted);line-height:1.45;"></p>
  <div id="vlt-modal-fields"></div>
  <div id="vlt-modal-msg" style="font-size:0.84rem;min-height:1.1rem;margin:6px 0;"></div>
  <div class="inline-form" style="justify-content:flex-end;"><button type="button" class="btn" id="vault-modal-cancel">Later</button><button type="button" class="btn btn-primary" id="vault-modal-save">🔐 Versleutel &amp; Koppel</button></div>
</div></div>

<!-- Ambient Screensaver -->
<div class="screensaver" id="screensaver">
  <div class="ss-clock" id="ss-clock">--:--</div>
  <div class="ss-date" id="ss-date"></div>
  <div class="ss-meta" id="ss-meta"></div>
  <div class="ss-hint">Tik op het scherm of zeg "Hé Eva" om te wekken</div>
</div>

<!-- Seamless 3D Eva Overlay (keeps active ChatGPT Live WebRTC call 100% alive when switching!) -->
<div id="stage-live-overlay" style="position:fixed;inset:0;z-index:75;background:#050914;display:none;flex-direction:column;">
  <button type="button" class="btn btn-primary" id="stage-live-back" style="position:fixed;top:14px;right:14px;z-index:76;box-shadow:0 8px 24px rgba(0,0,0,0.45);">📅 Terug naar Wandscherm (Live actief)</button>
  <iframe id="stage-live-iframe" title="3D Eva Live" style="border:0;width:100%;height:100%;flex:1;background:#050914;"></iframe>
</div>

<script>
(() => {
  'use strict';

  const THEMES = [{ id: 'midnight-glass', label: 'Middernacht Glas' }, { id: 'skylight-light', label: 'Skylight Licht' }, { id: 'warm-linen', label: 'Warm Linnen' }, { id: 'forest-burrow', label: 'Burrow Bos' }];
  const LAYOUTS = [{ id: 'agenda-focus', label: 'Skylight Agenda' }, { id: 'burrow-grid', label: 'Burrow 3-Koloms' }, { id: 'compact-portrait', label: 'Portret (Verticaal)' }];
  const WIDGET_ICONS = { calendar: '📅', music: '🎵', weather_clock: '🌤️', notes: '📌', groceries: '🛒', tasks: '✅', timers: '⏱️', home_status: '🏠' };
  const activeBoardQuery = new URLSearchParams(window.location.search).get('bord') || '';
  let snapshot = null, draftConfig = null, selectedMemberFilter = 'all', localTimers = [], lastActivityMs = Date.now(), wakeEnabled = true;
  const isEmbeddedWall = new URLSearchParams(window.location.search).get('embedded') === '1';
  let wallSuspended = false, wakeCtx = null, wakeStream = null, wakeNodes = null, wakeSr = null, wallWebSpeechHealthy = false, wakeStarting = false, wakeGeneration = 0, wakeTriggerLock = false;
  let evaBusy = false, evaSpeaking = false, currentSpeechAudio = null, wallLiveSession = null, wallLiveOpening = false, wallLiveLastActivityMs = 0;
  let dismissedPendingVaultAt = '', activePendingVaultKey = '';
  let wallLiveIdleTimer = null, calendarFrom = '';
  const WALL_LIVE_INITIAL_LISTEN_MS = 20000;
  let captureMode = 'wake'; // 'wake' | 'command'
  let replyHideTimer = null;
  let initialServerBootId = null, autoReloadScheduled = false, proactivePrimed = false;
  const seenProactiveIds = new Set();
  const WALL_WAKE_RE = /\\b(?:h[eéè]y?|hoi|hallo|ok[eé]?)\\s+eva\\b[\\s,!.:?-]*(.*)$/i;
  const wallClientId = window.getEvaVoiceClientId ? window.getEvaVoiceClientId('display') : ('display_' + Math.random().toString(36).slice(2, 10));
  let voiceBridge = null;

  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function touchActivity() {
    lastActivityMs = Date.now();
    const ss = $('screensaver');
    if (ss && ss.classList.contains('open')) {
      ss.classList.remove('open');
    }
    if (wallLiveSession || isEmbeddedWall || window.evaNativeMic) return;
    if (wakeCtx && wakeCtx.state === 'suspended') {
      wakeCtx.resume().catch(() => {});
    } else if (wakeEnabled && !wakeCtx && !wakeStarting) {
      startWakeWordSentinel().catch(() => {});
    }
  }

  function updateClock() {
    const now = new Date();
    const hhmm = now.toLocaleTimeString('nl-NL', { hour: '2-digit', minute: '2-digit' });
    const dateLong = now.toLocaleDateString('nl-NL', { weekday: 'long', day: 'numeric', month: 'long' });
    $('wall-clock').textContent = hhmm;
    $('wall-date').textContent = dateLong;
    $('ss-clock').textContent = hhmm;
    $('ss-date').textContent = dateLong;
    const mins = snapshot?.config?.screensaver_after_minutes || 0;
    if (mins > 0 && !wallLiveOpening && !wallLiveSession && !evaSpeaking && !evaBusy && captureMode !== 'command' && !$('drawer-backdrop').classList.contains('open')) {
      if (Date.now() - lastActivityMs > mins * 60000) {
        $('screensaver').classList.add('open');
      }
    }
    tickTimers();
  }

  function reloadWallScreen() {
    try {
      const u = new URL(window.location.href);
      u.searchParams.set('_r', String(Date.now()));
      window.location.replace(u.toString());
    } catch (_e) {
      window.location.reload();
    }
  }

  async function waitForEvaOnlineAndReload(statusEl) {
    const startMs = Date.now();
    await new Promise((r) => setTimeout(r, 2200));
    while (Date.now() - startMs < 45000) {
      try {
        const res = await fetch('/internal/v1/appliance/ping?_t=' + Date.now(), { cache: 'no-store' });
        if (res.ok) {
          if (statusEl) statusEl.textContent = 'Eva is weer online — scherm ververst…';
          setTimeout(reloadWallScreen, 500);
          return;
        }
      } catch (_e) {}
      await new Promise((r) => setTimeout(r, 1500));
    }
    reloadWallScreen();
  }

  async function refreshSystemStatusInDrawer() {
    const line = $('sys-status-line');
    if (!line) return;
    line.textContent = 'Versie controleren…';
    try {
      const res = await fetch('/internal/v1/appliance/update/status', { credentials: 'same-origin', cache: 'no-store' });
      if (!res.ok) {
        line.textContent = 'Status niet beschikbaar (' + res.status + ').';
        return;
      }
      const d = await res.json();
      const cur = d.current_commit || 'onbekend';
      if (d.update_available) {
        line.textContent = `Versie ${cur} · ${d.behind_count || 1} update(s) beschikbaar (${d.remote_commit || ''})`;
      } else {
        line.textContent = `Versie ${cur} · Eva is helemaal bijgewerkt`;
      }
    } catch (_e) {
      line.textContent = 'Kon versie niet ophalen.';
    }
    const badges = $('sys-reality-badges');
    if (badges) {
      try {
        const rr = await fetch('/internal/v1/appliance/reality-check', { credentials: 'same-origin', cache: 'no-store' });
        const rd = rr.ok ? await rr.json() : null;
        const gates = (rd && rd.gates) || {};
        const keys = Object.keys(gates);
        if (keys.length) {
          badges.innerHTML = keys.map((k) => {
            const g = gates[k] || {};
            const dot = g.ok ? '🟢' : '🔴';
            const title = escapeHtml((g.summary || '') + (g.issues && g.issues.length ? ' — ' + g.issues.join('; ') : ''));
            return `<span class="pill" title="${title}">${dot} ${escapeHtml(g.label || k)}</span>`;
          }).join('');
        }
      } catch (_e) {}
    }
  }

  async function triggerServiceRestart(force = false) {
    const line = $('sys-status-line');
    const btn = $('sys-restart-services-btn');
    if (btn) btn.disabled = true;
    if (line) line.textContent = 'Eva-services worden herstart…';
    try {
      const res = await fetch('/internal/v1/appliance/services/restart', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force: Boolean(force) })
      });
      const d = await res.json().catch(() => ({}));
      if (d && d.deferred_active_work && !force) {
        if (btn) btn.disabled = false;
        if (line) line.textContent = d.detail || 'Eva is bezig met een opdracht.';
        if (window.confirm((d.detail || 'Eva is nog bezig.') + '\\n\\nToch direct herstarten?')) {
          return triggerServiceRestart(true);
        }
        return;
      }
      if (!res.ok) {
        if (btn) btn.disabled = false;
        if (line) line.textContent = 'Herstart mislukt: ' + (d.detail || res.status);
        return;
      }
      if (line) line.textContent = d.detail || 'Services worden herstart — even geduld…';
      showEvaReply('Eva-services worden herstart — het scherm ververst zodra Eva weer klaar is.');
      if (d.restarting) {
        await waitForEvaOnlineAndReload(line);
      } else {
        setTimeout(reloadWallScreen, 1200);
      }
    } catch (_e) {
      if (line) line.textContent = 'Herstart gestart — wacht tot Eva weer online is…';
      await waitForEvaOnlineAndReload(line);
    }
  }

  async function triggerApplianceUpdate(force = false) {
    const line = $('sys-status-line');
    const btn = $('sys-update-btn');
    if (btn) btn.disabled = true;
    if (line) line.textContent = 'Eva bijwerken & herstarten…';
    try {
      const res = await fetch('/internal/v1/appliance/update/apply', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force: Boolean(force) })
      });
      const d = await res.json().catch(() => ({}));
      if (d && d.deferred_active_work && !force) {
        if (btn) btn.disabled = false;
        if (line) line.textContent = d.detail || 'Eva is bezig met een opdracht.';
        if (window.confirm((d.detail || 'Eva is nog bezig.') + '\\n\\nToch direct bijwerken?')) {
          return triggerApplianceUpdate(true);
        }
        return;
      }
      if (!res.ok) {
        if (btn) btn.disabled = false;
        if (line) line.textContent = 'Update mislukt: ' + (d.detail || res.status);
        return;
      }
      if (line) line.textContent = d.detail || 'Update geïnstalleerd — herstarten…';
      showEvaReply(d.detail || 'Eva wordt bijgewerkt en ververst daarna automatisch.');
      if (d.restarting) {
        await waitForEvaOnlineAndReload(line);
      } else {
        setTimeout(reloadWallScreen, 1200);
      }
    } catch (_e) {
      if (line) line.textContent = 'Update bezig — wacht tot Eva weer online is…';
      await waitForEvaOnlineAndReload(line);
    }
  }
  function wallCanReload() {
    return !evaBusy && !evaSpeaking && !wallLiveOpening && !wallLiveSession && !wakeTriggerLock
      && captureMode !== 'command' && !$('drawer-backdrop').classList.contains('open')
      && !$('eva-quick-input').value.trim();
  }

  let passiveSnapshotPending = false, snapshotRequest = 0, lastApplied = 0;
  async function fetchSnapshot(silent = false, passive = false) {
    if (passive && passiveSnapshotPending) return;
    if (passive) passiveSnapshotPending = true;
    try {
      const request = ++snapshotRequest;
      const from = calendarFrom, query = new URLSearchParams(), revision = window.evaWallViews?.revision();
      if (activeBoardQuery) query.set('bord', activeBoardQuery);
      if (from) query.set('from', from);
      const snapQs = query.toString() ? '?' + query : '';
      const res = await fetch('/internal/v1/appliance/wall-dashboard/snapshot' + snapQs, { credentials: 'same-origin', headers: window.evaNativeMic?.wakeHeaders() || wakeNodes?.wakeHeaders?.() });
      if (res.status === 401) {
        location.replace('/pair?kiosk=1');
        return;
      }
      if (!res.ok) return;
      const data = await res.json();
      if (from !== calendarFrom || request < lastApplied) return;
      lastApplied = request;
      if (data.server_boot_id) {
        if (!initialServerBootId) initialServerBootId = data.server_boot_id;
        else if (data.server_boot_id !== initialServerBootId && !autoReloadScheduled && wallCanReload()) {
          autoReloadScheduled = true;
          showEvaReply('Eva is bijgewerkt — wandscherm ververst automatisch…');
          setTimeout(() => {
            if (wallCanReload()) reloadWallScreen();
            else autoReloadScheduled = false;
          }, 2000);
        }
      }
      const pAlerts = Array.isArray(data.proactive_alerts) ? data.proactive_alerts : [];
      if (!proactivePrimed) {
        proactivePrimed = true;
        pAlerts.forEach((a) => { if (a && a.id && (Date.now() - Number(a.created_ms || 0)) > 12000) seenProactiveIds.add(a.id); });
      }
      for (const a of pAlerts) {
        if (!a || !a.id || seenProactiveIds.has(a.id) || !a.text) continue;
        // A regular notification can wait for the next snapshot. Never
        // replace a live answer halfway through the sentence.
        if (a.kind !== 'doorbell_alert' && wallLiveSession &&
            (evaSpeaking || wallLiveSession.userSpeaking || wallLiveSession.awaitingAssistantReply)) continue;
        seenProactiveIds.add(a.id); if (a.tier == null || a.tier >= 3 || a.kind === 'doorbell_alert') { showEvaReply(a.text); touchActivity(); }
        if (!evaBusy && !evaSpeaking && !wallLiveSession && !a.wait_until_greeted && (a.tier == null || a.tier >= 3)) speakShortReply(a.text).catch(() => {});
      }
      window.evaWallPrivate = !!data.guest_mode; if (window.evaWallPrivate) window.evaCloseDocument?.();
      window.evaWallViews?.observe(activeBoardQuery || data.active_board || 'gezin', data.guest_mode, revision);
      snapshot = data;
      renderAll();
      renderLiveWorkPanel(); if (typeof renderCalmProactiveCards === 'function') renderCalmProactiveCards();
    } catch (_err) {
      if (!silent) $('eva-voice-status').textContent = 'Verbinding even kwijt — automatisch opnieuw proberen…';
    } finally {
      if (passive) passiveSnapshotPending = false;
    }
  }
  function renderPendingVaultModal() {
    const pend = snapshot && snapshot.pending_connection;
    const modal = $('vault-modal');
    if (!pend || !pend.service_id) { activePendingVaultKey = ''; modal.classList.remove('open'); return; }
    const fNames = (pend.flow_fields || []).map((f) => f.name).join(',');
    const pKey = `${pend.service_id}:${pend.request_id || pend.requested_at || ''}:${pend.ha_flow_id || ''}:${pend.button_only ? '1' : '0'}:${fNames}:${pend.instructions_nl || ''}`;
    if (dismissedPendingVaultAt === pKey) return;
    if (activePendingVaultKey === pKey && modal.classList.contains('open')) return;
    activePendingVaultKey = pKey; modal.dataset.request = pend.request_id || '';
    $('vlt-modal-title').textContent = `🔐 ${pend.title || pend.service_id}`;
    $('vlt-modal-instr').textContent = pend.instructions_nl || 'Vul de gegevens veilig versleuteld in (buiten het taalmodel om).';
    $('vlt-modal-msg').textContent = '';
    const box = $('vlt-modal-fields');
    if (pend.service_kind === 'ha_config_flow') {
      $('vault-modal-save').textContent = pend.button_only ? (pend.button_label_nl || '🔘 Bevestig & Koppel nu') : '🔐 Koppel nu';
      box.innerHTML = pend.button_only ? '' : (pend.flow_fields || []).map((f) => f.input_type === 'boolean'
        ? `<label style="display:flex;align-items:center;gap:8px;margin-bottom:8px;font-size:0.86rem;"><input type="checkbox" data-wall-flow="${escapeHtml(f.name)}" ${f.default ? 'checked' : ''} /> ${escapeHtml(f.label_nl)}</label>`
        : ((f.input_type === 'select' && Array.isArray(f.options) && f.options.length)
            ? `<select class="input" data-wall-flow="${escapeHtml(f.name)}" style="margin-bottom:8px;">${f.options.map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join('')}</select>`
            : `<input class="input" type="${f.input_type === 'password' ? 'password' : (f.input_type === 'number' ? 'number' : 'text')}" data-wall-flow="${escapeHtml(f.name)}" value="${escapeHtml(f.default ?? '')}" placeholder="${escapeHtml(f.label_nl)}" autocomplete="off" style="margin-bottom:8px;" />`)).join('');
    } else {
      $('vault-modal-save').textContent = '🔐 Versleutel & Koppel';
      box.innerHTML = `<input class="input" id="wall-vlt-url" type="text" value="${escapeHtml(pend.default_url || '')}" placeholder="Adres / URL (https://...)" style="margin-bottom:8px;" /><input class="input" id="wall-vlt-user" type="text" placeholder="Gebruikersnaam / e-mail (optioneel)" autocomplete="off" style="margin-bottom:8px;" /><input class="input" id="wall-vlt-sec" type="password" placeholder="Wachtwoord / API-sleutel / code" autocomplete="new-password" />`;
    }
    modal.classList.add('open');
  }

  function renderAll() {
    if (!snapshot) return;
    const cfg = snapshot.config || {};
    document.documentElement.lang = String(snapshot.language || 'nl-NL').split('-')[0] || 'nl';
    if ($('wall-lang-sel') && snapshot.language) $('wall-lang-sel').value = snapshot.language;
    renderPendingVaultModal();
    document.body.setAttribute('data-theme', cfg.theme || 'midnight-glass');
    $('board-title').textContent = cfg.title || 'Gezinsbord';
    const mps = snapshot.home_assistant?.media_players || [];
    const anyPlaying = mps.some((p) => p.state === 'playing');
    $('eva-orb-btn').classList.toggle('grooving', anyPlaying && !evaBusy && !wallLiveSession);
    let bTabs = $('board-tabs');
    if ((snapshot.boards || []).length > 1) {
      if (!bTabs) { bTabs = document.createElement('div'); bTabs.id = 'board-tabs'; bTabs.className = 'pill-row'; $('board-title').parentElement.appendChild(bTabs); }
      bTabs.innerHTML = snapshot.boards.map((b) => `<a class="chip${b.slug === snapshot.active_board ? ' active' : ''}" href="/wand?bord=${encodeURIComponent(b.slug)}" style="text-decoration:none;">${escapeHtml(b.title)}</a>`).join('');
    } else if (bTabs) { bTabs.innerHTML = ''; }
    const main = $('board-main');
    main.setAttribute('data-layout', cfg.layout || 'agenda-focus');
    const w = snapshot.weather || {};
    const tempTxt = w.available && w.temperature != null ? `${w.temperature}${w.temperature_unit || '°C'} · ${w.condition || ''}` : '';
    const nextEv = (snapshot.events || []).find((e) => e.date >= (snapshot.today || ''));
    const nextTxt = nextEv ? `Volgende: ${nextEv.start_time ? nextEv.start_time + ' ' : ''}${nextEv.title}` : '';
    $('ss-meta').textContent = [tempTxt, nextTxt].filter(Boolean).join('   ·   ');
    const widgets = (cfg.widgets || []).filter((wItem) => wItem.enabled && (wItem.type !== 'music' || mps.length > 0 || snapshot.active_board === 'muziek'));
    const layout = cfg.layout || 'agenda-focus';
    main.innerHTML = '';

    if (layout === 'compact-portrait') {
      const col = document.createElement('div');
      col.className = 'column-stack';
      widgets.forEach((wItem) => col.appendChild(renderWidget(wItem)));
      main.appendChild(col);
    } else if (layout === 'burrow-grid') {
      const c1 = document.createElement('div');
      const c2 = document.createElement('div');
      const c3 = document.createElement('div');
      c1.className = c2.className = c3.className = 'column-stack';
      widgets.forEach((wItem, idx) => {
        const el = renderWidget(wItem);
        if (wItem.type === 'calendar') c1.appendChild(el);
        else if (wItem.type === 'groceries' || wItem.type === 'tasks' || wItem.type === 'notes') c2.appendChild(el);
        else if (idx % 2 === 0) c3.appendChild(el);
        else c3.appendChild(el);
      });
      main.appendChild(c1);
      main.appendChild(c2);
      main.appendChild(c3);
    } else {
      const left = document.createElement('div');
      const right = document.createElement('div');
      left.className = right.className = 'column-stack';
      widgets.forEach((wItem) => {
        const el = renderWidget(wItem);
        if (wItem.column === 'left') left.appendChild(el);
        else right.appendChild(el);
      });
      if (!left.children.length && right.children.length) {
        left.appendChild(right.firstChild);
      }
      main.appendChild(left);
      main.appendChild(right);
    }
  }

  function renderWidget(wItem) {
    const card = document.createElement('section');
    card.className = 'widget-card' + (wItem.size === 'large' ? ' size-large' : '');
    card.dataset.widgetType = wItem.type;
    const icon = WIDGET_ICONS[wItem.type] || '✨';
    if (wItem.type === 'calendar') renderCalendarWidget(card, wItem, icon);
    else if (wItem.type === 'music') renderMusicWidget(card, wItem, icon);
    else if (wItem.type === 'weather_clock') renderWeatherWidget(card, wItem, icon);
    else if (wItem.type === 'notes') renderNotesWidget(card, wItem, icon);
    else if (wItem.type === 'groceries') renderGroceriesWidget(card, wItem, icon);
    else if (wItem.type === 'tasks') renderTasksWidget(card, wItem, icon);
    else if (wItem.type === 'timers') renderTimersWidget(card, wItem, icon);
    else if (wItem.type === 'home_status') renderHomeStatusWidget(card, wItem, icon);
    if (!snapshot.guest_mode && (wItem.presentation || wItem.presentation_id)) window.evaWallViews?.applyPresentation?.(card, wItem, activeBoardQuery || snapshot.active_board || 'gezin');
    return card;
  }

  function formatIsoDate(dt) {
    const y = dt.getFullYear();
    const m = String(dt.getMonth() + 1).padStart(2, '0');
    const d = String(dt.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }

  function refreshCalendar() {
    const item = snapshot.config.widgets.find(w => w.type === 'calendar' && w.enabled);
    if (item) document.querySelector('[data-widget-type="calendar"]')?.replaceWith(renderWidget(item));
  }
  function renderCalendarWidget(card, wItem, icon) {
    const cfg = snapshot.config || {};
    const board = activeBoardQuery || snapshot.active_board || 'gezin', views = window.evaWallViews;
    const local = views?.current(board), view = local?.view || cfg.calendar_view || 'week';
    const members = cfg.members || [], allEvents = snapshot.events || [];
    const filteredEvents = selectedMemberFilter === 'all' ? allEvents : allEvents.filter(e => e.member_id === selectedMemberFilter);
    const head = document.createElement('div'), controls = document.createElement('div');
    head.className = 'widget-head'; controls.className = 'pill-row';
    head.innerHTML = `<div class="widget-title">${icon} ${escapeHtml(wItem.title)}</div>`;
    for (const [id,label] of Object.entries({day:'Dag','3day':'3 Dagen',week:'Week',agenda:'Lijst'})) {
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'chip' + (view === id ? ' active' : '');
      b.textContent = label;
      b.onclick = () => views ? views.choose(board, id, refreshCalendar) : savePartialConfig({calendar_view:id});
      controls.appendChild(b);
    }
    if (local?.unsaved) views.hint(controls);
    const addBtn = document.createElement('button');
    addBtn.type = 'button'; addBtn.className = 'btn btn-primary btn-sm';
    addBtn.textContent = '+ Afspraak'; addBtn.onclick = openEventModal;
    controls.appendChild(addBtn); head.appendChild(controls); card.appendChild(head);

    // Member color filter row (Skylight style)
    const memberRow = document.createElement('div');
    memberRow.className = 'pill-row';
    const allChip = document.createElement('button');
    allChip.type = 'button'; allChip.textContent = 'Alle';
    allChip.className = 'chip' + (selectedMemberFilter === 'all' ? ' active' : '');
    allChip.onclick = () => { selectedMemberFilter = 'all'; refreshCalendar(); };
    memberRow.appendChild(allChip);
    members.forEach((m) => {
      const c = document.createElement('button');
      c.type = 'button'; c.className = 'chip' + (selectedMemberFilter === m.id ? ' active' : '');
      c.innerHTML = `<span class="dot" style="background:${escapeHtml(m.color)}"></span>${escapeHtml(m.name)}`;
      c.onclick = () => { selectedMemberFilter = m.id; refreshCalendar(); };
      memberRow.appendChild(c);
    });
    const choose = document.createElement('input'), reset = document.createElement('button');
    choose.type = 'date'; choose.className = reset.className = 'chip'; choose.setAttribute('aria-label','Ga naar datum');
    choose.value = snapshot.calendar_from || snapshot.today;
    choose.onchange = () => { calendarFrom = choose.value; fetchSnapshot(); };
    reset.textContent = 'Vandaag'; reset.onclick = () => { calendarFrom = ''; fetchSnapshot(); };
    memberRow.append(choose,reset); card.appendChild(memberRow);

    if (view === 'agenda') {
      const list = document.createElement('div');
      list.className = 'check-list';
      const upcoming = filteredEvents.filter(e => e.date >= choose.value || e.end_exclusive > choose.value);
      if (!upcoming.length) {
        list.innerHTML = '<div class="cal-empty">Nog geen afspraken voor de komende dagen. Tik op "+ Afspraak" of vraag het aan Eva!</div>';
      } else {
        upcoming.forEach((ev) => list.appendChild(buildEventCard(ev, true)));
      }
      card.appendChild(list);
      return;
    }

    const numDays = view === 'day' ? 1 : (view === '3day' ? 3 : 7);
    const grid = document.createElement('div');
    grid.className = `cal-grid days-${numDays}`;
    const todayDt = new Date(choose.value + 'T12:00:00'), todayIso = snapshot.today;

    for (let i = 0; i < numDays; i++) {
      const d = new Date(todayDt.getTime() + i * 86400000);
      const iso = formatIsoDate(d);
      const col = document.createElement('div');
      col.className = 'cal-day' + (iso === todayIso ? ' today' : '');
      const dow = d.toLocaleDateString('nl-NL', { weekday: 'short' });
      col.innerHTML = `<div class="cal-day-head"><span class="cal-dow">${escapeHtml(dow)}</span><span class="cal-num">${d.getDate()}</span></div>`;
      const dayEvents = filteredEvents.filter((e) => e.date === iso || (e.date < iso && iso < e.end_exclusive));
      if (!dayEvents.length) {
        const empty = document.createElement('div');
        empty.className = 'cal-empty';
        empty.textContent = 'Vrij';
        col.appendChild(empty);
      } else {
        dayEvents.forEach((ev) => col.appendChild(buildEventCard(ev, false)));
      }
      grid.appendChild(col);
    }
    card.appendChild(grid);
  }

  function buildEventCard(ev, showDate) {
    const el = document.createElement('div');
    el.className = 'cal-event';
    el.style.borderLeftColor = ev.color || '#38BDF8';
    const timeStr = ev.all_day ? 'Hele dag' : [ev.start_time, ev.end_time].filter(Boolean).join('–'), metaParts = [];
    if (showDate) metaParts.push(window.evaCalendarSpan(ev));
    if (timeStr) metaParts.push(timeStr);
    if (ev.member_name) metaParts.push(ev.member_name);
    el.innerHTML = `<div class="cal-event-title">${escapeHtml(ev.title)}</div><div class="cal-event-meta">${escapeHtml(metaParts.join(' · '))}</div>`;
    if (ev.source === 'wall') {
      el.title = 'Tik om deze lokale afspraak te verwijderen';
      el.onclick = async () => {
        if (!confirm(`Afspraak "${ev.title}" verwijderen van het wandscherm?`)) return;
        await mutateEvent({ action: 'remove', id: ev.id });
      };
    }
    return el;
  }

  function renderWeatherWidget(card, wItem, icon) {
    const w = snapshot.weather || {};
    const pres = snapshot.home_assistant?.presence || [];
    card.innerHTML = `<div class="widget-head"><div class="widget-title">${icon} ${escapeHtml(wItem.title)}</div></div>`;
    if (w.available) {
      const row = document.createElement('div');
      row.className = 'weather-row';
      row.innerHTML = `
        <div>
          <div class="weather-temp">${escapeHtml(String(w.temperature ?? '--'))}${escapeHtml(w.temperature_unit || '°C')}</div>
          <div class="weather-cond">${escapeHtml(w.condition || '')}${w.humidity != null ? ' · Luchtvochtigheid ' + escapeHtml(String(w.humidity)) + '%' : ''}</div>
        </div>
        <div style="font-size:2.2rem;">⛅</div>`;
      card.appendChild(row);
    } else {
      const info = document.createElement('div');
      info.className = 'cal-empty';
      info.textContent = 'Koppel Home Assistant voor live buitentemperatuur en aanwezigheid.';
      card.appendChild(info);
    }
    if (pres.length) {
      const prow = document.createElement('div');
      prow.className = 'pill-row';
      pres.forEach((p) => {
        const home = String(p.state || '').toLowerCase() === 'home';
        const c = document.createElement('span');
        c.className = 'chip' + (home ? ' active' : '');
        c.textContent = `${home ? '🟢' : '⚪'} ${p.name}`;
        prow.appendChild(c);
      });
      card.appendChild(prow);
    }
  }

/* EVA_WALL_FAMILY_BOARD */

  function renderTasksWidget(card, wItem, icon) {
    const items = snapshot.family_board?.focus_items || [];
    card.innerHTML = `<div class="widget-head"><div class="widget-title">${icon} ${escapeHtml(wItem.title)} (${items.filter((x) => !x.done).length})</div></div>`;
    const list = document.createElement('div');
    list.className = 'check-list';
    if (!items.length) {
      list.innerHTML = '<div class="cal-empty">Geen openstaande taken.</div>';
    } else {
      items.slice(0, 10).forEach((item) => {
        const row = document.createElement('div');
        row.className = 'check-row' + (item.done ? ' done' : '');
        row.innerHTML = `<span class="check-box">${item.done ? '✓' : ''}</span><span class="check-label">${escapeHtml(item.label)}</span><span class="check-meta">${escapeHtml(item.for_whom || '')}</span>`;
        row.onclick = () => mutateFamilyBoard({ op: 'toggle_focus', id: item.id });
        list.appendChild(row);
      });
    }
    card.appendChild(list);

    const form = document.createElement('form');
    form.className = 'inline-form';
    form.innerHTML = `<input class="input" placeholder="Taak of klusje toevoegen…" /><button class="btn btn-primary btn-sm" type="submit">+</button>`;
    form.onsubmit = async (e) => {
      e.preventDefault();
      const inp = form.querySelector('input');
      const val = (inp.value || '').trim();
      if (!val) return;
      inp.value = '';
      await mutateFamilyBoard({ kind: 'focus', text: val, for_whom: 'Gezin' });
    };
    card.appendChild(form);
  }

  function renderTimersWidget(card, wItem, icon) {
    card.innerHTML = `<div class="widget-head"><div class="widget-title">${icon} ${escapeHtml(wItem.title)}</div></div>`;
    const presets = document.createElement('div');
    presets.className = 'pill-row';
    [5, 10, 15, 30].forEach((m) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'chip';
      b.textContent = `+${m} min`;
      b.onclick = () => addLocalTimer(`Timer ${m} min`, m * 60);
      presets.appendChild(b);
    });
    card.appendChild(presets);

    const list = document.createElement('div');
    list.className = 'check-list';
    list.id = 'timers-live-list';
    card.appendChild(list);
    renderTimersListInto(list);
  }

  function addLocalTimer(label, seconds) {
    localTimers.push({
      id: 'tm_' + Date.now() + '_' + Math.floor(Math.random() * 1000),
      label,
      endsAt: Date.now() + seconds * 1000,
      ringing: false
    });
    tickTimers();
  }

  function playGentleChime() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      [523.25, 659.25, 783.99].forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(0.08, ctx.currentTime + idx * 0.16);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + idx * 0.16 + 0.45);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(ctx.currentTime + idx * 0.16);
        osc.stop(ctx.currentTime + idx * 0.16 + 0.48);
      });
    } catch (_e) {}
  }

  function renderTimersListInto(container) {
    if (!container) return;
    const haTimers = snapshot?.home_assistant?.timers || [];
    container.innerHTML = '';
    if (!localTimers.length && !haTimers.length) {
      container.innerHTML = '<div class="cal-empty">Tik op een snelknop om een kook- of gezinstimer te starten.</div>';
      return;
    }
    localTimers.forEach((tm) => {
      const remSec = Math.max(0, Math.ceil((tm.endsAt - Date.now()) / 1000));
      if (remSec === 0 && !tm.ringing) {
        tm.ringing = true;
        playGentleChime();
      }
      const mm = String(Math.floor(remSec / 60)).padStart(2, '0');
      const ss = String(remSec % 60).padStart(2, '0');
      const row = document.createElement('div');
      row.className = 'timer-row' + (tm.ringing ? ' ringing' : '');
      row.innerHTML = `<div><strong>${escapeHtml(tm.label)}</strong><div class="check-meta">${tm.ringing ? 'Klaar!' : 'Loopt'}</div></div><span class="timer-time">${mm}:${ss}</span>`;
      const stopBtn = document.createElement('button');
      stopBtn.type = 'button';
      stopBtn.className = 'btn btn-sm';
      stopBtn.textContent = '✕';
      stopBtn.onclick = () => {
        localTimers = localTimers.filter((x) => x.id !== tm.id);
        renderTimersListInto(container);
      };
      row.appendChild(stopBtn);
      container.appendChild(row);
    });
    haTimers.forEach((ht) => {
      const row = document.createElement('div');
      row.className = 'timer-row';
      row.innerHTML = `<div><strong>${escapeHtml(ht.label)}</strong><div class="check-meta">Home Assistant · ${escapeHtml(ht.state)}</div></div><span class="timer-time">${escapeHtml(ht.remaining || 'actief')}</span>`;
      container.appendChild(row);
    });
  }

  function tickTimers() {
    const list = $('timers-live-list');
    if (list) renderTimersListInto(list);
  }

  /* EVA_WALL_LIGHT_ROOMS */

  function renderMusicWidget(card, wItem, icon) {
    const mps = snapshot.home_assistant?.media_players || [];
    card.innerHTML = `<div class="widget-head"><div class="widget-title">${icon} ${escapeHtml(wItem.title || 'Nu speelt')}</div></div>`;
    if (!mps.length) { card.innerHTML += '<div class="cal-empty">Er speelt op dit moment geen muziek in huis.</div>'; return; }
    mps.slice(0, 2).forEach((mp) => {
      const playing = mp.state === 'playing';
      const row = document.createElement('div'); row.className = 'music-row';
      const art = mp.art_url ? `<img class="music-art" src="${escapeHtml(mp.art_url)}" alt="" loading="lazy" />` : `<div class="music-art">🎵</div>`;
      const eq = playing ? `<span class="eq-bars"><i></i><i></i><i></i><i></i></span>` : '';
      const sub = [mp.artist, mp.album, mp.label].filter(Boolean).join(' · ');
      row.innerHTML = `${art}<div style="flex:1;min-width:0;"><div style="font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${eq}${escapeHtml(mp.title)}</div><div class="check-meta" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(sub)}</div></div><div class="pill-row"><button type="button" class="btn btn-sm" data-act="previous">⏮</button><button type="button" class="btn btn-primary btn-sm" data-act="play_pause">${playing ? '⏸' : '▶'}</button><button type="button" class="btn btn-sm" data-act="next">⏭</button></div>`;
      row.querySelectorAll('button[data-act]').forEach((b) => { b.onclick = async () => { b.disabled = true; try { const r = await fetch('/internal/v1/appliance/wall-dashboard/media-control', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ entity_id: mp.entity_id, action: b.dataset.act, board: activeBoardQuery || snapshot?.active_board || 'gezin' }) }); if (r.ok) await fetchSnapshot(); } finally { b.disabled = false; } }; });
      card.appendChild(row);
    });
  }

  async function savePartialConfig(patch) {
    const board = activeBoardQuery || (snapshot && snapshot.active_board) || 'gezin';
    const res = await fetch('/internal/v1/appliance/wall-dashboard/config', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ board }, patch)) });
    if (res.ok) return fetchSnapshot();
  }

  async function mutateEvent(payload) {
    const board = activeBoardQuery || (snapshot && snapshot.active_board) || 'gezin';
    const res = await fetch('/internal/v1/appliance/wall-dashboard/events', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ board }, payload)) });
    if (res.ok) return fetchSnapshot();
  }

  /* Customizer Drawer */
  function openDrawer() {
    if (!snapshot) return;
    draftConfig = JSON.parse(JSON.stringify(snapshot.config));
    delete draftConfig.calendar_view;
    $('cfg-title').value = draftConfig.title || 'Gezinsbord';
    $('cfg-default-kiosk').checked = !!draftConfig.wall_as_default_kiosk;
    $('cfg-screensaver').value = String(draftConfig.screensaver_after_minutes || 0);
    window.evaWallVoiceSettings?.(snapshot);
    renderDrawerDynamic();

    if (window.EvaDisplayNative && typeof window.EvaDisplayNative.openSetup === 'function') {
      $('native-apk-section').style.display = 'flex';
      const ver = window.EvaDisplayNative.getAppVersion ? window.EvaDisplayNative.getAppVersion() : '2.0';
      const mic = window.EvaDisplayNative.hasMicPermission && window.EvaDisplayNative.hasMicPermission() ? 'Microfoon actief' : 'Microfoon wacht op toestemming';
      $('native-apk-meta').textContent = `APK v${ver} · ${mic}`;
    }

    $('drawer-backdrop').classList.add('open');
    refreshSystemStatusInDrawer();
  }

  function renderDrawerDynamic() {
    if (!draftConfig) return;
    const thWrap = $('cfg-themes');
    thWrap.innerHTML = '';
    THEMES.forEach((t) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'chip' + (draftConfig.theme === t.id ? ' active' : '');
      b.textContent = t.label;
      b.onclick = () => { draftConfig.theme = t.id; document.body.setAttribute('data-theme', t.id); renderDrawerDynamic(); };
      thWrap.appendChild(b);
    });

    const layWrap = $('cfg-layouts');
    layWrap.innerHTML = '';
    LAYOUTS.forEach((l) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'chip' + (draftConfig.layout === l.id ? ' active' : '');
      b.textContent = l.label;
      b.onclick = () => { draftConfig.layout = l.id; renderDrawerDynamic(); };
      layWrap.appendChild(b);
    });

    const wWrap = $('cfg-widgets');
    wWrap.innerHTML = '';
    (draftConfig.widgets || []).forEach((w, idx) => {
      const row = document.createElement('div');
      row.className = 'widget-cfg-row';
      row.innerHTML = `
        <label style="display:flex;align-items:center;gap:8px;font-size:0.88rem;font-weight:600;cursor:pointer;">
          <input type="checkbox" ${w.enabled ? 'checked' : ''} />
          ${WIDGET_ICONS[w.type] || ''} ${escapeHtml(w.title)}
        </label>
        <div class="pill-row">
          <button type="button" class="btn btn-sm" data-act="col">${w.column === 'left' ? 'Links' : 'Rechts'}</button>
          <button type="button" class="btn btn-sm" data-act="up">↑</button>
          <button type="button" class="btn btn-sm" data-act="down">↓</button>
        </div>`;
      row.querySelector('input').onchange = (e) => { w.enabled = e.target.checked; };
      row.querySelector('[data-act="col"]').onclick = () => {
        w.column = w.column === 'left' ? 'right' : 'left';
        renderDrawerDynamic();
      };
      row.querySelector('[data-act="up"]').onclick = () => {
        if (idx > 0) {
          const tmp = draftConfig.widgets[idx - 1];
          draftConfig.widgets[idx - 1] = w;
          draftConfig.widgets[idx] = tmp;
          renderDrawerDynamic();
        }
      };
      row.querySelector('[data-act="down"]').onclick = () => {
        if (idx < draftConfig.widgets.length - 1) {
          const tmp = draftConfig.widgets[idx + 1];
          draftConfig.widgets[idx + 1] = w;
          draftConfig.widgets[idx] = tmp;
          renderDrawerDynamic();
        }
      };
      wWrap.appendChild(row);
    });

    const mWrap = $('cfg-members');
    mWrap.innerHTML = '';
    (draftConfig.members || []).forEach((m, idx) => {
      const row = document.createElement('div');
      row.className = 'widget-cfg-row';
      row.innerHTML = `
        <span style="display:flex;align-items:center;gap:8px;font-size:0.88rem;font-weight:600;">
          <span class="dot" style="background:${escapeHtml(m.color)}"></span>${escapeHtml(m.name)}
        </span>`;
      if (draftConfig.members.length > 1) {
        const del = document.createElement('button');
        del.type = 'button';
        del.className = 'btn btn-sm';
        del.textContent = 'Verwijder';
        del.onclick = () => { draftConfig.members.splice(idx, 1); renderDrawerDynamic(); };
        row.appendChild(del);
      }
      mWrap.appendChild(row);
    });
  }

  function openEventModal() {
    $('evt-title').value = '';
    $('evt-date').value = snapshot?.calendar_from || snapshot?.today || formatIsoDate(new Date());
    $('evt-start').value = '';
    $('evt-end').value = '';
    $('evt-note').value = '';
    const sel = $('evt-member');
    sel.innerHTML = '';
    (snapshot?.config?.members || []).forEach((m) => {
      const opt = document.createElement('option');
      opt.value = m.id;
      opt.textContent = m.name;
      sel.appendChild(opt);
    });
    $('event-modal').classList.add('open');
  }

  function showEvaReply(text) {
    const banner = $('eva-reply-banner');
    $('eva-reply-text').textContent = text;
    banner.classList.add('show');
    clearTimeout(replyHideTimer);
    replyHideTimer = setTimeout(() => banner.classList.remove('show'), 22000);
  }

  function playWakeChime(phase = 'full') {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const owned = !wakeCtx;
      const ctx = wakeCtx || new Ctx();
      if (ctx.state === 'suspended') ctx.resume().catch(() => {});
      const notes = phase === 'wake' ? [587.33] : (phase === 'ready' ? [880.0] : [587.33, 880.0]);
      notes.forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(0.08, ctx.currentTime + idx * 0.1);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + idx * 0.1 + 0.18);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(ctx.currentTime + idx * 0.1);
        osc.stop(ctx.currentTime + idx * 0.1 + 0.2);
      });
      if (owned) {
        setTimeout(() => { try { ctx.close(); } catch (_e) {} }, 450);
      }
    } catch (_e) {}
  }

  function sanitizeSpeechClause(text) {
    return String(text || '')
      .replace(/[*_`#]+/g, '')
      .replace(/\\s+/g, ' ')
      .trim();
  }

  function fetchSpeechBlob(cleanText) {
    return fetch('/internal/v1/appliance/living/speech', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: cleanText })
    }).then((res) => (res.ok ? res.blob() : null)).catch(() => null);
  }

  async function playSpeechBlob(blob, fallbackText) {
    if (blob && blob.size > 256) {
      const objUrl = URL.createObjectURL(blob);
      const audio = new Audio(objUrl);
      currentSpeechAudio = audio;
      if (window.applyEvaSpeechVolume) window.applyEvaSpeechVolume(audio, 'tts');
      await new Promise((resolve) => {
        const done = () => {
          try { URL.revokeObjectURL(objUrl); } catch (_e) {}
          if (currentSpeechAudio === audio) currentSpeechAudio = null;
          resolve();
        };
        audio.onpause = audio.onended = done;
        audio.onerror = done;
        audio.play().catch(done);
      });
      return;
    }
    try {
      if (window.speechSynthesis && fallbackText) {
        window.speechSynthesis.cancel();
        await new Promise((resolve) => {
          const u = new SpeechSynthesisUtterance(fallbackText);
          u.lang = (snapshot && snapshot.language) || 'nl-NL';
          u.onend = resolve;
          u.onerror = resolve;
          window.speechSynthesis.speak(u);
        });
      }
    } catch (_e) {}
  }

  async function speakShortReply(text) {
    const clean = sanitizeSpeechClause(text).slice(0, 700);
    if (!clean) return;
    if (currentSpeechAudio) { try { currentSpeechAudio.pause(); } catch (_e) {} currentSpeechAudio = null; }
    evaSpeaking = true;
    try {
      const blob = await fetchSpeechBlob(clean);
      await playSpeechBlob(blob, clean);
    } finally {
      evaSpeaking = false;
    }
  }

  async function enqueueClauseSpeech(reply) {
    let speech = sanitizeSpeechClause(reply);
    if (speech) {
      evaSpeaking = true;
      while (speech && evaSpeaking) {
        let cut = speech.length;
        if (cut > 1300) {
          cut = speech.lastIndexOf(' ', 1300);
          if (cut < 1) cut = /[\\uD800-\\uDBFF]/.test(speech[1299]) ? 1299 : 1300;
        }
        const part = speech.slice(0, cut);
        speech = speech.slice(cut).trimStart();
        try {
          const audio = await fetchSpeechBlob(part);
          if (evaSpeaking) await playSpeechBlob(audio, part);
        } catch (_audio) { break; }
      }
    }
  }

  async function sendEvaTextTurn(messageText) {
    const clean = String(messageText || '').trim();
    if (!clean) return;
    if (evaBusy) {
      const field = $('eva-quick-input');
      if (!field.value.trim()) field.value = clean;
      showEvaReply('Je bericht staat nog in het invoervak. Verstuur het zodra ik klaar ben.');
      return;
    }
    touchActivity();
    evaBusy = true;
    $('eva-orb-btn').classList.add('active');
    $('eva-voice-status').textContent = 'Eva denkt even na…';
    if (currentSpeechAudio) { try { currentSpeechAudio.pause(); } catch (_e) {} currentSpeechAudio = null; }
    let final = null;
    try {
      const res = await fetch('/internal/v1/appliance/living/turn-stream', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: clean, channel: '🖥️ Wandscherm', client_id: wallClientId })
      });
      if (!res.ok || !res.body) throw new Error('No response');
      const reader = res.body.getReader(), dec = new TextDecoder();
      let buf = '';
      try {
        while (!final) {
          const { value, done } = await reader.read();
          buf += dec.decode(value, {stream: !done});
          const lines = buf.split('\\n');
          buf = done ? '' : lines.pop() || '';
          for (const line of lines) {
            if (!line.trim()) continue;
            const ev = JSON.parse(line);
            if (ev.type === 'speech_clause') continue; // Only the terminal reply authorises playback.
            if (ev.type === 'error') throw new Error('Unconfirmed');
            if (ev.type === 'final') { final = ev; break; }
          }
          if (done) break;
        }
      } finally { reader.cancel?.().catch(() => {}); }
      const reply = String(final?.reply_text || final?.reply || '').trim();
      if (!reply || final.ok === false) throw new Error('Unconfirmed');
      showEvaReply(reply);
      if (final.navigate_url && String(final.navigate_url).startsWith('/') && !String(final.navigate_url).startsWith('//')) {
        setTimeout(() => { location.assign(String(final.navigate_url)); }, 1100);
      }
      fetchSnapshot(true).catch(() => {});
      await enqueueClauseSpeech(reply);
    } catch (_err) {
      showEvaReply('Ik heb geen bevestigd antwoord. Ik heb je bericht niet opnieuw verstuurd.');
    } finally {
      evaSpeaking = false;
      evaBusy = false;
      $('eva-orb-btn').classList.remove('active');
      $('eva-voice-status').textContent = wakeEnabled ? '👂 Lokale "Hé Eva" waker actief (0 cloudverbruik in rust)' : 'Tik op de microfoon of typ een vraag';
    }
  }

  function noteWallSpokenTurnActivity() {
    const id = wallLiveSession?.sessionId;
    const input = wallLiveSession?.dc?.evaDirect && wallLiveSession.voiceInputId;
    if (wallLiveSession) Object.assign(wallLiveSession, {voiceSampleSent:false, voiceHasWords:false, voiceFragment:''});
    wallLiveSession?.speakerMon?.finishTurn?.();
    fetch('/internal/v1/appliance/living/memory-sync', {
      method: 'POST', headers: { 'Content-Type': 'application/json', ...(id ? {'X-Eva-End-Speaker-Turn':id} : {}),
        ...(input ? {'X-Eva-End-Speaker-Input':input} : {}) }, body: '{}'
    }).catch(() => {});
  }

  function touchWallLiveActivity() {
    wallLiveLastActivityMs = Date.now();
    touchActivity();
  }

  function stopWallLiveCall(statusText, opts) {
    if (wallLiveIdleTimer) { clearInterval(wallLiveIdleTimer); wallLiveIdleTimer = null; }
    const sess = wallLiveSession;
    window.evaNativeMic?.finish(); window.evaCancelClosure?.(sess); wallLiveSession = null;
    evaSpeaking = false;
    $('eva-orb-btn').classList.remove('active');
    if (sess) {
      const health = sess.health?.finish(opts?.reason || (opts?.useKeepalive ? 'page' : 'manual'));
      clearTimeout(sess.connectTimer);
      clearTimeout(sess.disconnectTimer);
      sess.connectAbort.abort();
      if (sess.delegationPoller) clearTimeout(sess.delegationPoller);
      if (sess.postWakeCap) { try { sess.postWakeCap.abort(); } catch (_e) {} sess.postWakeCap = null; }
      if (sess.speakerMon) { try { sess.speakerMon.stop(); } catch (_e) {} sess.speakerMon = null; }
      try { if (sess.dc) sess.dc.close(); } catch (_e) {}
      try { sess.pc?.evaCloseCore?.(); sess.pc?.close(); } catch (_e) {}
      try { if (sess.stream) sess.stream.getTracks().forEach((t) => t.stop()); } catch (_e) {}
      if (sess.sharedWake && (!wakeEnabled || opts?.useKeepalive || !wakeStream?.active)) stopWakeWordSentinel();
      else if (sess.sharedWake && !window.EvaDisplayNative) startWallWebSpeechEngine();
      if (sess.sessionId) window.evaStopRealtimeSession?.(sess.sessionId, Boolean(opts?.useKeepalive), undefined, health);
    }
    const audioEl = $('wall-rt-audio');
    if (audioEl) { try { audioEl.pause(); audioEl.srcObject = null; window.applyEvaSpeechVolume?.(audioEl, 'off'); } catch (_e) {} }
    if ($('eva-speaker-pill')) { $('eva-speaker-pill').hidden = true; $('eva-speaker-pill').textContent = ''; }
    $('eva-voice-status').textContent = statusText || (
      wakeEnabled
        ? '👂 Zeg “Hé Eva” of tik op 🎙️ om te praten'
        : 'Tik op 🎙️ om met Eva te praten'
    );
    if (voiceBridge) voiceBridge.pushState();
    if (wakeEnabled && !wakeCtx && !wakeStarting) {
      setTimeout(() => {
        if (!wallLiveSession && wakeEnabled && !wakeCtx && !wakeStarting) {
          startWakeWordSentinel().catch(() => {});
        }
      }, 350);
    }
  }

  async function startWallLiveCall({ wokenByVoice = false, initialPrompt = '', wakeTail = null, gemini = false } = {}) {
    if (typeof isEmbeddedWall !== 'undefined' && isEmbeddedWall) { if (typeof voiceBridge !== 'undefined' && voiceBridge) voiceBridge.requestToggle(); return; }
    if (wallLiveOpening || (typeof wallSuspended !== 'undefined' && wallSuspended)) return;
    if (wallLiveSession) { stopWallLiveCall(); return; }
    if (!window.evaNativeMic && (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia)) {
      showEvaReply('Microfoon is alleen beschikbaar via HTTPS (:8766) of de UniFi Display APK.'); return;
    }
    if (typeof RTCPeerConnection !== 'function') {
      showEvaReply('WebRTC wordt niet ondersteund op deze browser.'); return;
    }
    touchActivity();
    if (currentSpeechAudio) { try { currentSpeechAudio.pause(); } catch (_e) {} currentSpeechAudio = null; }
    const sourceTrack = typeof wakeStream !== 'undefined' && wakeStream?.getAudioTracks()[0];
    const sharedWake = Boolean(sourceTrack && sourceTrack.readyState === 'live' && wakeNodes);
    if (!window.evaNativeMic && !wakeTail && !initialPrompt && window.createEvaWakeTail) {
      wakeTail = (!wokenByVoice && sharedWake && window.takeEvaTap?.()) || window.createEvaWakeTail();
    }
    const displayCall = Boolean(window.EvaDisplayNative) || /EvaUnifiDisplay/i.test(navigator.userAgent || '');
    if (sharedWake && wakeSr) {
      try { wakeSr.onend = wakeSr.onresult = null; wakeSr.abort(); } catch (_e) {}
      wakeSr = null;
      wallWebSpeechHealthy = false;
    }
    if (sharedWake || window.evaNativeMic) wakeGeneration++;
    else stopWakeWordSentinel();
    $('eva-orb-btn').classList.add('active');
    $('eva-voice-status').textContent = '🟢 Verbinden met Eva…';
    if (wakeTail || window.evaNativeMic) $('eva-voice-status').textContent = '🎙️ Ik luister…';
    else if (wokenByVoice) playWakeChime('wake');

    // A second wake or tap must not take over while the first microphone request is pending.
    wallLiveOpening = true;
    const openingGeneration = typeof wakeGeneration === 'number' ? wakeGeneration : null;
    let stream, nativeInput;
    try {
      if (window.evaNativeMic) {
        nativeInput = window.evaNativeMic.open(() => stopWallLiveCall('De microfoon reageert niet. Ik verbind opnieuw.'), wokenByVoice ? wallClientId : null);
        stream = nativeInput.stream;
      } else if (sharedWake) {
        const uplink = sourceTrack.clone();
        uplink.enabled = !wakeTail;
        stream = new MediaStream([uplink]);
      } else {
        stream = window.evaOpenWallMicrophone ? await window.evaOpenWallMicrophone()
          : await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      }
    } catch (err) {
      const errName = (err && err.name) ? err.name : 'fout';
      stopWallLiveCall(`Microfoontoegang geweigerd (${errName}).`);
      return;
    } finally {
      wallLiveOpening = false;
    }

    if (openingGeneration !== null && (wallSuspended || wakeGeneration !== openingGeneration)) {
      $('eva-orb-btn').classList.remove('active');
      if (!wallSuspended && wakeEnabled) startWakeWordSentinel();
      stream.getTracks().forEach(t => t.stop());
      wakeTail?.abort();
      return;
    }
    let pc, dc;
    try {
      if (gemini) {
        pc=window.evaWallLiveTransport(nativeInput.ctx,wallClientId,message=>{
          if (wallLiveSession?.pc===pc) stopWallLiveCall(message,{reason:'channel'});
        });
      } else pc = new RTCPeerConnection({ iceServers: [{ urls: 'stun:stun.l.google.com:19302' }] });
      dc = gemini ? pc.channel : pc.createDataChannel('oai-events');
      window.prepareEvaSpeechAudio?.();
    } catch (_err) {
      wakeTail?.abort();
      pc?.close();
      stream.getTracks().forEach(t => t.stop());
      stopWallLiveCall('De spraakverbinding kon niet starten. Probeer het nog eens.');
      return;
    }
    const sess = {
      pc, dc, stream, sessionId: null, protocol: 'codex_v3', connected: false, ready: false,
      inFlightAssistantTurn: false, userSpeaking: false, awaitingAssistantReply: false,
      hasAssistantSpoken: false, hadDelegation: false, delegationRunning: false,
      delegationPoller: null, initialSent: false, providerStarted: false, claimedToolCalls: new Set(),
      initialPrompt: String(initialPrompt || '').trim(), userBuf: String(initialPrompt || '').trim(), evaBuf: '',
      connectTimer: null, connectAbort: new AbortController(), lastSpeakerKey: '', speakerMon: null, speakerPauseUntilMs: 0,
      sharedWake, postWakeCap: wakeTail
    };
    if (window.createEvaLiveSpeakerMonitor) {
      sess.speakerMon = window.createEvaLiveSpeakerMonitor(sharedWake ? wakeStream : stream, {
        sharedFrames: displayCall && sharedWake || !!nativeInput, wallMonitor: true, onPreviewReady: () => sess.pc?.evaPreviewReady?.(),
        bufferingOpening: () => Boolean(sess.postWakeCap && !sess.sawUserTurn && !sess.userSpeaking),
        hasPcmConsumer: () => !sharedWake && Boolean(sess.postWakeCap),
        onPcm16Chunk: (frame, rms) => sess.postWakeCap?.push(frame, rms),
        ctx: sharedWake ? wakeCtx : nativeInput?.ctx, clientId: wallClientId, cloneTrack: !sharedWake && !nativeInput, isPaused: () => wallLiveSession !== sess || (evaSpeaking && !(displayCall && sess.userSpeaking)) || sess.inFlightAssistantTurn || Date.now() < (sess.speakerPauseUntilMs || 0),
        speakerTurn: () => dc.evaDirect && sess.sessionId && sess.voiceInputId ? sess.sessionId+':'+sess.voiceInputId : undefined, onChecking() { this.onMatch({status:'checking'}); },
        onUnverified() { this.onMatch({status:'unverified'}); },
        onCheckError() { this.onUnverified(); },
        onMatch: (sp) => {
          if (wallLiveSession !== sess || !sp) return;
          const safeNm = String(sp.display_name || '').replace(/[^\\p{L}\\p{N}\\s_-]/gu, '').replace(/\\s+/g, ' ').trim().slice(0, 40);
          const spPill = $('eva-speaker-pill');
          const known = sp.status === 'household_voice_candidate' && safeNm;
          if (spPill) {
            spPill.hidden = !known && sp.status !== 'unknown_voice';
            spPill.textContent = spPill.hidden ? '' : '🛡️ Onbekende stem';
            if (known) spPill.textContent = `🎙️ ${safeNm} (${sp.similarity_pct || 0}%)`;
          }
          const key = known ? `member:${sp.member_id || safeNm}` : 'unverified';
          const note = known ? `[Lokale stemherkenning op deze uitspraak: ${safeNm}. Alleen de server controleert toegang.]`
            : '[Stemcontrole geldt per uitspraak. Laat eerdere namen los. Geef nieuwe verzoeken gewoon door voor controle.]';
          if (key !== sess.lastSpeakerKey && (known || sess.lastSpeakerKey)
              && window.evaSendSpeakerContextNote?.(dc, sess.protocol, note)) sess.lastSpeakerKey = key;
          if (typeof voiceBridge !== 'undefined' && voiceBridge) voiceBridge.pushState();
        }
      });
    }
    // The speaker monitor has already cloned the raw track on a cold tap.
    if (!sharedWake && wakeTail) {
      if (sess.speakerMon) stream.getAudioTracks()[0].enabled = false;
      else { wakeTail.abort(); sess.postWakeCap = null; }
    }
    sess.health = window.evaWatchWallCall?.(sess);
    wallLiveSession = sess;
    if (displayCall && sess.postWakeCap) {
      sess.postWakeCap.prepare(wallClientId, sess.connectAbort.signal, Boolean(sess.postWakeCap.prefix),
        {tap: !wokenByVoice && !initialPrompt, monitor: sess.speakerMon});
    }
    if (typeof voiceBridge !== 'undefined' && voiceBridge) voiceBridge.pushState();
    touchWallLiveActivity();

    for (const track of stream.getAudioTracks()) {
      sess.sender = pc.addTrack(track, stream);
    }

    pc.ontrack = (ev) => {
      if (wallLiveSession !== sess) return;
      const audioEl = $('wall-rt-audio');
      if (audioEl && ev.track.kind === 'audio') {
        const remote = ev.streams[0] || new MediaStream([ev.track]); audioEl.muted = false;
        if (window.prepareEvaSpeechAudio) window.applyEvaSpeechVolume(audioEl, 'webrtc', remote); else audioEl.srcObject = remote;
        audioEl.play().catch(() => {
          $('eva-voice-status').textContent = '🔇 Tik eenmaal op het scherm voor Eva-geluid';
          const unlock = () => {
            audioEl.play().catch(() => {});
            document.removeEventListener('pointerdown', unlock);
          };
          document.addEventListener('pointerdown', unlock, { once: true });
        });
      }
    };

    pc.onconnectionstatechange = () => {
      if (wallLiveSession !== sess) return;
      if (pc.connectionState === 'connected') {
        clearTimeout(sess.disconnectTimer);
        sess.disconnectTimer = null;
        sess.connected = true;
        touchWallLiveActivity();
      } else if (pc.connectionState === 'disconnected') {
        // A short network interruption can recover without a new offer or replay.
        if (!sess.disconnectTimer) sess.disconnectTimer = setTimeout(() => {
          sess.disconnectTimer = null;
          if (wallLiveSession === sess && pc.connectionState === 'disconnected') {
            stopWallLiveCall('De verbinding viel weg. Je opdracht is niet opnieuw verstuurd.', {reason:'disconnected'});
          }
        }, 4500);
      } else if (pc.connectionState === 'failed' || pc.connectionState === 'closed') {
        stopWallLiveCall('Verbinding met Eva verbroken.', {reason:'peer'});
      }
    };

    const sendInitialPromptOnce = async () => {
      if (sess.initialSent || wallLiveSession !== sess || dc.readyState !== 'open') return;
      if (sess.protocol === 'codex_v3' && !sess.providerStarted) return;
      sess.initialSent = true;
      clearTimeout(sess.connectTimer);
      sess.connected = true;
      nativeInput?.start(sess.speakerMon,pc.feed);
      touchWallLiveActivity();
      if (sess.postWakeCap) {
        $('eva-voice-status').textContent = '🎙️ Ik luister…';
        sess.connectTimer = setTimeout(() => {
          if (wallLiveSession === sess) stopWallLiveCall('Ik miste een deel van je zin. Zeg je het nog eens?', {reason:'opening_timeout'});
        }, displayCall ? 45000 : 15500);
        try {
          if (sess.audioOpening) {
            const mic = stream.getAudioTracks()[0];
            const sent = await sess.postWakeCap.forward(sess.sender, mic,
              sharedWake ? wakeCtx : sess.speakerMon?.captureContext, sess.connectAbort.signal);
            if (wallLiveSession !== sess || dc.readyState !== 'open') return;
            sess.openingSent = sent;
            mic.enabled = true;
            sess.ready = true;
            sess.initialPrompt = '';
            touchWallLiveActivity();
            if (!sent) $('eva-voice-status').textContent = '🟢 Ik luister…';
            return;
          }
          const backup = displayCall && sess.protocol === 'codex_v3' ? {
            sender:sess.sender, mic:stream.getAudioTracks()[0], ctx:sharedWake ? wakeCtx : sess.speakerMon?.captureContext
          } : null;
          const tail = await sess.postWakeCap.finish(wallClientId, sess.connectAbort.signal, backup);
          if (wallLiveSession !== sess || dc.readyState !== 'open') return;
          if (tail?.discarded) showEvaReply('Ik miste het begin. Ik luister nog, zeg je vraag nog eens.');
          sess.initialPrompt = tail === null || tail?.discarded ? '' : [sess.initialPrompt, tail].filter(Boolean).join(' ');
          sess.userBuf = sess.initialPrompt;
        } catch (_err) {
          if (wallLiveSession === sess) stopWallLiveCall('Ik miste een deel van je zin. Zeg je het nog eens?', {reason:'opening_failed'});
          return;
        } finally {
          clearTimeout(sess.connectTimer);
          sess.postWakeCap = null;
        }
      }
      sess.ready = true;
      if (!sess.initialPrompt) {
        if (wakeTail) stream.getAudioTracks()[0].enabled = true;
        $('eva-voice-status').textContent = '🟢 Ik luister…';
        return;
      }
      sess.inFlightAssistantTurn = true;
      setTimeout(() => {
        if (wallLiveSession === sess && sess.inFlightAssistantTurn && !evaSpeaking) {
          sess.inFlightAssistantTurn = false;
          touchWallLiveActivity();
        }
      }, 9500);
      $('eva-voice-status').textContent = `🎙️ "${sess.initialPrompt}"`;
      if (dc.evaInitial) dc.evaInitial(sess.initialPrompt);
      else if (sess.protocol === 'codex_v3') {
        dc.send(JSON.stringify({type:'session.context.append',channel:'commentary',
          content:[{type:'input_text',text:'Stuur de volledige uitspraak door aan Eva Core.'}]}));
        dc.send(JSON.stringify({type:'session.context.append',channel:'speakable',
          content:[{type:'input_text',text:sess.initialPrompt}]}));
      } else {
        dc.send(JSON.stringify({
          type: 'conversation.item.create',
          item: { type: 'message', role: 'user', content: [{ type: 'input_text', text: sess.initialPrompt }] }
        }));
        dc.send(JSON.stringify({ type: 'response.create' }));
      }
      if (wakeTail) stream.getAudioTracks()[0].enabled = true;
    };

    dc.onclose = () => {
      if (wallLiveSession === sess) stopWallLiveCall('Het gesprek is afgesloten. Je opdracht is niet opnieuw verstuurd.', {reason:'channel'});
    };
    dc.onopen = () => {
      if (wallLiveSession !== sess) return;
      if (sess.protocol !== 'codex_v3' && sess.sessionUpdate) {
        dc.send(JSON.stringify(sess.sessionUpdate));
      }
      sendInitialPromptOnce();
    };

    dc.onmessage = async (msgEv) => {
      if (wallLiveSession !== sess) return;
      let ev;
      try { ev = JSON.parse(msgEv.data); } catch (_e) { return; }
      const t = ev.type || '';
      if (window.evaStaleReply?.(sess, ev, noteWallSpokenTurnActivity)) return;
      window.evaWallSpeakerEvent?.(sess, ev);
      if (t === 'input_transcript.added' && !String(ev.transcript || ev.delta || ev.text || '').trim()) return;
      if (t.startsWith('output_audio_buffer.')) { sess.playing = t === 'output_audio_buffer.started'; touchWallLiveActivity(); }
      if (t === 'input_audio_buffer.speech_started' || t === 'input_transcript.added' ||
          t === 'turn.created' || t === 'response.created' || t === 'delegation.created' ||
          (t === 'turn.done' && ev.turn?.role === 'user')) window.evaCancelClosure?.(sess);
      if (sess.protocol === 'codex_v3') {
        if (t === 'session.started') {
          sess.providerStarted = true;
          sendInitialPromptOnce();
          return;
        }
        // A marker alone can never acknowledge buffered speech. Only a
        // live, unmuted input with actual words can replace a lost start.
        if (!sess.initialSent && !sess.postWakeCap && dc.readyState === 'open' &&
            t === 'input_transcript.added' && String(ev.transcript || ev.delta || ev.text || '').trim()) {
          clearTimeout(sess.connectTimer);
          sess.providerStarted = sess.initialSent = sess.ready = true;
        }
        if (t === 'turn.created') {
          const role = ev.turn?.role;
          touchWallLiveActivity();
          if (role === 'user' || (role === 'assistant' && ev.turn.id?.startsWith('core_'))) {
            clearTimeout(sess.delegationPoller); sess.delegationPoller = null; sess.delegationRunning = false;
          }
          if (role === 'user') {
            sess.hadDelegation = false;
            sess.sawUserTurn = sess.userSpeaking = true;
            sess.inFlightAssistantTurn = evaSpeaking = sess.awaitingAssistantReply = false;
            sess.userBuf = sess.evaBuf = '';
            clearTimeout(replyHideTimer);
            $('eva-reply-banner').classList.remove('show');
            $('eva-reply-text').textContent = '';
            $('eva-voice-status').textContent = '🟢 Eva hoort je…';
          } else if (role === 'assistant') {
            sess.earlyReply ||= !sess.sawUserTurn; sess.userSpeaking = false;
            sess.awaitingAssistantReply = false;
            sess.inFlightAssistantTurn = evaSpeaking = true;
            sess.evaBuf = '';
          }
          return;
        }
        if (t === 'input_transcript.added') {
          touchWallLiveActivity();
          sess.sawUserTurn = sess.userSpeaking = true;
          const txt = String(ev.transcript || ev.delta || ev.text || '').trim();
          if (txt) {
            sess.userBuf = sess.userBuf ? `${sess.userBuf} ${txt}`.trim() : txt;
            $('eva-voice-status').textContent = `🎙️ "${txt}"`;
          }
          return;
        }
        if (t === 'output_transcript.added') {
          touchWallLiveActivity();
          sess.awaitingAssistantReply = false;
          const piece = String(ev.delta || ev.transcript || ev.text || '');
          if (piece) {
            evaSpeaking = true;
            sess.evaBuf += piece;
            showEvaReply(sess.evaBuf.trim());
          }
          return;
        }
        if (t === 'delegation.created') {
          sess.hadDelegation = sess.delegationRunning = true;
          sess.awaitingAssistantReply = true;
          touchWallLiveActivity();
          $('eva-voice-status').textContent = '⏳ Eva zoekt het uit…';
          if (sess.delegationPoller) clearTimeout(sess.delegationPoller);
          sess.delegationPoller = setTimeout(() => {
            sess.delegationPoller = null;
            if (wallLiveSession === sess && sess.delegationRunning) {
              stopWallLiveCall('Geen bevestiging ontvangen. De microfoon is gesloten.', {reason:'delegation'});
            }
          }, 65000);
          return;
        }
        if (t === 'turn.done') {
          const role = (ev.turn && ev.turn.role) || '';
          touchWallLiveActivity();
          if (role === 'user') {
            sess.userSpeaking = false; sess.awaitingAssistantReply = true;
            const userFinal = String((ev.turn && ev.turn.transcript) || '').trim();
            sess.userBuf = userFinal || sess.userBuf; sess.pause = window.evaConversationPause?.(sess.userBuf);
            $('eva-voice-status').textContent = '🤔 Eva denkt na…';
          } else if (role === 'assistant') {
            sess.inFlightAssistantTurn = sess.awaitingAssistantReply = false;
            sess.hasAssistantSpoken = true;
            if (sess.hadDelegation) {
              clearTimeout(sess.delegationPoller); sess.delegationPoller = null;
              sess.delegationRunning = sess.hadDelegation = false;
              fetchSnapshot(true).catch(() => {});
            }
            const finalEva = String((ev.turn && ev.turn.transcript) || sess.evaBuf || '').trim();
            if (finalEva) showEvaReply(finalEva);
            if (!sess.userSpeaking) window.evaFinishExchange?.(sess, sess.userBuf, finalEva);
            if (!sess.userSpeaking) noteWallSpokenTurnActivity();
            if (ev.turn.id?.startsWith('core_')) evaSpeaking = false; // File playback has already ended.
            if (!sess.userSpeaking) sess.userBuf = '';
            setTimeout(() => {
              if (wallLiveSession === sess && !sess.inFlightAssistantTurn) {
                evaSpeaking = false;
                touchWallLiveActivity();
                if (!sess.delegationRunning && !sess.userSpeaking && !sess.awaitingAssistantReply) {
                  $('eva-voice-status').textContent = '🟢 Eva luistert…';
                }
              }
            }, 1400);
          }
          return;
        }
        return;
      }

      // OpenAI Realtime WebRTC protocol
      if (t === 'input_audio_buffer.speech_started') {
        sess.userSpeaking = true;
        sess.userBuf = '';
        sess.awaitingAssistantReply = false;
        touchWallLiveActivity();
        $('eva-voice-status').textContent = '🟢 Eva hoort je…';
      } else if (t === 'conversation.item.input_audio_transcription.completed') {
        sess.userBuf = String(ev.transcript || '').trim();
        sess.pause = window.evaConversationPause?.(sess.userBuf, sess.evaBuf);
      } else if (t === 'input_audio_buffer.speech_stopped') {
        sess.userSpeaking = false; sess.awaitingAssistantReply = true;
        touchWallLiveActivity();
        $('eva-voice-status').textContent = '🤔 Eva denkt na…';
      } else if (t === 'response.created') {
        sess.userSpeaking = false;
        sess.awaitingAssistantReply = false;
        sess.inFlightAssistantTurn = true;
        evaSpeaking = true;
        sess.evaBuf = '';
        touchWallLiveActivity();
      } else if (t === 'response.audio_transcript.delta' || t === 'response.output_audio_transcript.delta') {
        touchWallLiveActivity();
        sess.awaitingAssistantReply = false;
        const piece = String(ev.delta || '');
        if (piece) {
          evaSpeaking = true;
          sess.evaBuf += piece;
          showEvaReply(sess.evaBuf.trim());
        }
      } else if (t === 'output_audio_buffer.stopped' || t === 'response.done') {
        sess.inFlightAssistantTurn = false; sess.awaitingAssistantReply = false; sess.hasAssistantSpoken = true;
        sess.speakerPauseUntilMs = Date.now() + 900; evaSpeaking = false;
        if (!sess.userSpeaking) sess.pause = window.evaConversationPause?.(sess.userBuf, sess.evaBuf);
        touchWallLiveActivity();
        $('eva-voice-status').textContent = '🟢 Eva luistert…';
      } else if (t === 'response.function_call_arguments.done') {
        if (!sess.ready) return;
        const callId = ev.call_id || '';
        // Claim before awaiting I/O. A repeated provider event must not repeat a device action.
        if (!callId || sess.claimedToolCalls.has(callId) || sess.claimedToolCalls.size >= 128) return;
        sess.claimedToolCalls.add(callId);
        sess.hadDelegation = true;
        touchWallLiveActivity();
        const fnName = ev.name || '';
        let args = {};
        try { args = JSON.parse(ev.arguments || '{}'); } catch (_e) {}
        let outputObj = { fout: 'Eva kon de uitvoering niet bevestigen.' };
        try {
          if (fnName === 'snel_huis_lezen_of_bedienen' || fnName === 'gebruik_eigen_vaardigheid_of_kluis') {
            const r = await fetch('/internal/v1/appliance/living/fast-action', {
              method: 'POST',
              credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ tool: fnName, args })
            });
            const result = await r.json().catch(() => null);
            if (r.ok && result && typeof result === 'object') outputObj = result;
          } else if (fnName === 'open_scherm_paneel') {
            const paneel = String(args.paneel || args.tab || 'wand').trim();
            if (paneel === '3d' || paneel === 'podium') openStageOverlay();
            outputObj = { ok: true, geopend: paneel };
          } else {
            const shield = fnName === 'zet_visite_modus';
            if (shield && (args.actief !== true ||
                !/\\b(visite(?:modus)?|gast(?:en|modus)?|bezoek|priv[eé]schild)\\b/i.test(sess.userBuf || ''))) {
              throw new Error('Unconfirmed guest mode request');
            }
            if (shield) window.dispatchEvent(new Event('school:locked'));
            const verzoek = shield ? 'zet visite modus aan'
              : String(args.verzoek || args.vraag || '').trim();
            if (!verzoek) throw new Error('Empty request');
            const r = await fetch('/internal/v1/appliance/living/turn', {
              method: 'POST', credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ text: verzoek, channel: '🖥️ Wandscherm', client_id: wallClientId })
            });
            const d = await r.json().catch(() => null);
            if (r.ok && d && d.navigate_url && String(d.navigate_url).startsWith('/') && !String(d.navigate_url).startsWith('//')) {
              setTimeout(() => { location.assign(String(d.navigate_url)); }, 1100);
            }
            const reply = typeof d?.reply_text === 'string' ? d.reply_text.trim() : '';
            if (r.ok && d?.ok !== false && reply) outputObj = { resultaat: reply };
          }
          fetchSnapshot(true).catch(() => {});
        } catch (_e) {
          outputObj = { fout: 'Kon actie niet uitvoeren.' };
        }
        sess.hadDelegation = false;
        touchWallLiveActivity();
        if (wallLiveSession === sess && dc.readyState === 'open') {
          dc.send(JSON.stringify({
            type: 'conversation.item.create',
            item: { type: 'function_call_output', call_id: callId, output: JSON.stringify(outputObj) }
          }));
          dc.send(JSON.stringify({ type: 'response.create' }));
        }
      }
    };

    sess.connectTimer = setTimeout(() => {
      if (wallLiveSession === sess) stopWallLiveCall('Verbinden met Eva duurde te lang. Tik op 🎙️ om opnieuw te proberen.', {reason:'dial'});
    }, 10500);
    try {
      const rtCfg = (snapshot && snapshot.realtime_voice) || {};
      const neg = gemini ? await pc.connect(sess.connectAbort.signal) : window.evaNegotiateWebrtcOffer
        ? await window.evaNegotiateWebrtcOffer(pc, {
            endpoint: '/internal/v1/appliance/living/realtime/core/webrtc',
            clientId: wallClientId, forLiveCall: true, bindSpeakerTurn: true, localPreview: displayCall && location.protocol==='https:',
            model: rtCfg.selected_model || rtCfg.model || '', voice: rtCfg.selected_voice || rtCfg.voice || '',
            signal: sess.connectAbort.signal, srflxDelayMs: 0, hostDelayMs: 180, maxWaitMs: 350
          })
        : await (async () => {
            const offer = await pc.createOffer();
            await pc.setLocalDescription(offer);
            const r = await fetch('/internal/v1/appliance/living/realtime/webrtc', {
              method: 'POST', credentials: 'same-origin', signal: sess.connectAbort.signal, headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ offer_sdp: pc.localDescription?.sdp || offer.sdp, client_id: wallClientId, core_voice: 1, for_live_call: true })
            });
            const d = await r.json().catch(() => ({}));
            return { ok: Boolean(r.ok && d.answer_sdp), status: r.status, data: d };
          })();
      const data = neg.data || {};
      if (wallLiveSession !== sess) {
        if (data.session_id && window.evaStopRealtimeSession) window.evaStopRealtimeSession(data.session_id, false);
        return;
      }
      if (!neg.ok) {
        stopWallLiveCall('Geen verbinding met Eva. ' + (data.detail || neg.status));
        return;
      }
      sess.sessionId = data.session_id || null;
      sess.audioOpening = data.backend === 'chatgpt_codex_webrtc' && (!displayCall || !wokenByVoice || sess.postWakeCap?.localWake === true);
      sess.protocol = (data.media || data.protocol === 'codex_v3' || data.backend === 'chatgpt_codex_webrtc') ? 'codex_v3' : 'openai_realtime';
      sess.sessionUpdate = data.session_update || null;
      if (data.media) window.evaBindCoreVoice(pc,dc,data,msg => { $('eva-voice-status').textContent=msg; },()=>sess.speakerMon?.previewPcm?.());
      if (gemini) pc.activate();
      else await pc.setRemoteDescription({ type: 'answer', sdp: data.answer_sdp });
      if (wallLiveSession !== sess) return;
      wallLiveIdleTimer = setInterval(() => {
        if (wallLiveSession !== sess) return;
        sess.health?.sample();
        if (!sess.ready) return;
        const quiet = Date.now() - Math.max(wallLiveLastActivityMs, sess.lastPlaybackMs || 0);
        const busy = evaSpeaking || sess.playing || sess.userSpeaking || sess.inFlightAssistantTurn || sess.hadDelegation || sess.delegationRunning;
        const limit = window.evaFollowupMs?.(sess, busy, sess.awaitingAssistantReply,
          sess.hasAssistantSpoken ? null : WALL_LIVE_INITIAL_LISTEN_MS) ?? 120000;
        if (quiet >= limit) stopWallLiveCall(null, {reason:'idle'});
        else if (!busy && !sess.awaitingAssistantReply && sess.pause !== 'close' && limit - quiet <= 5000)
          $('eva-voice-status').textContent = '🟢 Eva luistert nog ' + Math.ceil((limit - quiet) / 1000) + ' s…';
      }, 500);
    } catch (err) {
      if (wallLiveSession === sess) stopWallLiveCall('Het gesprek met Eva is onderbroken. ' + ((err && err.message) || 'verbinding mislukt'), {reason:'setup'});
    }
  }

  function handleWallWakeTrigger(remainderText, wakeTail = null) {
    if (wakeTriggerLock || evaBusy || wallLiveOpening || wallLiveSession) return;
    wakeTriggerLock = true;
    setTimeout(() => { wakeTriggerLock = false; }, 1400);
    touchActivity();
    const rem = String(remainderText || '').trim();
    startWallLiveCall({ wokenByVoice: true, initialPrompt: rem, wakeTail });
  }

  function startWallWebSpeechEngine() {
    // CRITICAL: Skip SpeechRecognition on GMS-free Android WebView (UC-Display21) where stub onstart fires
    // without ever delivering results — offline Vosk /wake-check MUST remain active!
    const isAndroidWebView = /EvaUnifiDisplay|; wv\\)/i.test(navigator.userAgent || '');
    const sr = isAndroidWebView ? null : window.createEvaLocalSpeechRecognition?.();
    if (!sr || wakeSr) return;
    try {
      sr.lang = (snapshot && snapshot.language) || 'nl-NL';
      sr.continuous = true;
      sr.interimResults = true;
      sr.maxAlternatives = 1;
      wakeSr = sr;
      let pendingWakeTimer = null;
      let pendingWakeRem = '';
      const clearPendingWake = () => {
        if (pendingWakeTimer) {
          clearTimeout(pendingWakeTimer);
          pendingWakeTimer = null;
        }
        pendingWakeRem = '';
      };
      // Only mark healthy once real transcript text arrives in onresult (never blindly in onstart!)
      sr.onstart = () => {};
      sr.onerror = (ev) => {
        clearPendingWake();
        if (ev && ['service-not-allowed', 'not-allowed', 'language-not-supported', 'network'].includes(ev.error)) {
          wallWebSpeechHealthy = false;
        }
      };
      sr.onend = () => {
        clearPendingWake();
        if (wakeEnabled && wakeSr === sr && wallWebSpeechHealthy && !evaBusy) {
          setTimeout(() => {
            if (wakeEnabled && wakeSr === sr && !evaBusy) {
              try { sr.start(); } catch (_e) {}
            }
          }, 300);
        }
      };
      sr.onresult = (ev) => {
        if (wakeSr !== sr || !wakeEnabled || wallLiveOpening || wallLiveSession || evaBusy || evaSpeaking || captureMode === 'command') return;
        for (let i = ev.resultIndex; i < ev.results.length; i++) {
          const transcript = String((ev.results[i] && ev.results[i][0] && ev.results[i][0].transcript) || '').trim();
          if (transcript) wallWebSpeechHealthy = true;
          const m = transcript.match(WALL_WAKE_RE);
          if (m) {
            const rem = (m[1] || '').trim();
            if (ev.results[i].isFinal) {
              clearPendingWake();
              handleWallWakeTrigger(rem);
              return;
            }
            // Wait briefly on interim "Hey Eva..." so one-breath "Hey Eva, doe dit of dat" is captured whole
            pendingWakeRem = rem;
            if (pendingWakeTimer) clearTimeout(pendingWakeTimer);
            pendingWakeTimer = setTimeout(() => {
              const capturedRem = pendingWakeRem;
              clearPendingWake();
              if (wakeSr === sr && wakeEnabled) handleWallWakeTrigger(capturedRem);
            }, 700);
            return;
          }
        }
      };
      sr.start();
    } catch (_e) {
      wallWebSpeechHealthy = false;
      wakeSr = null;
    }
  }

  async function startWakeWordSentinel() {
    if (wallSuspended || wakeCtx || wakeStarting || wallLiveOpening || wallLiveSession || !wakeEnabled) return;
    if (window.evaNativeMic) return window.evaNativeMic.arm(() => handleWallWakeTrigger(''), ok => {
      $('eva-orb-btn').classList.toggle('listening', ok);
      $('wake-toggle-btn').classList.toggle('on', ok);
      $('eva-voice-status').textContent = ok ? '👂 “Hé Eva” luistert via Android' : 'Microfoon niet beschikbaar. Ik probeer opnieuw.';
    });
    if (!window.evaNativeMic && (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia)) {
      $('eva-voice-status').textContent = 'Microfoon vereist HTTPS (:8766) of de UniFi Display APK';
      return;
    }
    wakeStarting = true;
    let generation = ++wakeGeneration;
    try {
      const stream = await window.evaOpenWallMicrophone();
      if (generation !== wakeGeneration || !wakeEnabled || wallLiveOpening || wallLiveSession) {
        stream.getTracks().forEach(t => t.stop());
        return;
      }
      wakeStream = stream;
      const Ctx = window.AudioContext || window.webkitAudioContext;
      // The display uses this graph for capture. Only the live receiver needs the hardware output.
      const display = Boolean(window.EvaDisplayNative) || /EvaUnifiDisplay/i.test(navigator.userAgent || '');
      let ctx;
      try {
        ctx = display ? new Ctx({ sinkId: {type:'none'} }) : new Ctx({ sampleRate: 16000 });
      } catch (_srErr) {
        ctx = new Ctx();
      }
      wakeCtx = ctx;
      // CRITICAL: Never `await ctx.resume()` here — on Android WebView/Chrome without a user gesture yet,
      // `resume()` stays pending until first tap and would block connecting the audio graph forever!
      if (ctx.state === 'suspended') {
        ctx.resume().catch(() => {});
      }
      let localState = 'loading';
      const updateWakeStatusLine = () => {
        if (wallLiveSession || wallLiveOpening || evaBusy || captureMode === 'command') return;
        if (!wakeEnabled) {
          $('eva-voice-status').textContent = '"Hé Eva" waker gepauzeerd · tik op 🎙️ om te praten';
        } else if (ctx.state === 'suspended') {
          $('eva-voice-status').textContent = '👂 Tik 1× op het scherm om "Hé Eva" te activeren';
        } else if (display) {
          $('eva-voice-status').textContent = localState === 'ready' ? '👂 “Hé Eva” luistert op dit scherm'
            : localState === 'offline' ? 'Tik op 🎙️ om te praten · lokaal wekwoord niet beschikbaar'
            : '“Hé Eva” wordt op dit scherm geladen…';
        } else {
          $('eva-voice-status').textContent = '👂 Lokale "Hé Eva" waker actief (0 cloudverbruik in rust)';
        }
      };
      ctx.onstatechange = () => { if (wakeCtx === ctx) updateWakeStatusLine(); };

      // Engine 1: Instant browser SpeechRecognition when supported (Chrome/Edge)
      if (!display) startWallWebSpeechEngine();

      // Engine 2: Shared AudioWorklet + adaptive noise-floor + 2.5s pre-roll ring buffer (#72)
      const graph = await window.createEvaWakeSentinel({
        ctx, stream,
        workletUrl: '/internal/v1/appliance/static/vad-worklet.js',
        ...window.createEvaWakeVerifier({
          localDisplay: display,
          localStatus: state => {
            localState = state;
            if (wakeCtx === ctx) updateWakeStatusLine();
          },
          clientId: wallClientId,
          current: () => wakeCtx === ctx,
          generation: () => wakeGeneration,
          session: () => wallLiveSession,
          blocked: () => !wakeEnabled || wallLiveOpening || evaBusy || evaSpeaking || wallWebSpeechHealthy,
          trigger: handleWallWakeTrigger,
          idle: () => { $('wake-toggle-btn').textContent = '👂 Hé Eva'; }
        }),
        onSpeechState: (st) => {
          if (st === 'speech') $('wake-toggle-btn').textContent = '👂 Hoort spraak…';
          else if (st === 'checking') $('wake-toggle-btn').textContent = '🔎 Checkt…';
          else $('wake-toggle-btn').textContent = '👂 Hé Eva';
        },
      });
      if (wakeCtx !== ctx) {
        graph.closeDetector?.();
        for (const node of [graph.proc, graph.filter, graph.src, graph.zeroGain]) node?.disconnect();
        return;
      }
      wakeNodes = graph;
      $('eva-orb-btn').classList.add('listening');
      $('wake-toggle-btn').classList.add('on');
      updateWakeStatusLine();
    } catch (err) {
      if (generation !== wakeGeneration) return;
      stopWakeWordSentinel();
      generation = wakeGeneration;
      wakeEnabled = !!window.evaRetryWallInput?.(err, () => wakeEnabled && wakeGeneration === generation && !wallSuspended, startWakeWordSentinel);
      $('eva-voice-status').textContent = wakeEnabled ? 'Microfoon bezet · ik probeer het opnieuw…' : `Tik op 🎙️ om microfoon te activeren (${err?.name || 'fout'})`;
    } finally {
      wakeStarting = false;
      if (!wallSuspended && generation !== wakeGeneration && wakeEnabled && !wakeCtx && !wallLiveSession && !wallLiveOpening) {
        setTimeout(() => startWakeWordSentinel(), 1000);
      }
    }
  }

  function stopWakeWordSentinel() {
    window.evaNativeMic?.stop();
    if (wakeSr) {
      try { wakeSr.onend = null; wakeSr.stop(); } catch (_e) {}
      wakeSr = null;
      wallWebSpeechHealthy = false;
    }
    if (wakeNodes) {
      wakeNodes.closeDetector?.();
      if (wakeNodes.proc) wakeNodes.proc.onaudioprocess = null;
      try { if (wakeNodes.proc && wakeNodes.proc.port) wakeNodes.proc.port.onmessage = null; } catch (_e) {}
      try { wakeNodes.proc.disconnect(); } catch (_e) {}
      try { wakeNodes.filter.disconnect(); } catch (_e) {}
      try { wakeNodes.src.disconnect(); } catch (_e) {}
      try { if (wakeNodes.zeroGain) wakeNodes.zeroGain.disconnect(); } catch (_e) {}
      wakeNodes = null;
    }
    wakeGeneration++; if (wakeCtx) { try { wakeCtx.close(); } catch (_e) {} wakeCtx = null; }
    if (wakeStream) { wakeStream.getTracks().forEach((t) => t.stop()); wakeStream = null; }
    $('eva-orb-btn').classList.remove('listening');
    $('wake-toggle-btn').classList.remove('on');
    $('wake-toggle-btn').textContent = '👂 Hé Eva';
  }

  /* Bind UI Events */
  ['pointerdown', 'touchstart', 'keydown'].forEach((ev) => window.addEventListener(ev, touchActivity, { passive: true }));
  $('btn-wall-reload').onclick = reloadWallScreen;
  $('sys-reload-page-btn').onclick = reloadWallScreen;
  $('sys-restart-services-btn').onclick = () => triggerServiceRestart(false);
  $('sys-update-btn').onclick = () => triggerApplianceUpdate(false);

  if (window.createEvaVoicePeerBridge) {
    voiceBridge = window.createEvaVoicePeerBridge({
      embedded: isEmbeddedWall,
      getIframe: () => $('stage-live-iframe'),
      getState: () => {
        const sp = $('eva-speaker-pill');
        return { active: Boolean(wallLiveSession), statusText: $('eva-voice-status')?.textContent || '', speakerText: (sp && !sp.hidden) ? sp.textContent : '', speakerTitle: sp ? sp.title : '' };
      },
      onToggle: () => { if (wallLiveSession) stopWallLiveCall(); else startWallLiveCall({ wokenByVoice: false }); },
      onStop: () => stopWallLiveCall(),
      onState: (st) => {
        $('eva-orb-btn').classList.toggle('active', Boolean(st.active));
        if (st.statusText) $('eva-voice-status').textContent = st.statusText;
        const sp = $('eva-speaker-pill');
        if (sp) { sp.hidden = !st.speakerText; sp.textContent = st.speakerText || ''; sp.title = st.speakerTitle || ''; }
      }
    });
  }
  window.pauseEvaWallAudio = () => {
    window.evaCloseDocument?.();
    wallSuspended = true;
    window.takeEvaTap?.()?.abort();
    if (wallLiveSession) stopWallLiveCall(null, { useKeepalive: true });
    stopWakeWordSentinel();
  };
  window.resumeEvaWallAudio = () => {
    wallSuspended = false;
    if (wakeEnabled && !isEmbeddedWall && !wallLiveSession) startWakeWordSentinel();
  };
  window.addEventListener('pagehide', window.pauseEvaWallAudio);
  window.addEventListener('pageshow', event => { if (event.persisted) window.resumeEvaWallAudio(); });
  $('btn-open-3d-stage').onclick = (ev) => {
    if (wallLiveSession || window.EvaDisplayNative || /EvaUnifiDisplay/i.test(navigator.userAgent || '')) {
      ev.preventDefault();
      const ov = $('stage-live-overlay');
      const ifr = $('stage-live-iframe');
      if (ifr && !ifr.src) {
        ifr.onload = () => { if (voiceBridge) voiceBridge.pushState(); };
        ifr.src = '/?kiosk=1&stage=1&embedded=1';
      }
      if (ov) ov.style.display = 'flex';
      if (voiceBridge) voiceBridge.pushState();
    }
  };
  $('stage-live-back').onclick = () => {
    const ov = $('stage-live-overlay');
    if (ov) ov.style.display = 'none';
  };
  if (isEmbeddedWall) {
    $('btn-open-3d-stage').style.display = 'none';
  }

  window.bindEvaTap?.($('eva-orb-btn'), () => !isEmbeddedWall && !wallLiveSession && !wallLiveOpening && wakeEnabled && Boolean(wakeNodes));
  $('eva-orb-btn').onclick = () => {
    if (isEmbeddedWall) { if (voiceBridge) voiceBridge.requestToggle(); return; }
    if (wallLiveSession) {
      stopWallLiveCall();
      return;
    }
    startWallLiveCall({ wokenByVoice: false });
  };

  $('wake-toggle-btn').onclick = () => {
    wakeEnabled = !wakeEnabled;
    if (wakeEnabled) {
      if (wallLiveSession?.sharedWake) { $('wake-toggle-btn').classList.add('on'); return; }
      startWakeWordSentinel();
    } else {
      if (wallLiveSession?.sharedWake) { $('wake-toggle-btn').classList.remove('on'); return; }
      stopWakeWordSentinel();
      $('eva-voice-status').textContent = '"Hé Eva" waker gepauzeerd · tik op 🎙️ om te praten';
    }
  };

  $('eva-quick-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      const val = e.target.value;
      if (!evaBusy) e.target.value = '';
      sendEvaTextTurn(val);
    }
  });

  let dismissedWorkTaskId = '';
  let liveWorkFastPollTimer = null;
  function renderLiveWorkPanel() {
    const panel = $('eva-live-work');
    if (!panel || !snapshot || !snapshot.live_tasks) return;
    const items = Array.isArray(snapshot.live_tasks.items) ? snapshot.live_tasks.items : [];
    const running = items.find((t) => t && t.status === 'running');
    const nowMs = Date.now();
    const recentDone = !running
      ? items.find((t) => {
          if (!t || t.status === 'running' || t.task_id === dismissedWorkTaskId) return false;
          const updMs = Number(t.updated_epoch_ms || 0);
          const isRealWork =
            String(t.task_id || '').startsWith('work_') ||
            String(t.channel || '').indexOf('Zelfstandig') !== -1 ||
            String(t.channel || '').indexOf('automatisering') !== -1 ||
            (Array.isArray(t.steps) && t.steps.length >= 2);
          return isRealWork && updMs > 0 && (nowMs - updMs) <= 95000;
        })
      : null;

    const active = running || recentDone;
    if (!active) {
      panel.classList.remove('show');
      if (liveWorkFastPollTimer) { clearInterval(liveWorkFastPollTimer); liveWorkFastPollTimer = null; }
      return;
    }

    panel.classList.add('show');
    const pulse = $('eva-work-pulse');
    pulse.classList.remove('done', 'failed');
    if (active.status === 'completed') pulse.classList.add('done');
    else if (active.status === 'failed') pulse.classList.add('failed');

    const statusPrefix = active.status === 'running' ? '🛠️ Eva werkt live aan:' : (active.status === 'completed' ? '✅ Afgerond:' : '⚠️ Gestopt / hulp nodig:');
    const cleanPrompt = String(active.prompt || 'Opdracht').slice(0, 120);
    $('eva-work-title').textContent = `${statusPrefix} ${cleanPrompt}`;
    $('eva-work-elapsed').textContent = active.elapsed_s ? `⏱️ ${active.elapsed_s}s` : '';
    $('eva-work-activity').textContent = active.current_activity || (active.status === 'running' ? '🧠 Eva voert stappen uit…' : '');
    $('eva-work-activity').hidden = !$('eva-work-activity').textContent;

    const stepsBox = $('eva-work-steps');
    const steps = Array.isArray(active.steps) ? active.steps.slice(-8) : [];
    stepsBox.innerHTML = steps.map((st) => {
      const icon = st.state === 'running' ? '⏳' : (st.ok === false || st.state === 'failed' ? '❌' : '✅');
      const msTxt = st.elapsed_ms ? (st.elapsed_ms >= 1000 ? `${(st.elapsed_ms / 1000).toFixed(1)}s` : `${st.elapsed_ms}ms`) : '';
      const det = st.detail ? ` — ${escapeHtml(String(st.detail).slice(0, 95))}` : '';
      return `<div class="eva-live-step"><span>${icon} <strong>${escapeHtml(st.label || st.tool || 'Stap')}</strong>${det}</span><span class="step-meta">${escapeHtml(msTxt)}</span></div>`;
    }).join('');
    stepsBox.scrollTop = stepsBox.scrollHeight;

    const outBox = $('eva-work-outcome');
    if (active.status !== 'running' && active.outcome) {
      outBox.textContent = String(active.outcome);
      outBox.hidden = false;
    } else {
      outBox.hidden = true;
    }

    if (running && !liveWorkFastPollTimer) {
      liveWorkFastPollTimer = setInterval(() => fetchSnapshot(true, true), 2000);
    } else if (!running && liveWorkFastPollTimer) {
      clearInterval(liveWorkFastPollTimer);
      liveWorkFastPollTimer = null;
    }
  }

  $('eva-reply-close').onclick = () => $('eva-reply-banner').classList.remove('show');
  $('eva-work-close').onclick = () => {
    const items = (snapshot && snapshot.live_tasks && snapshot.live_tasks.items) || [];
    if (items[0] && items[0].task_id) dismissedWorkTaskId = items[0].task_id;
    $('eva-live-work').classList.remove('show');
  };
  $('btn-screensaver').onclick = () => $('screensaver').classList.add('open');
  $('screensaver').onclick = touchActivity;
  $('btn-customize').onclick = openDrawer;
  $('drawer-close').onclick = () => $('drawer-backdrop').classList.remove('open');
  $('drawer-backdrop').onclick = (e) => { if (e.target === $('drawer-backdrop')) $('drawer-backdrop').classList.remove('open'); };

  $('add-member-btn').onclick = () => {
    if (!draftConfig) return;
    const name = ($('new-member-name').value || '').trim();
    const color = $('new-member-color').value || '#38BDF8';
    if (!name) return;
    const id = name.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '') || 'lid';
    draftConfig.members.push({ id, name, color, calendar_entity: '' });
    $('new-member-name').value = '';
    renderDrawerDynamic();
  };

  async function saveWallVoiceSelection() {
    const sel = $('wall-voice-sel');
    const msg = $('wall-voice-msg');
    if (!sel) return null;
    const voice = sel.value || 'juniper';
    const model = (snapshot && snapshot.realtime_voice && snapshot.realtime_voice.model) || 'gpt-realtime-2.1';
    try {
      const res = await fetch('/internal/v1/appliance/living/realtime/config', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model, voice })
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (msg) msg.textContent = d.detail || 'Kon stem niet opslaan.';
        return null;
      }
      if (snapshot) {
        snapshot.realtime_voice = Object.assign({}, snapshot.realtime_voice || {}, { model, voice });
      }
      if (msg) msg.textContent = `✓ Stem opgeslagen: ${voice}`;
      return voice;
    } catch (_e) {
      if (msg) msg.textContent = 'Verbinding mislukt bij opslaan van stem.';
      return null;
    }
  }

  $('wall-voice-save-btn').onclick = () => saveWallVoiceSelection();
  if ($('wall-lang-sel')) {
    $('wall-lang-sel').onchange = async () => {
      const chosen = $('wall-lang-sel').value || 'nl-NL';
      const r = await fetch('/internal/v1/appliance/language', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ language: chosen }) });
      if (r.ok) { document.documentElement.lang = chosen.split('-')[0]; if (snapshot) snapshot.language = chosen; if ($('wall-voice-msg')) $('wall-voice-msg').textContent = `✓ Taal actief: ${chosen}`; }
    };
  }
  const dismissWallVault = () => { if (activePendingVaultKey) dismissedPendingVaultAt = activePendingVaultKey; $('vault-modal').classList.remove('open'); };
  $('vault-modal-close').onclick = dismissWallVault;
  $('vault-modal-cancel').onclick = dismissWallVault;
  $('vault-modal-save').onclick = async () => {
    const pend = snapshot && snapshot.pending_connection; if (!pend) return;
    const btn = $('vault-modal-save'), msg = $('vlt-modal-msg'); btn.disabled = true; msg.textContent = '⏳ Versleutelen in Kluis…';
    const body = { request_id: $('vault-modal').dataset.request || null, service_id: pend.service_id, title: pend.title, service_kind: pend.service_kind, auth_mode: pend.auth_mode || 'api_key' };
    if (pend.service_kind === 'ha_config_flow') {
      const fi = {}; document.querySelectorAll('[data-wall-flow]').forEach((el) => { fi[el.getAttribute('data-wall-flow')] = el.type === 'checkbox' ? el.checked : el.value; });
      body.ha_flow_id = pend.ha_flow_id; body.flow_input = fi;
    } else {
      body.base_url = ($('wall-vlt-url') && $('wall-vlt-url').value || '').trim();
      body.username = ($('wall-vlt-user') && $('wall-vlt-user').value || '').trim();
      body.secret = ($('wall-vlt-sec') && $('wall-vlt-sec').value || '');
    }
    try {
      const r = await fetch('/internal/v1/appliance/living/integrations/connect', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      const d = await r.json().catch(() => ({}));
      if ($('wall-vlt-sec')) $('wall-vlt-sec').value = '';
      if (!r.ok || d.status === 'awaiting_physical_button' || d.status === 'awaiting_screen_input') {
        msg.textContent = d.detail || 'Nog één stap nodig — druk op de knop en probeer opnieuw.'; await fetchSnapshot(true); return;
      }
      activePendingVaultKey = ''; $('vault-modal').classList.remove('open'); showEvaReply(d.detail || 'Veilig gekoppeld in Kluis!');
      await fetchSnapshot(true);
      if (d.resumed_goal_nl) sendEvaTextTurn(`[Systeembevestiging: '${pend.title || pend.service_id}' is zojuist gekoppeld in de Kluis.] Rond nu direct het wachtende doel af: ${d.resumed_goal_nl}`);
    } finally { btn.disabled = false; }
  };
  window.evaWallStartTrial?.(gemini=>{
    if (wallLiveOpening || wallLiveSession) {
      $('wall-voice-msg').textContent='Sluit eerst het actieve gesprek.'; return;
    }
    $('drawer-backdrop').classList.remove('open');
    startWallLiveCall({gemini});
  });
  $('wall-voice-test-btn').onclick = async () => {
    const btn = $('wall-voice-test-btn');
    if (btn) { btn.disabled = true; btn.textContent = '⏳ Verbinden…'; }
    try {
      const voice = await saveWallVoiceSelection();
      if (!voice) return;
      if (wallLiveSession) stopWallLiveCall();
      const activeLang = ((snapshot && snapshot.language) || 'nl-NL').toLowerCase();
      const sample = activeLang.startsWith('nl')
        ? `Spreek alleen deze ene proefzin warm uit in het Nederlands: Hoi! Dit is de stem ${voice}. Vind je deze fijn klinken?`
        : `Speak only this one sample sentence aloud: Hi! This is the ${voice} voice. Do you like how this sounds?`;
      $('drawer-backdrop').classList.remove('open');
      await startWallLiveCall({ wokenByVoice: false, initialPrompt: sample });
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '🔊 Test stem'; }
    }
  };

  $('cfg-save-btn').onclick = async () => {
    if (!draftConfig) return;
    draftConfig.title = ($('cfg-title').value || 'Gezinsbord').trim();
    draftConfig.wall_as_default_kiosk = $('cfg-default-kiosk').checked;
    draftConfig.screensaver_after_minutes = parseInt($('cfg-screensaver').value || '0', 10);
    await savePartialConfig(draftConfig); $('drawer-backdrop').classList.remove('open');
  };
  $('native-open-setup').onclick = () => { if (window.EvaDisplayNative && typeof window.EvaDisplayNative.openSetup === 'function') window.EvaDisplayNative.openSetup(); };
  $('event-modal-close').onclick = () => $('event-modal').classList.remove('open');
  $('event-modal-cancel').onclick = () => $('event-modal').classList.remove('open');
  $('event-modal-save').onclick = async () => {
    const title = ($('evt-title').value || '').trim(), date = $('evt-date').value || '';
    if (!title || !date) return;
    await mutateEvent({ action: 'add', title, date, start_time: $('evt-start').value || '', end_time: $('evt-end').value || '', member_id: $('evt-member').value || 'gezin', note: ($('evt-note').value || '').trim() });
    $('event-modal').classList.remove('open');
  };
  /* Boot */
  updateClock(); setInterval(updateClock, 1000);
  fetchSnapshot(false, true).then(() => { wakeEnabled = !isEmbeddedWall && snapshot?.config?.wake_word_enabled !== false; if (wakeEnabled) startWakeWordSentinel(); });
  setInterval(() => { if (!liveWorkFastPollTimer) fetchSnapshot(true, true); }, 8000);
})();
</script>
</body>
</html>
""".replace("/* EVA_WALL_LIGHT_ROOMS */", WALL_LIGHT_ROOMS_JS).replace("/* EVA_WALL_FAMILY_BOARD */", Path(__file__).with_name("wall_family_board.js").read_text(encoding="utf-8"))
