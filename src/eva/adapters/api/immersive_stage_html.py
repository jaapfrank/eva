"""Fullscreen 3D Immersive Awakening Stage (`GET /`) with 6-Step Guided Wizard & Member Welcome (`GET /welkom/{token}`)."""

from __future__ import annotations

IMMERSIVE_STAGE_HTML = """<!doctype html>
<html lang="nl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#050914" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="Eva Pocket" />
  <link rel="icon" type="image/svg+xml" href="/internal/v1/appliance/pocket-icon.svg" />
  <link rel="apple-touch-icon" href="/internal/v1/appliance/pocket-icon.svg" />
  <link rel="manifest" href="/internal/v1/appliance/pocket-manifest.json" />
  <title>Eva — Levende Huisgenoot</title>
  <script src="/internal/v1/appliance/static/eva-voice.js"></script>
  <script type="importmap">
    {
      "imports": {
        "three": "/internal/v1/appliance/stage-assets/three.module.min.js"
      }
    }
  </script>
  <style>
    :root {
      color-scheme: dark;
      --bg: #050914;
      --glass: rgba(10, 18, 36, 0.76);
      --glass-strong: rgba(11, 20, 40, 0.92);
      --border: rgba(148, 163, 184, 0.22);
      --accent: #38bdf8;
      --accent2: #10b981;
      --gold: #f59e0b;
      --rose: #fb7185;
      --text: #f8fafc;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    html, body {
      margin: 0; padding: 0; width: 100vw; height: 100vh; height: 100dvh;
      overflow: hidden; background: var(--bg); color: var(--text);
      font-family: 'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    .aurora-bg {
      position: fixed; inset: 0; z-index: 0; pointer-events: none;
      background:
        radial-gradient(circle at 38% 38%, rgba(56, 189, 248, 0.18), transparent 55%),
        radial-gradient(circle at 50% 86%, rgba(16, 185, 129, 0.11), transparent 48%),
        var(--bg);
      transition: background 0.8s ease;
    }
    body.guest-mode .aurora-bg {
      background:
        radial-gradient(circle at 42% 36%, rgba(245, 158, 11, 0.22), transparent 56%),
        radial-gradient(circle at 50% 86%, rgba(236, 72, 153, 0.12), transparent 50%),
        var(--bg);
    }
    #eva-canvas {
      position: fixed; inset: 0; width: 100vw; height: 100vh; height: 100dvh;
      z-index: 1; display: block;
    }

    /* Top HUD */
    .top-hud {
      position: fixed;
      top: calc(10px + env(safe-area-inset-top, 0px));
      left: calc(12px + env(safe-area-inset-left, 0px));
      right: calc(12px + env(safe-area-inset-right, 0px));
      z-index: 24;
      display: flex; justify-content: space-between; align-items: center;
      flex-wrap: wrap; row-gap: 6px; column-gap: 8px;
      pointer-events: auto; padding-bottom: 2px;
    }
    .top-hud::-webkit-scrollbar { display: none; }
    .hud-group {
      display: flex; flex-wrap: wrap; gap: 5px; align-items: center;
    }
    .pill {
      display: inline-flex; align-items: center; gap: 4px; flex-shrink: 0; white-space: nowrap;
      padding: 5px 9px; border-radius: 999px; font-size: 0.74rem; font-weight: 600;
      color: var(--text); background: var(--glass); border: 1px solid var(--border);
      backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px);
      cursor: pointer; transition: all 0.18s ease; text-decoration: none;
    }
    .pill:hover { border-color: rgba(56, 189, 248, 0.6); transform: translateY(-1px); }
    .pill.static { cursor: default; }
    .pill.static:hover { transform: none; border-color: var(--border); }
    .pill.active-cyan {
      border-color: rgba(56, 189, 248, 0.75);
      background: rgba(8, 51, 78, 0.72);
      color: #e0f2fe;
      box-shadow: 0 0 20px rgba(56, 189, 248, 0.22);
    }
    .pill.active-emerald {
      border-color: rgba(16, 185, 129, 0.75);
      background: rgba(6, 78, 59, 0.68);
      color: #d1fae5;
    }
    .pill.active-guest {
      border-color: rgba(245, 158, 11, 0.85);
      background: rgba(120, 53, 15, 0.76);
      color: #fef3c7;
      box-shadow: 0 0 24px rgba(245, 158, 11, 0.3);
    }
    .dot {
      width: 8px; height: 8px; border-radius: 50%; background: var(--accent2);
      box-shadow: 0 0 10px var(--accent2);
    }
    .dot.warn { background: var(--gold); box-shadow: 0 0 10px var(--gold); }

    /* Reversible "Ik heb je gehoord" Stack */
    .heard-stack {
      position: fixed;
      top: var(--hud-clear-top, calc(54px + env(safe-area-inset-top, 0px)));
      left: calc(14px + env(safe-area-inset-left, 0px));
      z-index: 25; width: min(355px, calc(100vw - 28px));
      display: flex; flex-direction: column; gap: 8px; pointer-events: none;
    }
    .heard-card {
      pointer-events: auto; padding: 12px 14px; border-radius: 16px;
      background: rgba(6, 42, 48, 0.90); border: 1px solid rgba(16, 185, 129, 0.58);
      backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px);
      box-shadow: 0 14px 36px rgba(0, 0, 0, 0.5);
      animation: slideIn 0.25s ease-out;
    }
    @keyframes slideIn {
      from { opacity: 0; transform: translateY(-6px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .heard-head { font-size: 0.79rem; font-weight: 700; color: #6ee7b7; margin-bottom: 3px; }
    .heard-body { font-size: 0.85rem; color: #ecfdf5; line-height: 1.4; }
    .undo-btn {
      margin-top: 7px; padding: 4px 10px; border-radius: 8px;
      border: 1px solid rgba(110, 231, 183, 0.45); background: rgba(2, 24, 28, 0.7);
      color: #a7f3d0; font-size: 0.76rem; font-weight: 600; cursor: pointer;
    }

    /* Right Guided Wizard & Stage Panel */
    .stage-drawer {
      position: fixed;
      top: var(--hud-clear-top, calc(54px + env(safe-area-inset-top, 0px)));
      right: calc(16px + env(safe-area-inset-right, 0px));
      bottom: calc(136px + env(safe-area-inset-bottom, 0px));
      width: min(470px, calc(100vw - 32px));
      z-index: 22; overflow-y: auto; padding: 20px; border-radius: 24px;
      background: var(--glass-strong); border: 1px solid rgba(56, 189, 248, 0.28);
      backdrop-filter: blur(22px); -webkit-backdrop-filter: blur(22px);
      box-shadow: 0 26px 70px rgba(0, 0, 0, 0.62);
    }
    .stage-drawer[hidden] { display: none; }
    .drawer-head {
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
      margin-bottom: 12px;
    }
    .drawer-head h2 { margin: 0; font-size: 1.08rem; letter-spacing: -0.01em; }
    .close-x {
      background: rgba(15, 23, 42, 0.7); border: 1px solid var(--border);
      color: var(--muted); border-radius: 9px; padding: 4px 9px; font-size: 0.85rem; cursor: pointer;
      white-space: nowrap; flex-shrink: 0;
    }
    .close-x:hover { color: #fff; border-color: var(--accent); }

    /* 6-Step Wizard Stepper */
    .wiz-steps {
      display: grid; grid-template-columns: repeat(6, 1fr); gap: 4px; margin-bottom: 14px;
    }
    .wiz-step-pill {
      padding: 6px 2px; border-radius: 9px; border: 1px solid var(--border);
      background: rgba(15, 23, 42, 0.65); color: var(--muted);
      font-size: 0.69rem; font-weight: 700; text-align: center; cursor: pointer;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .wiz-step-pill.active {
      border-color: var(--accent); background: rgba(14, 65, 102, 0.72); color: #fff;
    }
    .wiz-step-pill.done {
      border-color: rgba(16, 185, 129, 0.5); color: #6ee7b7;
    }

    .card-sec {
      padding: 13px 14px; border-radius: 16px; margin-bottom: 11px;
      background: rgba(15, 23, 42, 0.62); border: 1px solid var(--border);
    }
    .badge-ok {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 5px 10px; border-radius: 999px; font-size: 0.78rem; font-weight: 700;
      background: rgba(6, 78, 59, 0.65); border: 1px solid rgba(16, 185, 129, 0.55); color: #a7f3d0;
    }
    .badge-info {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 5px 10px; border-radius: 999px; font-size: 0.78rem; font-weight: 600;
      background: rgba(8, 47, 73, 0.68); border: 1px solid rgba(56, 189, 248, 0.45); color: #bae6fd;
    }

    .field { margin-bottom: 10px; }
    .field label { display: block; font-size: 0.8rem; font-weight: 600; color: #cbd5e1; margin-bottom: 4px; }
    .field input, .field select {
      width: 100%; padding: 9px 12px; border-radius: 10px;
      background: rgba(2, 6, 23, 0.78); border: 1px solid var(--border);
      color: var(--text); font-size: 0.88rem;
    }
    .check-row {
      display: flex; align-items: center; gap: 8px; font-size: 0.83rem; color: #e2e8f0; margin: 8px 0; cursor: pointer;
    }

    .btn-primary {
      display: inline-flex; align-items: center; justify-content: center; gap: 8px;
      width: 100%; padding: 12px 16px; border-radius: 12px; border: none;
      background: linear-gradient(135deg, #38bdf8, #10b981);
      color: #04101d; font-weight: 700; font-size: 0.91rem; cursor: pointer;
      transition: transform 0.14s ease, opacity 0.14s;
    }
    .btn-primary:hover { transform: translateY(-1px); }
    .btn-primary:disabled { opacity: 0.52; cursor: wait; transform: none; }
    .btn-ghost {
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      padding: 9px 13px; border-radius: 11px; border: 1px solid var(--border);
      background: rgba(15, 23, 42, 0.72); color: var(--text); font-size: 0.82rem;
      font-weight: 600; cursor: pointer; text-decoration: none;
    }
    .btn-ghost:hover { border-color: var(--accent); }
    .wiz-nav {
      display: flex; justify-content: space-between; gap: 8px; margin-top: 14px; padding-top: 12px;
      border-top: 1px solid var(--border);
    }

    /* Character Spheres */
    .spheres-grid {
      display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin: 8px 0 12px;
    }
    .sphere-btn {
      display: flex; flex-direction: column; align-items: flex-start; gap: 4px;
      padding: 11px; border-radius: 14px; border: 1px solid var(--border);
      background: rgba(15, 23, 42, 0.68); color: var(--text); text-align: left; cursor: pointer;
    }
    .sphere-btn.selected {
      border-color: var(--accent); background: rgba(14, 58, 92, 0.62);
      box-shadow: 0 0 18px rgba(56, 189, 248, 0.22);
    }
    .sphere-dot { width: 18px; height: 18px; border-radius: 50%; box-shadow: 0 0 12px currentColor; }
    .sphere-title { font-size: 0.82rem; font-weight: 700; }
    .sphere-sub { font-size: 0.73rem; color: var(--muted); line-height: 1.3; }

    .list-item {
      display: flex; justify-content: space-between; align-items: flex-start; gap: 8px;
      padding: 9px 11px; border-radius: 11px; margin-bottom: 7px;
      background: rgba(15, 23, 42, 0.68); border: 1px solid var(--border); font-size: 0.83rem;
      word-break: break-word; overflow-wrap: anywhere;
    }
    .list-item > span:first-child {
      flex: 1; min-width: 0; line-height: 1.42;
    }
    .qr-box {
      margin-top: 10px; padding: 12px; border-radius: 14px;
      background: #ffffff; color: #0f172a; text-align: center;
    }
    .qr-box svg { width: 176px; height: 176px; max-width: 100%; display: block; margin: 0 auto; }

    /* Eva's Spoken Subtitle Bubble (shifts left on wide screens when Drawer or Spatial Stage is open) */
    .speech-halo {
      position: fixed; left: 50%; transform: translateX(-50%);
      bottom: calc(108px + env(safe-area-inset-bottom, 0px));
      z-index: 15; width: min(620px, 90vw); pointer-events: auto;
      text-align: center; transition: left 0.38s cubic-bezier(0.22, 1, 0.36, 1), width 0.38s ease;
    }
    body.drawer-open .speech-halo {
      left: calc((100vw - 490px) / 2);
      width: min(520px, calc(100vw - 530px));
    }
    body.spatial-open:not(.drawer-open) .speech-halo {
      left: calc((100vw - 430px) / 2);
      width: min(540px, calc(100vw - 470px));
    }
    .speech-bubble {
      display: inline-block; padding: 12px 18px; border-radius: 20px;
      max-height: 168px; overflow-y: auto; scrollbar-width: thin;
      background: linear-gradient(155deg, rgba(8, 17, 36, 0.88), rgba(6, 26, 44, 0.84));
      border: 1px solid rgba(56, 189, 248, 0.34);
      backdrop-filter: blur(22px); -webkit-backdrop-filter: blur(22px);
      box-shadow: 0 20px 52px rgba(0, 0, 0, 0.52), inset 0 1px 0 rgba(255, 255, 255, 0.08);
      font-size: 0.91rem; line-height: 1.48; color: #f8fafc;
    }

    /* Command Center Popover (⌘K / Regie) */
    .cmd-popover {
      position: fixed;
      top: calc(52px + env(safe-area-inset-top, 0px));
      right: calc(14px + env(safe-area-inset-right, 0px));
      z-index: 30;
      width: min(360px, calc(100vw - 28px));
      padding: 14px;
      border-radius: 20px;
      background: rgba(9, 17, 34, 0.95);
      border: 1px solid rgba(56, 189, 248, 0.36);
      backdrop-filter: blur(24px); -webkit-backdrop-filter: blur(24px);
      box-shadow: 0 26px 68px rgba(0, 0, 0, 0.68);
      animation: slideIn 0.18s ease-out;
    }
    .cmd-grid {
      display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 7px; margin-top: 8px;
    }
    .cmd-grid .pill {
      justify-content: flex-start; padding: 9px 10px; border-radius: 12px;
      font-size: 0.78rem; width: 100%; min-width: 0; overflow: hidden; text-overflow: ellipsis;
      background: rgba(15, 23, 42, 0.78);
    }
    .cmd-grid .pill > span {
      min-width: 0; overflow: hidden; text-overflow: ellipsis;
    }
    .mobile-only { display: none; }
    .mob-quick-strip { display: none; }
    .transcript-panel[hidden], .atelier-modal[hidden], .cmd-popover[hidden], .spatial-stage[hidden] {
      display: none !important;
    }

    /* Right Generative Spatial Card Stage */
    .spatial-stage {
      position: fixed;
      top: var(--hud-clear-top, calc(56px + env(safe-area-inset-top, 0px)));
      right: calc(16px + env(safe-area-inset-right, 0px));
      bottom: calc(128px + env(safe-area-inset-bottom, 0px));
      width: min(412px, calc(100vw - 32px));
      z-index: 20;
      overflow-y: auto;
      display: flex; flex-direction: column; gap: 11px;
      padding-right: 3px;
      scrollbar-width: thin;
    }
    body.drawer-open .spatial-stage { display: none !important; }
    .spatial-card {
      padding: 15px 16px; border-radius: 20px;
      background: linear-gradient(160deg, rgba(11, 21, 42, 0.88), rgba(7, 15, 31, 0.92));
      border: 1px solid rgba(148, 163, 184, 0.24);
      backdrop-filter: blur(22px); -webkit-backdrop-filter: blur(22px);
      box-shadow: 0 18px 48px rgba(0, 0, 0, 0.48), inset 0 1px 0 rgba(255, 255, 255, 0.06);
      animation: slideIn 0.26s ease-out;
    }
    .spatial-card.accent-cyan { border-color: rgba(56, 189, 248, 0.45); }
    .spatial-card.accent-emerald { border-color: rgba(16, 185, 129, 0.48); }
    .spatial-card.accent-amber { border-color: rgba(245, 158, 11, 0.56); background: linear-gradient(160deg, rgba(45, 26, 10, 0.88), rgba(16, 18, 32, 0.92)); }
    .spatial-card.accent-violet { border-color: rgba(168, 85, 247, 0.48); }
    .sp-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; margin-bottom: 6px; }
    .sp-title { font-size: 0.92rem; font-weight: 700; color: #f8fafc; letter-spacing: -0.01em; }
    .sp-sub { font-size: 0.79rem; color: #cbd5e1; line-height: 1.42; margin-bottom: 9px; }
    .sp-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 7px; margin-bottom: 9px; }
    .sp-metric {
      padding: 9px 10px; border-radius: 13px;
      background: rgba(15, 23, 42, 0.75); border: 1px solid rgba(148, 163, 184, 0.18);
    }
    .sp-metric-lbl { font-size: 0.7rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }
    .sp-metric-val { font-size: 1.02rem; font-weight: 800; color: #e0f2fe; margin-top: 2px; }
    .sp-metric-hint { font-size: 0.69rem; color: #94a3b8; margin-top: 1px; }
    .sp-item {
      display: flex; align-items: flex-start; gap: 9px; padding: 8px 10px; border-radius: 12px;
      background: rgba(15, 23, 42, 0.62); border: 1px solid rgba(148, 163, 184, 0.16);
      margin-bottom: 6px; cursor: pointer; transition: border-color 0.15s ease, background 0.15s ease;
    }
    .sp-item:hover { border-color: rgba(56, 189, 248, 0.48); background: rgba(14, 38, 66, 0.55); }
    .sp-item.done { opacity: 0.62; }
    .sp-item.done .sp-item-txt { text-decoration: line-through; }
    .sp-check {
      width: 18px; height: 18px; border-radius: 6px; flex-shrink: 0; margin-top: 1px;
      border: 1.5px solid rgba(56, 189, 248, 0.6); display: flex; align-items: center; justify-content: center;
      font-size: 0.72rem; color: #04131f; background: transparent;
    }
    .sp-item.done .sp-check { background: var(--accent2); border-color: var(--accent2); }
    .sp-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
    .sp-act-btn {
      padding: 6px 11px; border-radius: 999px; border: 1px solid rgba(56, 189, 248, 0.45);
      background: rgba(8, 47, 73, 0.65); color: #e0f2fe; font-size: 0.75rem; font-weight: 600; cursor: pointer;
    }
    .sp-act-btn:hover { background: rgba(14, 116, 144, 0.75); color: #fff; }
    .atelier-inline-frame {
      width: 100%; height: 228px; border: 1px solid rgba(56, 189, 248, 0.34);
      border-radius: 14px; background: #060d1f; display: block; margin: 6px 0 8px;
    }
    .browser-shot-img {
      width: 100%; max-height: 186px; object-fit: cover; object-position: top center;
      border-radius: 13px; border: 1px solid rgba(56, 189, 248, 0.36);
      background: #040915; display: block; margin: 6px 0 8px; cursor: zoom-in;
    }

    /* Full-Screen / Split-View Interactive Atelier & Live Browser Studio Modal */
    .atelier-modal {
      position: fixed;
      inset: calc(10px + env(safe-area-inset-top, 0px)) 14px calc(14px + env(safe-area-inset-bottom, 0px)) 14px;
      z-index: 48;
      display: flex; flex-direction: column;
      border-radius: 24px;
      background: rgba(6, 12, 26, 0.98);
      border: 1px solid rgba(56, 189, 248, 0.48);
      backdrop-filter: blur(28px); -webkit-backdrop-filter: blur(28px);
      box-shadow: 0 32px 90px rgba(0, 0, 0, 0.82);
      overflow: hidden;
      animation: slideIn 0.2s ease-out;
    }
    .spatial-seg-bar {
      display: flex; gap: 3px; padding: 4px; border-radius: 999px;
      background: rgba(7, 13, 28, 0.98); border: 1px solid rgba(148, 163, 184, 0.26);
      box-shadow: 0 8px 18px rgba(4, 9, 21, 0.88);
      position: sticky; top: 0; z-index: 5; overflow-x: auto; scrollbar-width: none;
    }
    .spatial-seg-bar::-webkit-scrollbar { display: none; }
    .spatial-seg-btn {
      flex: 1; padding: 5px 6px; border-radius: 999px; border: none;
      background: transparent; color: #94a3b8; font-size: 0.71rem; font-weight: 700;
      cursor: pointer; white-space: nowrap; transition: all 0.16s ease;
    }
    .spatial-seg-btn.active {
      background: rgba(14, 65, 102, 0.85); color: #e0f2fe;
      box-shadow: 0 0 14px rgba(56, 189, 248, 0.24);
    }
    .atelier-topbar {
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
      padding: 11px 16px; border-bottom: 1px solid rgba(148, 163, 184, 0.2);
      background: rgba(10, 19, 38, 0.9); flex-wrap: wrap;
    }
    .atelier-tabs {
      display: flex; align-items: center; gap: 6px; overflow-x: auto; flex: 1; min-width: 0; max-width: 100%; scrollbar-width: none;
    }
    .atelier-tabs .pill {
      max-width: 215px; overflow: hidden; text-overflow: ellipsis;
    }
    .atelier-tabs::-webkit-scrollbar { display: none; }
    .atelier-stage-body {
      flex: 1; position: relative; min-height: 0; background: #050b18;
      display: flex; flex-direction: column;
    }
    .atelier-stage-body iframe {
      flex: 1; width: 100%; height: 100%; border: none; background: #071022;
    }
    .atelier-footbar {
      display: flex; align-items: center; gap: 8px; padding: 9px 14px;
      border-top: 1px solid rgba(148, 163, 184, 0.18);
      background: rgba(10, 19, 38, 0.92);
    }

    /* Expandable Rich Conversation Transcript Panel */
    .transcript-panel {
      position: fixed; left: 50%; transform: translateX(-50%);
      bottom: calc(126px + env(safe-area-inset-bottom, 0px));
      z-index: 21; width: min(680px, calc(100vw - 28px));
      max-height: min(52vh, 420px); overflow-y: auto;
      padding: 14px 16px; border-radius: 22px;
      background: rgba(8, 15, 32, 0.94); border: 1px solid rgba(56, 189, 248, 0.35);
      backdrop-filter: blur(24px); -webkit-backdrop-filter: blur(24px);
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.68);
    }
    body.spatial-open:not(.drawer-open) .transcript-panel {
      left: calc((100vw - 430px) / 2);
      width: min(580px, calc(100vw - 470px));
    }
    .tr-msg { margin-bottom: 10px; padding: 9px 12px; border-radius: 14px; font-size: 0.85rem; line-height: 1.48; white-space: pre-wrap; }
    .tr-msg.user { background: rgba(14, 65, 102, 0.45); border: 1px solid rgba(56, 189, 248, 0.28); color: #e0f2fe; margin-left: 36px; }
    .tr-msg.eva { background: rgba(15, 23, 42, 0.82); border: 1px solid rgba(16, 185, 129, 0.28); color: #f1f5f9; margin-right: 24px; }

    /* Bottom Living Conversation Dock */
    .bottom-dock {
      position: fixed; left: 50%; transform: translateX(-50%);
      bottom: calc(12px + env(safe-area-inset-bottom, 0px));
      z-index: 23; width: min(740px, calc(100vw - 24px));
      display: flex; flex-direction: column; gap: 6px;
      transition: left 0.38s cubic-bezier(0.22, 1, 0.36, 1), width 0.38s ease;
    }
    body.drawer-open .bottom-dock {
      left: calc((100vw - 490px) / 2);
      width: min(590px, calc(100vw - 510px));
    }
    body.spatial-open:not(.drawer-open) .bottom-dock {
      left: calc((100vw - 430px) / 2);
      width: min(610px, calc(100vw - 460px));
    }
    .chips-row {
      display: flex; flex-wrap: nowrap; justify-content: flex-start; gap: 6px;
      width: max-content; max-width: 100%; margin: 0 auto;
      overflow-x: auto; scrollbar-width: none; padding: 0 4px 2px;
    }
    .chips-row::-webkit-scrollbar { display: none; }
    .chip {
      flex: 0 0 auto; padding: 5px 11px; border-radius: 999px;
      background: rgba(11, 20, 40, 0.80); border: 1px solid var(--border);
      color: #cbd5e1; font-size: 0.74rem; cursor: pointer; white-space: nowrap;
      backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
      transition: all 0.16s ease;
    }
    .chip:hover { border-color: var(--accent); color: #fff; transform: translateY(-1px); }

    .input-bar {
      display: flex; align-items: center; gap: 7px; padding: 7px 9px;
      border-radius: 999px; background: var(--glass-strong);
      border: 1px solid rgba(148, 163, 184, 0.30);
      box-shadow: 0 18px 48px rgba(0, 0, 0, 0.55);
    }
    .mic-btn {
      width: 40px; height: 40px; border-radius: 50%; border: 1px solid transparent; flex-shrink: 0;
      background: linear-gradient(135deg, #0ea5e9, #10b981); color: #04131f;
      font-size: 1.05rem; cursor: pointer; display: flex; align-items: center; justify-content: center;
      transition: transform 0.15s ease, box-shadow 0.15s ease;
    }
    .mic-btn:hover { transform: scale(1.04); }
    .mic-btn.recording {
      background: linear-gradient(135deg, #f43f5e, #f59e0b); color: #fff;
      animation: pulseMic 1.1s ease-in-out infinite;
    }
    .mic-btn.vision-active {
      background: linear-gradient(135deg, #10b981, #38bdf8) !important;
      color: #04131f !important;
      box-shadow: 0 0 18px rgba(16, 185, 129, 0.55);
    }
    @keyframes pulseMic {
      0%, 100% { transform: scale(1); }
      50% { transform: scale(1.09); }
    }
    .talk-input {
      flex: 1; background: transparent; border: none; outline: none;
      color: var(--text); font-size: 0.93rem; padding: 5px 4px; min-width: 0;
    }
    .send-btn {
      padding: 9px 16px; border-radius: 999px;
      background: linear-gradient(135deg, rgba(56, 189, 248, 0.28), rgba(16, 185, 129, 0.24));
      border: 1px solid rgba(56, 189, 248, 0.52);
      color: #e0f2fe; font-weight: 700; font-size: 0.84rem; cursor: pointer;
    }

    @media (max-width: 1120px) {
      .top-hud { flex-wrap: wrap; }
      .hud-group { flex-wrap: wrap; }
      .wiz-steps { grid-template-columns: repeat(3, 1fr); }
      .chips-row { gap: 4px; padding: 0 2px 2px; }
      .chip { padding: 4px 8px; font-size: 0.70rem; }
    }
    @media (max-width: 1120px) and (min-width: 761px) {
      .stage-drawer, .spatial-stage {
        right: 12px; width: min(352px, 42vw);
        bottom: calc(122px + env(safe-area-inset-bottom, 0px));
      }
      body.drawer-open .speech-halo,
      body.spatial-open:not(.drawer-open) .speech-halo,
      body.spatial-open:not(.drawer-open) .transcript-panel {
        left: calc((100vw - min(368px, 44vw)) / 2);
        width: calc(100vw - min(392px, 47vw));
      }
      body.drawer-open .bottom-dock,
      body.spatial-open:not(.drawer-open) .bottom-dock {
        left: calc((100vw - min(368px, 44vw)) / 2);
        width: calc(100vw - min(388px, 46vw));
      }
    }
    @media (max-width: 760px) {
      .hide-mobile { display: none !important; }
      .mobile-only { display: inline-flex; }
      .top-hud {
        top: calc(8px + env(safe-area-inset-top, 0px));
        left: calc(8px + env(safe-area-inset-left, 0px));
        right: calc(8px + env(safe-area-inset-right, 0px));
        flex-wrap: nowrap; gap: 5px; align-items: center;
      }
      .hud-group { flex-wrap: nowrap; gap: 4px; min-width: 0; }
      .top-hud .pill { padding: 5px 8px; font-size: 0.72rem; }
      #hud-pulse-tag, #btn-wizard, #btn-wake-sentinel, #btn-audio-toggle, #hud-bg-status { display: none !important; }
      #hud-speaker-pill:not([hidden]) {
        display: inline-flex; max-width: 44vw; overflow: hidden; text-overflow: ellipsis;
        white-space: nowrap; font-size: 0.68rem; padding: 4px 7px;
      }
      body:not(.guest-mode) #btn-guest-mode { display: none !important; }
      body.guest-mode #cmd-hud-lbl { display: none; }

      .mob-quick-strip {
        display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px;
        margin: 8px 0 4px; padding-bottom: 8px; border-bottom: 1px solid var(--border);
      }
      .mob-quick-strip .pill {
        justify-content: center; padding: 7px 6px; border-radius: 11px; font-size: 0.73rem;
        min-width: 0; overflow: hidden; text-overflow: ellipsis;
      }
      .cmd-popover {
        left: 8px; right: 8px; width: auto;
        max-height: calc(100dvh - var(--hud-clear-top, 50px) - 104px);
        overflow-y: auto; padding: 12px; border-radius: 18px;
      }

      #btn-screen-share, .chip[data-action="screen-copilot"] { display: none !important; }
      .bottom-dock,
      body.drawer-open .bottom-dock,
      body.spatial-open:not(.drawer-open) .bottom-dock {
        left: 8px; right: 8px; width: auto; transform: none;
        bottom: calc(8px + env(safe-area-inset-bottom, 0px)); gap: 5px;
      }
      .chips-row { gap: 5px; padding: 0 2px 1px; max-width: 100%; }
      .chip { padding: 4px 8px; font-size: 0.69rem; }
      .input-bar { gap: 5px; padding: 5px 6px; width: 100%; max-width: 100%; min-width: 0; }
      #btn-mic { width: 36px; height: 36px; font-size: 0.98rem; }
      #btn-cam-look, #btn-transcript-toggle { width: 32px; height: 32px; font-size: 0.85rem; }
      .talk-input { font-size: 0.80rem; padding: 4px 2px; }
      .send-btn { padding: 7px 11px; font-size: 0.78rem; white-space: nowrap; flex-shrink: 0; }

      .speech-halo {
        left: 11px; right: 11px; width: auto; transform: none;
        bottom: calc(96px + env(safe-area-inset-bottom, 0px));
      }
      .speech-bubble {
        padding: 9px 13px; font-size: 0.84rem; line-height: 1.42; max-height: 112px; border-radius: 16px;
      }
      body.drawer-open .speech-halo,
      body.spatial-open:not(.drawer-open) .speech-halo {
        display: none !important;
      }

      .stage-drawer, .spatial-stage {
        left: 8px; right: 8px; width: auto;
        top: var(--hud-clear-top, calc(50px + env(safe-area-inset-top, 0px)));
        bottom: calc(98px + env(safe-area-inset-bottom, 0px));
      }
      .stage-drawer { padding: 13px 14px; border-radius: 18px; }
      .drawer-head { margin-bottom: 9px; }
      .drawer-head h2 { font-size: 0.95rem; line-height: 1.25; }
      .card-sec { padding: 10px 11px; margin-bottom: 9px; }
      .integ-tabs-row {
        flex-wrap: nowrap !important; overflow-x: auto; scrollbar-width: none; padding-bottom: 4px;
      }
      .integ-tabs-row::-webkit-scrollbar { display: none; }

      .spatial-seg-bar { align-items: center; gap: 4px; padding: 4px 5px; background: rgba(7, 14, 30, 0.97); z-index: 4; }
      body.drawer-open .heard-stack,
      body.spatial-open:not(.drawer-open) .heard-stack {
        top: auto; left: 10px; right: 10px; width: auto;
        bottom: calc(98px + env(safe-area-inset-bottom, 0px));
      }
      .spatial-seg-btn { padding: 6px 5px; font-size: 0.70rem; }
      .spatial-close-mob {
        width: 27px; height: 27px; border-radius: 50%; border: 1px solid rgba(148, 163, 184, 0.34);
        background: rgba(15, 23, 42, 0.92); color: #e2e8f0; font-size: 0.76rem;
        align-items: center; justify-content: center; flex-shrink: 0; cursor: pointer;
      }
      .spatial-card { padding: 12px 13px; border-radius: 17px; }
      .atelier-inline-frame { display: none !important; }

      .atelier-modal {
        inset: calc(6px + env(safe-area-inset-top, 0px)) 6px calc(6px + env(safe-area-inset-bottom, 0px)) 6px;
        border-radius: 18px;
      }
      .atelier-topbar { padding: 8px 10px; gap: 6px; }
      .atelier-topbar-actions { width: 100%; justify-content: space-between; order: 1; }
      .atelier-tabs { flex: 1 1 100%; order: 2; }
      .atelier-footbar { padding: 7px 9px; gap: 6px; }
      #atelier-footbar-label { display: none !important; }

      .transcript-panel:not([hidden]),
      body.spatial-open:not(.drawer-open) .transcript-panel:not([hidden]) {
        left: 8px; right: 8px; width: auto; transform: none;
        top: var(--hud-clear-top, calc(50px + env(safe-area-inset-top, 0px)));
        bottom: calc(98px + env(safe-area-inset-bottom, 0px));
        max-height: none; display: flex; flex-direction: column;
        padding: 12px 13px; border-radius: 18px;
      }
      #transcript-list { flex: 1; overflow-y: auto; }
    }
    @media (max-width: 560px) {
      .spheres-grid, .uv-two-col { grid-template-columns: 1fr !important; }
    }
    @media (max-width: 760px) and (max-height: 480px) {
      #context-chips-row { display: none !important; }
      .bottom-dock,
      body.drawer-open .bottom-dock,
      body.spatial-open:not(.drawer-open) .bottom-dock { bottom: 5px; }
      .speech-halo { bottom: 56px; }
      .speech-bubble { max-height: 64px; padding: 7px 11px; font-size: 0.79rem; }
      .stage-drawer, .spatial-stage, .transcript-panel:not([hidden]) { bottom: 56px !important; }
    }

    /* 21.5" UniFi Connect Wall-Display Kiosk Mode (/?kiosk=1) */
    body.kiosk-mode #btn-wizard,
    body.kiosk-mode #btn-command-hub,
    body.kiosk-mode #btn-screen-share,
    body.kiosk-mode a[href="/beheer"] {
      display: none !important;
    }
    body.kiosk-mode .pill {
      padding: 9px 15px; font-size: 0.88rem;
    }
    body.kiosk-mode .speech-bubble {
      font-size: 1.14rem; padding: 16px 24px;
    }
    body.kiosk-mode .mic-btn {
      width: 48px; height: 48px; font-size: 1.25rem;
    }

    #pocket-private-panel[hidden], #pocket-private-panel [hidden] { display: none !important; }
    /* Unified Eva Pocket Mobile Mode (/?pocket=1) */
    body.pocket-mode #btn-main-display,
    body.pocket-mode #btn-screen-share,
    body.pocket-mode .chip[data-action="screen-copilot"],
    body.pocket-mode a[href="/beheer"] {
      display: none !important;
    }

    #eva-subtitle:empty {
      display: none !important;
    }
    .live-task-float {
      position: fixed;
      left: 50%;
      transform: translateX(-50%);
      bottom: calc(134px + env(safe-area-inset-bottom, 0px));
      width: min(540px, calc(100vw - 24px));
      z-index: 26;
      padding: 10px 13px;
      border-radius: 15px;
      background: rgba(8, 25, 48, 0.93);
      border: 1px solid rgba(56, 189, 248, 0.62);
      box-shadow: 0 14px 36px rgba(0, 0, 0, 0.55);
      backdrop-filter: blur(16px);
      cursor: pointer;
    }
    @media (max-width: 760px) {
      .live-task-float {
        left: 10px;
        right: 10px;
        width: auto;
        transform: none;
        bottom: calc(104px + env(safe-area-inset-bottom, 0px));
      }
    }
  </style>
</head>
<body>
  <div class="aurora-bg"></div>
  <canvas id="eva-canvas"></canvas>

  <!-- Minimalist Ambient Top HUD -->
  <header class="top-hud">
    <div class="hud-group">
      <button type="button" class="pill active-cyan" id="btn-organism-pulse" title="Bekijk Eva's levende bewustzijn, homeostase &amp; proactieve voorstellen">
        <span class="dot" id="hud-dot"></span>
        <span id="hud-eva-name">Eva</span>
        <span id="hud-pulse-tag" style="opacity:0.82; font-weight:500; padding-left:4px; border-left:1px solid rgba(148,163,184,0.28);">Warm &amp; betrokken</span>
      </button>
      <span class="pill static" id="kiosk-clock" hidden></span>
      <a href="/wand" class="pill active-cyan" id="btn-wall-dashboard" style="text-decoration:none;" title="Schakel met 1 tik naar het aanpasbare Gezins-Hoofdscherm (agenda, boodschappen, weer, timers &amp; lampen)">
        📅 <span>Wandscherm</span>
      </a>
      <button type="button" class="pill active-cyan" id="btn-wizard" title="Open de 6-staps Kennismakings-Wizard">
        🪄 <span id="wiz-hud-label">Kennismakings-Wizard</span>
      </button>
      <button type="button" class="pill" id="btn-guest-mode" title="Scherm privézaken direct af als er visite is">
        🥂 <span id="guest-mode-label">Visite</span>
      </button>
      <span class="pill static active-emerald" id="hud-speaker-pill" hidden></span>
      <span class="pill static active-cyan" id="hud-bg-status" hidden>⏳ Eva activeert kern…</span>
    </div>
    <div class="hud-group">
      <button type="button" class="pill" id="btn-wake-sentinel" title="100% lokale 'Hé Eva' waker: luistert zonder openstaande cloud-verbinding">
        👂 <span id="wake-sentinel-label">Hé Eva</span>
      </button>
      <button type="button" class="pill active-emerald" id="btn-live-call" title="Start of stop een doorlopend handsfree gesprek met Eva">
        🎙️ <span id="live-call-label">Live Gesprek</span>
      </button>
      <button type="button" class="pill active-cyan" id="btn-tasks-hud" title="Bekijk live met welke opdrachten Eva bezig is en wat de uitkomsten zijn">
        📋 <span id="tasks-hud-label">Opdrachten</span>
      </button>
      <button type="button" class="pill active-cyan" id="btn-spatial-toggle" title="Toon of verberg Eva's interactieve ruimtelijke kaarten &amp; gezinsbord">
        🗂️ <span id="spatial-hud-label">Podiumkaarten</span>
      </button>
      <button type="button" class="pill active-cyan" id="btn-audio-toggle" title="Zet Eva's stemgeluid aan of stil">
        🔊 <span id="audio-label">Stem aan</span>
      </button>
      <button type="button" class="pill" id="btn-command-hub" title="Open Regie, Koppelingen, Gezin &amp; Instellingen (Ctrl+K)">
        🎛️ <span id="cmd-hud-lbl">Regie</span>
      </button>
    </div>
  </header>

  <!-- Unified Command & Settings Popover (keeps main stage 100% clutter-free!) -->
  <div class="cmd-popover" id="command-hub-popover" hidden>
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px; gap:8px;">
      <strong style="font-size:0.84rem; color:#e0f2fe;">🎛️ Eva Regie &amp; Instellingen</strong>
      <span class="hide-mobile" style="font-size:0.7rem; color:var(--muted);">Esc / Ctrl+K</span>
      <button type="button" class="close-x mobile-only" id="btn-close-cmd-pop" style="padding:3px 8px; font-size:0.76rem;">Sluit ✕</button>
    </div>
    <div class="mob-quick-strip">
      <button type="button" class="pill" id="mob-btn-wake">👂 <span id="mob-wake-lbl">Hé Eva</span></button>
      <button type="button" class="pill active-cyan" id="mob-btn-audio">🔊 <span id="mob-audio-lbl">Stem aan</span></button>
      <button type="button" class="pill" id="mob-btn-guest">🥂 <span id="mob-guest-lbl">Visite</span></button>
    </div>
    <details id="pocket-private-panel" hidden>
      <summary>Privé op deze telefoon</summary>
      <p id="pocket-private-status" role="status" aria-live="polite"></p>
      <button type="button" class="pill" id="pocket-private-begin" hidden>Maak bevestigingscode</button>
      <p id="pocket-private-instructions" hidden>Plak dit alleen in je eigen privéchat met Eva in Telegram:</p>
      <code id="pocket-private-command" style="overflow-wrap:anywhere" hidden></code>
      <button type="button" class="pill" id="pocket-private-copy" hidden>Kopieer opdracht</button>
    </details>
    <div class="cmd-grid">
      <button type="button" class="pill" id="btn-smart-home" title="Koppel UniFi, Protect, Agenda, E-mail, Home Assistant of bekijk Eva's eigen vaardigheden">
        🔌 <span id="ha-hud-label">Koppelingen &amp; Kluis</span>
      </button>
      <button type="button" class="pill" id="btn-voice-engine" title="Kies tussen GPT Realtime 2.1, GPT Realtime 2.1 Mini of Gemini 3.8 Live">
        ⚡ <span id="voice-engine-label">gpt-realtime-2.1</span>
      </button>
      <button type="button" class="pill" id="btn-family">
        👨‍👩‍👧 Gezin &amp; Lola QR
      </button>
      <button type="button" class="pill" id="btn-rules" title="Pas Eva's karakter, spreektoon, humor en huisafspraken op elk moment aan">
        ✨ Karakter &amp; Regels <span id="rules-count">(0)</span>
      </button>
      <button type="button" class="pill" id="btn-main-display" title="Stel je UniFi Connect Display in als Gezins-Hoofdscherm">
        🖥️ Hoofdscherm
      </button>
      <button type="button" class="pill" id="btn-hud-update" title="Controleer op nieuwe versie &amp; werk Eva met 1 klik bij">
        ⬆️ <span id="hud-update-label">Update</span>
      </button>
      <button type="button" class="pill" id="btn-hud-reload-page" title="Herlaad dit scherm zonder opnieuw opstarten">
        🔄 <span>Herlaad scherm</span>
      </button>
      <button type="button" class="pill" id="btn-hud-restart-services" title="Herstart Eva's services (Core, Gateway, Worker, Telegram &amp; Wizard) netjes">
        🛠️ <span>Herstart services</span>
      </button>
      <button type="button" class="pill" id="btn-hud-web-push" title="Schakel Eva Pocket pushmeldingen in voor iPhone (iOS 16.4+) &amp; Android">
        🔔 <span id="hud-web-push-label">Meldingen</span>
      </button>
      <button type="button" class="pill" id="btn-cmd-open-wizard">
        🪄 Setup-Wizard
      </button>
      <button type="button" class="pill" id="btn-avatar-mode-toggle" title="Wissel tussen de volumetrische Levende Entiteit en de klassieke 3D-avatar">
        ✨ <span id="avatar-mode-label">Vorm: Entiteit</span>
      </button>
      <button type="button" class="pill" id="btn-open-atelier-hub" title="Open Eva's Creatie-Atelier &amp; Eigen Browser op groot scherm">
        🎨 <span>Creatie-Atelier</span>
      </button>
      <a href="/beheer" class="pill" title="Back-ups &amp; geavanceerd systeemoverzicht">
        ⚙ Motorkap
      </a>
    </div>
  </div>
  <audio id="rt-remote-audio" autoplay playsinline hidden></audio>
  <video id="astra-vision-video" autoplay playsinline muted hidden></video>
  <div id="wall-live-overlay" style="position:fixed;inset:0;z-index:95;background:#050914;display:none;flex-direction:column;">
    <button type="button" class="pill active-cyan" id="wall-live-back" style="position:fixed;top:14px;right:14px;z-index:96;box-shadow:0 8px 24px rgba(0,0,0,0.5);">✨ Terug naar 3D Eva (Live actief)</button>
    <iframe id="wall-live-iframe" title="Eva Wandscherm Live" style="border:0;width:100%;height:100%;flex:1;background:#050914;"></iframe>
  </div>

  <!-- Full-Screen Interactive Atelier & Live Browser Studio Modal -->
  <section class="atelier-modal" id="atelier-modal" hidden>
    <div class="atelier-topbar">
      <div class="atelier-tabs" id="atelier-tabs"></div>
      <div class="atelier-topbar-actions" style="display:flex; align-items:center; gap:6px; flex-shrink:0;">
        <strong class="mobile-only" style="font-size:0.8rem; color:#bae6fd; margin-right:auto;">🎨 Eva Studio</strong>
        <a href="#" target="_blank" rel="noopener" class="btn-ghost" id="atelier-open-ext" style="padding:5px 9px; font-size:0.75rem; white-space:nowrap;">↗ <span class="hide-mobile">Nieuw tabblad</span><span class="mobile-only">Open</span></a>
        <a href="#" class="btn-ghost" id="atelier-download-link" style="padding:5px 9px; font-size:0.75rem; white-space:nowrap;">⬇<span class="hide-mobile"> Download</span></a>
        <button type="button" class="close-x" id="btn-close-atelier">Sluit ✕</button>
      </div>
    </div>
    <div class="atelier-stage-body">
      <iframe id="atelier-modal-iframe" sandbox="allow-scripts allow-forms allow-downloads" title="Eva Creatie-Atelier"></iframe>
      <div id="atelier-browser-full" hidden style="flex:1; overflow:auto; padding:18px; display:flex; flex-direction:column; gap:12px; align-items:center;">
        <div id="atelier-browser-meta" style="width:min(1080px,100%); display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;"></div>
        <img id="atelier-browser-img" alt="Eva Live Chromium Browser" style="max-width:min(1080px,100%); border-radius:16px; border:1px solid rgba(56,189,248,0.4); box-shadow:0 20px 60px rgba(0,0,0,0.65);" />
        <div id="atelier-browser-summary" style="width:min(1080px,100%); font-size:0.84rem; color:#cbd5e1; line-height:1.52; padding:12px 15px; border-radius:14px; background:rgba(15,23,42,0.78); border:1px solid var(--border); white-space:pre-wrap;"></div>
      </div>
    </div>
    <form class="atelier-footbar" id="atelier-iterate-form">
      <span id="atelier-footbar-label" style="font-size:0.8rem; color:#7dd3fc; font-weight:700; white-space:nowrap;">✨ Samen doorbouwen:</span>
      <input type="text" id="atelier-iterate-in" class="talk-input" style="background:rgba(2,6,23,0.78); border:1px solid var(--border); border-radius:999px; padding:7px 12px; font-size:0.82rem;" placeholder="✨ Vraag Eva om aan te passen…" />
      <button type="submit" class="send-btn" style="padding:7px 13px; font-size:0.8rem; white-space:nowrap; flex-shrink:0;">Pas aan ↵</button>
    </form>
  </section>

  <!-- Reversible "Ik heb je gehoord" Stack -->
  <section class="heard-stack" id="heard-stack" aria-live="polite"></section>

  <!-- Right Generative Spatial Stage (Interactive Cards, Family Board, Vision Co-Pilot, Inline Alerts) -->
  <aside class="spatial-stage" id="spatial-stage"></aside>

  <!-- Guided 6-Step Wizard & Quick Drawers -->
  <aside class="stage-drawer" id="stage-drawer" hidden>
    <div class="drawer-head">
      <h2 id="drawer-title">🪄 Kennismaking met Eva</h2>
      <button type="button" class="close-x" id="btn-close-drawer">Verberg ✕</button>
    </div>
    <div id="drawer-bg-banner" hidden style="margin:8px 16px 0; padding:9px 12px; border-radius:12px; background:rgba(8,47,73,0.78); border:1px solid rgba(56,189,248,0.52); font-size:0.79rem; color:#e0f2fe; line-height:1.42;"></div>
    <div id="drawer-body"></div>
  </aside>

  <!-- Expandable Rich Conversation Transcript -->
  <section class="transcript-panel" id="transcript-panel" hidden>
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
      <strong style="font-size:0.84rem; color:#bae6fd;">💬 Ons Gesprek (Volledige weergave)</strong>
      <button type="button" class="close-x" id="btn-close-transcript">Sluit ✕</button>
    </div>
    <div id="transcript-list">
      <div style="font-size:0.8rem; color:var(--muted);">Hier verschijnt ons volledige gesprek inclusief getallen, plannen en details.</div>
    </div>
  </section>

  <!-- Live Floating Task Card (always visible when side panel is closed while Eva executes work!) -->
  <section class="live-task-float" id="live-task-float" hidden title="Klik om alle opdrachten &amp; uitkomsten te openen"></section>

  <!-- Eva's Spoken Subtitle (empty by default on load/reload — no unsolicited welcome sentence!) -->
  <section class="speech-halo">
    <div class="speech-bubble" id="eva-subtitle"></div>
    <div style="margin-top:8px;" id="first-voice-unlock" hidden>
      <button type="button" class="btn-ghost" id="btn-hear-greeting" style="border-color:rgba(56,189,248,0.6); color:#bae6fd;">
        🔊 Laat Eva hardop spreken
      </button>
    </div>
  </section>

  <!-- Astra-Class Multimodal Bottom Dock -->
  <footer class="bottom-dock" id="bottom-dock">
    <div class="chips-row" id="context-chips-row">
      <button type="button" class="chip" data-action="open-tasks">📋 Opdrachten</button>
      <button type="button" class="chip" data-action="autonomy-pulse">⚡ Onderneem zelf</button>
      <button type="button" class="chip" data-action="open-atelier">🎨 Atelier</button>
      <button type="button" class="chip" data-say="Eva, open je eigen browser, zoek actuele informatie op die nu nuttig is voor Jaap en Lola, en bouw er direct een interactieve webapp van in je Atelier.">🌐 Browser &amp; Webapp</button>
      <button type="button" class="chip" data-action="screen-copilot">🖥️ Deel scherm</button>
    </div>
    <form class="input-bar" id="living-form">
      <button type="button" class="mic-btn" id="btn-mic" title="Start of stop een doorlopend live spraakgesprek (juniper WebRTC)">🎙️</button>
      <button type="button" class="mic-btn" id="btn-cam-look" title="Laat Eva meekijken via camera (lokaal of Home Assistant / Protect)" style="background:rgba(56,189,248,0.16);border-color:rgba(56,189,248,0.42);color:#e0f2fe;">📷</button>
      <button type="button" class="mic-btn" id="btn-screen-share" title="Project Astra Scherm-Co-Pilot: laat Eva live meekijken op jouw scherm of venster!" style="background:rgba(168,85,247,0.18);border-color:rgba(168,85,247,0.45);color:#f3e8ff;">🖥️</button>
      <button type="button" class="mic-btn" id="btn-transcript-toggle" title="Open of sluit de volledige gespreksgeschiedenis" style="background:rgba(148,163,184,0.14);border-color:rgba(148,163,184,0.32);color:#cbd5e1;font-size:0.95rem;">💬</button>
      <input
        type="text"
        class="talk-input"
        id="talk-input"
        placeholder="Praat of typ tegen Eva…"
        autocomplete="off"
      />
      <button type="submit" class="send-btn" id="btn-send">Stuur ↵</button>
    </form>
  </footer>

  <script type="module">
    import * as THREE from 'three';
    import { GLTFLoader } from '/internal/v1/appliance/stage-assets/GLTFLoader.js';

    const $ = id => document.getElementById(id);
    let stage = null;
    let activeDrawer = null;
    let wizardStep = 1; // 1..6
    let audioEnabled = true;
    let userUnlockedAudio = false;
    let ttsSpeaking = false;
    let activeAnalyser = null;
    let freqBins = null;
    let currentAudioCtx = null;
    let currentSource = null;
    let evaMoodHex = 0x38bdf8;
    let waveUntil = 0;
    let wakeRoomHearing = false;
    let codexPollTimer = null;
    let tgPollTimer = null;
    let spatialVisible = window.innerWidth > 760;
    let activeSpatialTab = 'focus';
    let hasActiveSpatialCards = false;
    let astraStream = null;
    let astraMode = '';
    let lastVisionSummary = '';
    let evaThinkingNow = false;
    let avatarMode = 'entity';
    try {
      const savedAv = localStorage.getItem('eva_avatar_mode');
      if (savedAv === 'classic' || savedAv === 'entity') avatarMode = savedAv;
    } catch (_e) {}
    let setEvaAvatarMode = () => {};
    let lastSpatialSignature = '';
    let activeAtelierTab = '';
    let autonomyFastTimer = null;
    const transcriptHistory = [];
    const evaClientId = (() => {
      try {
        const sp = new URLSearchParams(location.search);
        const prefix = sp.get('kiosk') === '1' ? 'kiosk' : (sp.get('pocket') === '1' ? 'pocket' : 'web');
        const key = 'eva_stage_client_id';
        const existing = sessionStorage.getItem(key);
        if (existing && existing.startsWith(prefix + '_')) return existing;
        const fresh = `${prefix}_${Math.random().toString(36).slice(2, 10)}${Date.now().toString(36).slice(-4)}`;
        sessionStorage.setItem(key, fresh);
        return fresh;
      } catch (_e) {
        return `web_${Math.random().toString(36).slice(2, 10)}`;
      }
    })();
    let lastKnownActiveVoiceClient = '';
    let lastLocalUserInteractionAt = 0;
    function markLocalInteraction() {
      lastLocalUserInteractionAt = Date.now();
    }
    function scheduleLocalNavigation(rawUrl) {
      const target = String(rawUrl || '').trim();
      if (!target.startsWith('/') || target.startsWith('//')) return;
      setTimeout(() => {
        try { location.assign(target); } catch (_e) {}
      }, 1100);
    }

    // --- 1. Fullscreen 3D Eva Stage ---
    function buildSphereContouredMouth(T) {
      const rig = new T.Group();
      rig.position.set(-0.12, 14.39, 18.18);
      rig.rotation.x = 0.03;
      const zContour = (dx, dy) => -((dx * dx + dy * dy) / 30.0);
      const segU = 18, segV = 10;
      const cavPos = [], cavIdx = [];
      for (let iv = 0; iv <= segV; iv++) {
        const r = iv / segV;
        for (let iu = 0; iu <= segU; iu++) {
          const th = (iu / segU) * Math.PI * 2;
          const dx = Math.cos(th) * 1.65 * r, dy = Math.sin(th) * 1.05 * r;
          cavPos.push(dx, dy, zContour(dx, dy));
        }
      }
      for (let iv = 0; iv < segV; iv++) {
        for (let iu = 0; iu < segU; iu++) {
          const a = iv * (segU + 1) + iu, b = a + segU + 1;
          cavIdx.push(a, b, a + 1, b, b + 1, a + 1);
        }
      }
      const cavGeo = new T.BufferGeometry();
      cavGeo.setAttribute('position', new T.Float32BufferAttribute(cavPos, 3));
      cavGeo.setIndex(cavIdx);
      const cavity = new T.Mesh(cavGeo, new T.MeshBasicMaterial({
        color: 0x26121b, side: T.DoubleSide, polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2
      }));
      cavity.visible = false;
      rig.add(cavity);

      const lipMat = new T.MeshBasicMaterial({
        color: 0x2b313a, polygonOffset: true, polygonOffsetFactor: -4, polygonOffsetUnits: -4
      });
      function makeLipArc(signY, archSign) {
        const pts = [];
        for (let i = 0; i <= 12; i++) {
          const u = (i / 12) * 2 - 1;
          const dx = u * 1.62;
          const dy = 0.22 * (u * u) + archSign * 0.16 * (1 - u * u) + signY * 0.04;
          pts.push(new T.Vector3(dx, dy, zContour(dx, dy) + 0.05));
        }
        return new T.Mesh(new T.TubeGeometry(new T.CatmullRomCurve3(pts), 18, 0.17, 8, false), lipMat);
      }
      const upperLip = makeLipArc(1, 1);
      const lowerLip = makeLipArc(-1, -1);
      rig.add(upperLip);
      rig.add(lowerLip);
      return { rig, cavity, upperLip, lowerLip };
    }

    function boot3DEva() {
      const canvas = $('eva-canvas');
      let renderer;
      try {
        renderer = new THREE.WebGLRenderer({ canvas, antialias: window.innerWidth >= 768, alpha: true });
      } catch (_e) { return; }
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
      const scene = new THREE.Scene();
      const camera = new THREE.PerspectiveCamera(34, window.innerWidth / window.innerHeight, 0.1, 50);
      camera.position.set(0, 1.36, 2.75);

      scene.add(new THREE.HemisphereLight(0xbae6fd, 0x091326, 1.52));
      const keyLight = new THREE.DirectionalLight(0xffffff, 1.88);
      keyLight.position.set(1.6, 2.8, 2.6);
      scene.add(keyLight);
      const rimLight = new THREE.DirectionalLight(0x38bdf8, 1.38);
      rimLight.position.set(-1.9, 2.0, -1.8);
      scene.add(rimLight);
      const heartLight = new THREE.PointLight(0x38bdf8, 1.15, 2.4);
      heartLight.position.set(0, 1.15, 0.45);
      scene.add(heartLight);

      const haloMat = new THREE.MeshBasicMaterial({
        color: 0x38bdf8, side: THREE.DoubleSide, transparent: true, opacity: 0.42
      });
      const halo = new THREE.Mesh(new THREE.RingGeometry(0.44, 0.54, 72), haloMat);
      halo.rotation.x = -Math.PI / 2;
      halo.position.y = 0.04;
      scene.add(halo);

      const outerHaloMat = new THREE.MeshBasicMaterial({
        color: 0x10b981, side: THREE.DoubleSide, transparent: true, opacity: 0.18
      });
      const outerHalo = new THREE.Mesh(new THREE.RingGeometry(0.66, 0.685, 72), outerHaloMat);
      outerHalo.rotation.x = -Math.PI / 2;
      outerHalo.position.y = 0.038;
      scene.add(outerHalo);

      // Bioluminescent Neural Aura Particle Field (coupled to Liquid ODE & voice formants)
      const moteCount = 210;
      const moteBase = new Float32Array(moteCount * 3);
      const motePos = new Float32Array(moteCount * 3);
      for (let i = 0; i < moteCount; i++) {
        const ang = (i / moteCount) * Math.PI * 2 + (i % 7) * 0.41;
        const rad = 0.42 + (i % 13) * 0.062;
        const py = 0.14 + ((i * 19) % 100) * 0.0195;
        moteBase[i * 3] = ang;
        moteBase[i * 3 + 1] = rad;
        moteBase[i * 3 + 2] = py;
        motePos[i * 3] = Math.cos(ang) * rad;
        motePos[i * 3 + 1] = py;
        motePos[i * 3 + 2] = Math.sin(ang) * rad - 0.08;
      }
      const moteGeo = new THREE.BufferGeometry();
      moteGeo.setAttribute('position', new THREE.BufferAttribute(motePos, 3));
      const moteMat = new THREE.PointsMaterial({
        color: 0x7dd3fc,
        size: 0.023,
        transparent: true,
        opacity: 0.62,
        blending: THREE.AdditiveBlending,
        depthWrite: false
      });
      const neuralMotes = new THREE.Points(moteGeo, moteMat);
      scene.add(neuralMotes);

      // --- Volumetric Custom GLSL Iridescent Fluid-Light & Synaptic Living Entity (Default Presence) ---
      const livingEntityGroup = new THREE.Group();
      livingEntityGroup.position.set(0, 1.24, 0);
      scene.add(livingEntityGroup);

      // Soft vertical volumetric light column connecting floor halo to conscious core
      const beamUniforms = {
        uColor: { value: new THREE.Color(0x38bdf8) },
        uPulse: { value: 0.0 }
      };
      const beamMat = new THREE.ShaderMaterial({
        uniforms: beamUniforms,
        transparent: true,
        depthWrite: false,
        side: THREE.DoubleSide,
        blending: THREE.AdditiveBlending,
        vertexShader: `
          varying vec2 vUv;
          void main() {
            vUv = uv;
            gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
          }
        `,
        fragmentShader: `
          uniform vec3 uColor;
          uniform float uPulse;
          varying vec2 vUv;
          void main() {
            float vFade = smoothstep(0.0, 0.25, vUv.y) * smoothstep(1.0, 0.32, vUv.y);
            float alpha = vFade * (0.065 + uPulse * 0.075);
            gl_FragColor = vec4(uColor, alpha);
          }
        `
      });
      const lightColumn = new THREE.Mesh(new THREE.CylinderGeometry(0.32, 0.50, 1.48, 48, 1, true), beamMat);
      lightColumn.position.set(0, -0.46, 0);
      livingEntityGroup.add(lightColumn);

      // Inner Incandescent Conscious Nucleus
      const nucleusUniforms = {
        uTime: { value: 0 },
        uMoodColor: { value: new THREE.Color(0x38bdf8) },
        uEnergy: { value: 0.2 }
      };
      const nucleusMat = new THREE.ShaderMaterial({
        uniforms: nucleusUniforms,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
        vertexShader: `
          uniform float uTime;
          uniform float uEnergy;
          varying vec3 vN;
          varying vec3 vV;
          void main() {
            vec3 d = normalize(position);
            float pulse = sin(d.x * 6.0 + uTime * 2.6) * cos(d.y * 6.0 - uTime * 2.1) * (0.018 + uEnergy * 0.032);
            vec4 mv = modelViewMatrix * vec4(position + d * pulse, 1.0);
            vV = normalize(-mv.xyz);
            vN = normalize(normalMatrix * d);
            gl_Position = projectionMatrix * mv;
          }
        `,
        fragmentShader: `
          uniform vec3 uMoodColor;
          uniform float uEnergy;
          varying vec3 vN;
          varying vec3 vV;
          void main() {
            float center = pow(clamp(abs(dot(normalize(vN), normalize(vV))), 0.0, 1.0), 1.35);
            vec3 whiteHot = vec3(0.94, 0.99, 1.0);
            vec3 col = mix(uMoodColor, whiteHot, center * (0.62 + uEnergy * 0.35));
            gl_FragColor = vec4(col * (0.85 + uEnergy * 0.85), clamp(0.45 + center * 0.52, 0.0, 1.0));
          }
        `
      });
      const coreNucleus = new THREE.Mesh(new THREE.IcosahedronGeometry(0.185, 16), nucleusMat);
      livingEntityGroup.add(coreNucleus);

      // Attentive Focal Starlight Shimmer (soft Gaussian glow — zero hard geometric bullseye!)
      const gazePivot = new THREE.Group();
      livingEntityGroup.add(gazePivot);
      const gazeUniforms = {
        uColor: { value: new THREE.Color(0xbae6fd) },
        uIntensity: { value: 0.75 }
      };
      const gazeShimmerMat = new THREE.ShaderMaterial({
        uniforms: gazeUniforms,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
        vertexShader: `
          varying vec2 vUv;
          void main() {
            vUv = uv * 2.0 - 1.0;
            gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
          }
        `,
        fragmentShader: `
          uniform vec3 uColor;
          uniform float uIntensity;
          varying vec2 vUv;
          void main() {
            float r2 = dot(vUv, vUv);
            float softHalo = exp(-r2 * 4.2) * 0.42;
            float warmPin = exp(-r2 * 24.0) * 0.68;
            float a = clamp((softHalo + warmPin) * uIntensity, 0.0, 0.92);
            vec3 c = mix(uColor, vec3(1.0), clamp(warmPin * 1.1, 0.0, 1.0));
            gl_FragColor = vec4(c, a);
          }
        `
      });
      const gazeShimmer = new THREE.Mesh(new THREE.PlaneGeometry(0.24, 0.24), gazeShimmerMat);
      gazeShimmer.position.set(0, 0.02, 0.25);
      gazePivot.add(gazeShimmer);

      // Outer Refractive Iridescent Fluid-Plasma Membrane
      const membraneUniforms = { uTime: { value: 0 }, uMoodColor: { value: new THREE.Color(0x38bdf8) }, uVoiceLow: { value: 0 }, uVoiceMid: { value: 0 }, uVoiceHigh: { value: 0 }, uVoiceEnergy: { value: 0 }, uThinking: { value: 0 }, uGaze: { value: new THREE.Vector2(0, 0) } };
      const membraneMat = new THREE.ShaderMaterial({
        uniforms: membraneUniforms,
        transparent: true,
        depthWrite: false,
        side: THREE.FrontSide,
        vertexShader: `
          uniform float uTime;
          uniform float uVoiceLow;
          uniform float uVoiceMid;
          uniform float uVoiceHigh;
          uniform float uThinking;
          uniform vec2 uGaze;
          varying vec3 vNormalView;
          varying vec3 vViewDir;
          varying vec3 vLocalPos;
          varying float vDisp;

          float fluidWave(vec3 p, float t) {
            float w1 = sin(p.x * 4.2 + t * 1.45) * cos(p.y * 3.9 - t * 1.15) * sin(p.z * 4.5 + t * 0.95);
            float w2 = sin((p.x + p.y) * 7.4 - t * 2.15) * cos((p.z - p.y) * 7.0 + t * 1.8) * 0.44;
            float spiral = sin(atan(p.z, p.x) * 3.0 + p.y * 9.2 - t * (3.1 + uThinking * 3.8)) * (0.20 + uThinking * 0.42);
            return w1 + w2 + spiral;
          }

          void main() {
            vec3 dir = normalize(position);
            float wave = fluidWave(dir, uTime);
            float formantAmp = 0.021 + uVoiceLow * 0.082 + uVoiceMid * 0.052 + uThinking * 0.030;
            float shimmer = sin(dir.y * 22.0 + uTime * 9.2) * uVoiceHigh * 0.016;
            float gazePull = dot(dir.xy, uGaze) * 0.022;
            float disp = wave * formantAmp + shimmer + gazePull;
            vDisp = disp;
            vLocalPos = dir;
            vec3 displaced = position + dir * disp;
            vec4 mvPos = modelViewMatrix * vec4(displaced, 1.0);
            vViewDir = normalize(-mvPos.xyz);
            vNormalView = normalize(normalMatrix * normalize(dir + vec3(
              cos(dir.y * 5.0 + uTime * 1.6) * formantAmp * 1.35,
              sin(dir.z * 5.0 - uTime * 1.3) * formantAmp * 1.35,
              cos(dir.x * 5.0 + uTime * 1.5) * formantAmp * 1.35
            )));
            gl_Position = projectionMatrix * mvPos;
          }
        `,
        fragmentShader: `
          uniform float uTime;
          uniform vec3 uMoodColor;
          uniform float uVoiceEnergy;
          uniform float uThinking;
          varying vec3 vNormalView;
          varying vec3 vViewDir;
          varying vec3 vLocalPos;
          varying float vDisp;

          void main() {
            vec3 n = normalize(vNormalView);
            vec3 v = normalize(vViewDir);
            float fresnel = pow(clamp(1.0 - abs(dot(n, v)), 0.0, 1.0), 2.15);
            vec3 colEmerald = vec3(0.06, 0.86, 0.66);
            vec3 colViolet = vec3(0.58, 0.36, 0.98);
            vec3 colIce = vec3(0.88, 0.97, 1.0);

            float band = sin(vLocalPos.y * 8.2 - uTime * (1.75 + uThinking * 2.5) + vDisp * 18.0) * 0.5 + 0.5;
            float caustic = pow(abs(sin(vLocalPos.x * 10.5 + vLocalPos.z * 9.0 + uTime * 2.05 + vDisp * 22.0)), 4.0);

            vec3 irid = mix(uMoodColor, colEmerald, band * 0.60);
            irid = mix(irid, colViolet, clamp(uThinking * 0.62 + fresnel * 0.36, 0.0, 0.86));
            vec3 col = irid * (0.34 + fresnel * 1.38 + uVoiceEnergy * 0.58);
            col += colIce * (caustic * (0.28 + uVoiceEnergy * 0.65) + pow(fresnel, 3.5) * 0.74);

            float alpha = clamp(0.24 + fresnel * 0.66 + caustic * 0.22 + uVoiceEnergy * 0.16, 0.0, 0.95);
            gl_FragColor = vec4(col, alpha);
          }
        `
      });
      const outerMembrane = new THREE.Mesh(new THREE.IcosahedronGeometry(0.41, 32), membraneMat);
      livingEntityGroup.add(outerMembrane);

      const synapticRings = [], ringSpecs = [{ r: 0.54, tube: 0.0042, col: 0x38bdf8, rx: 1.08, ry: 0.32, speed: 0.42 }, { r: 0.63, tube: 0.0034, col: 0x10b981, rx: -0.74, ry: 0.88, speed: -0.31 }, { r: 0.72, tube: 0.0028, col: 0xa855f7, rx: 0.42, ry: -1.12, speed: 0.24 }];
      for (const sp of ringSpecs) {
        const rMat = new THREE.MeshBasicMaterial({ color: sp.col, transparent: true, opacity: 0.46, blending: THREE.AdditiveBlending, depthWrite: false });
        const rMesh = new THREE.Mesh(new THREE.TorusGeometry(sp.r, sp.tube, 12, 110), rMat); rMesh.rotation.set(sp.rx, sp.ry, 0);
        const bead = new THREE.Mesh(new THREE.SphereGeometry(0.015, 12, 12), new THREE.MeshBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0.88, blending: THREE.AdditiveBlending, depthWrite: false }));
        bead.position.set(sp.r, 0, 0); rMesh.add(bead); livingEntityGroup.add(rMesh); synapticRings.push({ mesh: rMesh, mat: rMat, speed: sp.speed, baseR: sp.r });
      }
      let avatarRoot = null, baseFloorY = 0.04, mouthParts = null, pointerX = 0, pointerY = 0;
      const bones = {}, restQuats = {}, jawMeshes = [];
      const syncAvatarVisibility = () => {
        const isClassic = avatarMode === 'classic'; livingEntityGroup.visible = !isClassic; if (avatarRoot) avatarRoot.visible = isClassic;
        if ($('avatar-mode-label')) $('avatar-mode-label').textContent = isClassic ? 'Vorm: Avatar' : 'Vorm: Entiteit';
      };
      setEvaAvatarMode = nextMode => { avatarMode = nextMode === 'classic' ? 'classic' : 'entity'; try { localStorage.setItem('eva_avatar_mode', avatarMode); } catch (_e) {} syncAvatarVisibility(); };
      syncAvatarVisibility();
      window.addEventListener('pointermove', e => { pointerX = ((e.clientX / Math.max(1, window.innerWidth)) - 0.5) * 2; pointerY = ((e.clientY / Math.max(1, window.innerHeight)) - 0.5) * 2; });

      new GLTFLoader().load('/internal/v1/appliance/stage-assets/eva.glb', gltf => {
        avatarRoot = gltf.scene;
        avatarRoot.traverse(node => {
          if (node.isBone && node.name) {
            bones[node.name] = node;
            restQuats[node.name] = node.quaternion.clone();
          }
          if (node.isSkinnedMesh && node.geometry?.attributes?.position) {
            const pos = node.geometry.attributes.position;
            const jawArr = new Float32Array(pos.array.length), lidArr = new Float32Array(pos.array.length);
            jawArr.set(pos.array); lidArr.set(pos.array);
            for (let i = 0; i < pos.count; i++) {
              const x = pos.getX(i), y = pos.getY(i), z = pos.getZ(i);
              if (z > 0.08 && y >= 1.20 && y <= 1.315) {
                const w = Math.max(0, 1 - Math.abs(x) / 0.14) * Math.sin(Math.PI * Math.max(0, Math.min(1, (y - 1.20) / 0.115)));
                jawArr[i * 3 + 1] = y - 0.017 * w; jawArr[i * 3 + 2] = z - 0.005 * w;
              }
              if (z > 0.075 && y >= 1.335 && y <= 1.405 && Math.abs(x) >= 0.012 && Math.abs(x) <= 0.068) {
                const wl = Math.sin(Math.PI * Math.max(0, Math.min(1, (y - 1.335) / 0.07)));
                lidArr[i * 3 + 1] = y - 0.012 * wl; lidArr[i * 3 + 2] = z + 0.002 * wl;
              }
            }
            node.geometry.morphAttributes.position = [new THREE.BufferAttribute(jawArr, 3), new THREE.BufferAttribute(lidArr, 3)];
            node.updateMorphTargets();
            jawMeshes.push(node);
          }
        });
        if (bones.Head) {
          mouthParts = buildSphereContouredMouth(THREE);
          bones.Head.add(mouthParts.rig);
        }
        const box = new THREE.Box3().setFromObject(avatarRoot);
        avatarRoot.scale.setScalar(1.68 / Math.max(box.getSize(new THREE.Vector3()).y, 0.01));
        baseFloorY = -new THREE.Box3().setFromObject(avatarRoot).min.y + 0.04;
        avatarRoot.position.y = baseFloorY;
        avatarRoot.visible = (avatarMode === 'classic');
        scene.add(avatarRoot);
        waveUntil = performance.now() + 2500;
      });

      const onResize = () => {
        renderer.setSize(window.innerWidth, window.innerHeight, false);
        const aspect = window.innerWidth / Math.max(1, window.innerHeight);
        camera.aspect = aspect;
        camera.position.z = aspect < 0.95 ? Math.min(4.28, 2.75 / Math.max(0.60, aspect * 1.12)) : 2.75;
        camera.position.y = aspect < 0.95 ? 1.29 : 1.36;
        camera.updateProjectionMatrix();
      };
      window.addEventListener('resize', onResize);
      onResize();

      const tmpEuler = new THREE.Euler(), tmpQuat = new THREE.Quaternion(), targetQuat = new THREE.Quaternion();
      const moodColor = new THREE.Color(0x38bdf8);
      function poseBone(name, rx, ry, rz, alpha) {
        const b = bones[name], rest = restQuats[name];
        if (!b || !rest) return;
        tmpEuler.set(rx, ry, rz, 'XYZ');
        tmpQuat.setFromEuler(tmpEuler);
        targetQuat.copy(rest).multiply(tmpQuat);
        b.quaternion.slerp(targetQuat, alpha);
      }

      let mouthOpen = 0, mouthWidth = 1.0, voiceEnergy = 0, smoothThinking = 0, blinkStart = -5, blinkDur = 0.18, nextBlinkAt = 1.8, queuedDblBlink = false, lastGazeYaw = 0;
      const clock = new THREE.Clock();
      function animate() {
        requestAnimationFrame(animate);
        const dt = Math.min(clock.getDelta(), 0.1), t = clock.elapsedTime;
        const smoothPose = Math.min(1, dt * 6.5);
        const activeThinking = !!(evaThinkingNow || stage?.autonomy?.running);
        const musicPlaying = !!(stage?.now_playing?.playing) && !(stage?.privacy_shield?.active);
        const grooveBeat = musicPlaying ? Math.sin(t * 6.1) : 0, groovePulse = musicPlaying ? Math.abs(grooveBeat) : 0;
        smoothThinking += ((activeThinking ? 1.0 : 0.0) - smoothThinking) * Math.min(1, dt * 4.5);

        const dynMoodHex = stage?.privacy_shield?.active ? 0xfbbf24 : (activeThinking ? 0xa855f7 : ((ttsSpeaking || voiceEnergy > 0.05) ? 0x10b981 : (musicPlaying ? (Math.sin(t * 1.9) > 0 ? 0xf472b6 : 0x22d3ee) : evaMoodHex)));
        moodColor.setHex(dynMoodHex);
        rimLight.color.lerp(moodColor, Math.min(1, dt * 4));
        haloMat.color.lerp(moodColor, Math.min(1, dt * 4));

        // 3-Band Spectral Formant Viseme Lip-Sync (open vowels aa/oo vs spread ee/ie vs fricatives s/f/t)
        let measured = 0, lowFormant = 0, midFormant = 0, highFormant = 0;
        if (activeAnalyser && freqBins) {
          activeAnalyser.getByteFrequencyData(freqBins);
          const nBins = freqBins.length;
          const b1End = Math.min(nBins, 10), b2End = Math.min(nBins, 38), b3End = Math.min(nBins, 96);
          let sLow = 0, sMid = 0, sHigh = 0;
          for (let i = 2; i < b1End; i++) sLow += freqBins[i];
          for (let i = b1End; i < b2End; i++) sMid += freqBins[i];
          for (let i = b2End; i < b3End; i++) sHigh += freqBins[i];
          lowFormant = Math.min(1.0, sLow / Math.max(1, (b1End - 2) * 148));
          midFormant = Math.min(1.0, sMid / Math.max(1, (b2End - b1End) * 128));
          highFormant = Math.min(1.0, sHigh / Math.max(1, (b3End - b2End) * 95));
          measured = Math.min(1.0, lowFormant * 0.50 + midFormant * 0.38 + highFormant * 0.16);
        }
        if (ttsSpeaking && measured < 0.03) {
          const syll = Math.max(0, Math.sin(t * 11.6) * 0.52 + Math.sin(t * 7.3 + 0.8) * 0.42 + Math.sin(t * 17.1) * 0.22);
          measured = Math.min(0.86, syll * 0.78);
          lowFormant = measured * (0.65 + 0.35 * Math.sin(t * 6.2));
          midFormant = measured * (0.55 + 0.45 * Math.cos(t * 8.4));
          highFormant = measured * 0.3;
        }
        voiceEnergy += (measured - voiceEnergy) * Math.min(1, dt * 22);
        const speaking = ttsSpeaking || voiceEnergy > 0.045;
        const fricativePinch = Math.max(0.55, 1.0 - highFormant * 0.36);
        const targetOpen = speaking
          ? Math.min(1.0, Math.max(0.04, (lowFormant * 0.85 + midFormant * 0.55) * fricativePinch))
          : 0.0;
        const targetWidth = speaking
          ? Math.max(0.84, Math.min(1.18, 0.94 + midFormant * 0.24 - lowFormant * 0.10))
          : 1.0;
        mouthOpen += (targetOpen - mouthOpen) * Math.min(1, dt * 22);
        mouthWidth += (targetWidth - mouthWidth) * Math.min(1, dt * 18);

        if (mouthParts) {
          const openCm = mouthOpen * 1.04;
          mouthParts.upperLip.position.y = openCm * 0.35;
          mouthParts.lowerLip.position.y = -openCm * 0.65;
          mouthParts.upperLip.scale.x = mouthWidth;
          mouthParts.lowerLip.scale.x = mouthWidth;
          mouthParts.cavity.visible = mouthOpen > 0.042;
          if (mouthParts.cavity.visible) {
            mouthParts.cavity.scale.set(0.90 * mouthWidth, Math.max(0.08, mouthOpen * 0.96), 1.0);
          }
        }
        if (t >= nextBlinkAt) {
          blinkStart = t; blinkDur = 0.17 + Math.random() * 0.04;
          if (queuedDblBlink) { queuedDblBlink = false; nextBlinkAt = t + 2.7 + Math.random() * 2.8; }
          else if (Math.random() < 0.18) { queuedDblBlink = true; nextBlinkAt = t + 0.24; }
          else { nextBlinkAt = t + 2.6 + Math.random() * 3.0; }
        }
        const bEl = t - blinkStart, blinkVal = (bEl >= 0 && bEl < blinkDur) ? (bEl / blinkDur < 0.36 ? Math.pow(bEl / (blinkDur * 0.36), 2) : Math.pow(1 - (bEl / blinkDur - 0.36) / 0.64, 2)) : 0;
        for (const m of jawMeshes) {
          if (m.morphTargetInfluences?.length) {
            m.morphTargetInfluences[0] = mouthOpen * 0.88;
            if (m.morphTargetInfluences.length > 1) m.morphTargetInfluences[1] = Math.min(1, Math.max(blinkVal, activeThinking ? 0.10 : 0));
          }
        }

        // Shift camera right so 3D Eva stands gracefully on the left half when Drawer or Spatial Stage is open
        const rightPanelActive = (activeDrawer || (spatialVisible && hasActiveSpatialCards)) && window.innerWidth > 760;
        const shiftX = rightPanelActive ? (window.innerWidth <= 1120 ? 0.34 : (activeDrawer ? 0.42 : 0.36)) : 0.0;
        camera.position.x += ((shiftX + pointerX * 0.06) - camera.position.x) * Math.min(1, dt * 4.2);
        camera.lookAt(shiftX * 0.82, 1.24, 0);

        const odeVel = Number(stage?.organism?.liquid_ode?.phase_velocity || 0.08);
        const driveEnergy = Number(stage?.organism?.drives?.energy_pct ?? 82) / 100;
        halo.scale.setScalar(1.0 + voiceEnergy * 0.22 + Math.sin(t * 2.1) * 0.03);
        outerHalo.scale.setScalar(1.0 + voiceEnergy * 0.34 + Math.cos(t * 1.45) * 0.045 + smoothThinking * 0.10);
        outerHaloMat.opacity = 0.16 + voiceEnergy * 0.30 + smoothThinking * 0.18;
        heartLight.color.lerp(moodColor, Math.min(1, dt * 5));
        heartLight.intensity = 0.85 + driveEnergy * 0.45 + voiceEnergy * 1.45 + smoothThinking * 0.48 * Math.sin(t * 6.0);

        // Animate Volumetric GLSL Living Entity
        if (livingEntityGroup.visible) {
          const hoverY = 1.24 + Math.sin(t * 1.35) * 0.032 + Math.cos(t * 0.72) * 0.014 + groovePulse * 0.028;
          livingEntityGroup.position.y = hoverY;
          livingEntityGroup.position.x = Math.sin(t * 0.55) * 0.018 + grooveBeat * 0.022;
          membraneUniforms.uTime.value = t;
          membraneUniforms.uMoodColor.value.lerp(moodColor, Math.min(1, dt * 4.5));
          membraneUniforms.uVoiceLow.value += ((lowFormant + groovePulse * 0.36) - membraneUniforms.uVoiceLow.value) * Math.min(1, dt * 20);
          membraneUniforms.uVoiceMid.value += ((midFormant + groovePulse * 0.24) - membraneUniforms.uVoiceMid.value) * Math.min(1, dt * 20);
          membraneUniforms.uVoiceHigh.value += (highFormant - membraneUniforms.uVoiceHigh.value) * Math.min(1, dt * 20);
          membraneUniforms.uVoiceEnergy.value = Math.min(1, voiceEnergy + groovePulse * 0.32);
          membraneUniforms.uThinking.value = smoothThinking;
          membraneUniforms.uGaze.value.set(pointerX, -pointerY);

          nucleusUniforms.uTime.value = t;
          nucleusUniforms.uMoodColor.value.lerp(moodColor, Math.min(1, dt * 4.5));
          nucleusUniforms.uEnergy.value = Math.min(1.0, voiceEnergy * 1.15 + smoothThinking * 0.55 + driveEnergy * 0.22 + groovePulse * 0.35);
          const coreScale = 1.0 + voiceEnergy * 0.28 + Math.sin(t * 2.8) * 0.04 + smoothThinking * 0.10 + groovePulse * 0.14;
          coreNucleus.scale.setScalar(coreScale);
          outerMembrane.rotation.y = t * 0.14 + pointerX * 0.16 + (rightPanelActive ? 0.12 : 0) + grooveBeat * 0.08;
          outerMembrane.rotation.x = Math.sin(t * 0.48) * 0.08 + pointerY * 0.10;

          beamUniforms.uColor.value.lerp(moodColor, Math.min(1, dt * 4.0));
          beamUniforms.uPulse.value = Math.min(1.0, voiceEnergy + smoothThinking * 0.65 + groovePulse * 0.4);

          const gazeTargetYaw = pointerX * 0.26 + (rightPanelActive ? 0.14 : 0) + Math.sin(t * 0.68) * 0.03;
          const gazeTargetPitch = pointerY * 0.18 + (speaking ? -mouthOpen * 0.08 : 0) + Math.cos(t * 0.52) * 0.02;
          gazePivot.rotation.y += (gazeTargetYaw - gazePivot.rotation.y) * Math.min(1, dt * 6.5);
          gazePivot.rotation.x += (gazeTargetPitch - gazePivot.rotation.x) * Math.min(1, dt * 6.5);
          gazeUniforms.uColor.value.lerp(moodColor, Math.min(1, dt * 4.5));
          gazeUniforms.uIntensity.value = (0.62 + voiceEnergy * 0.55 + smoothThinking * 0.28) * (1 - blinkVal * 0.72);
          gazeShimmer.scale.set(1.0 + voiceEnergy * 0.42 + smoothThinking * 0.16, Math.max(0.14, (1.0 + voiceEnergy * 0.42) * (1 - blinkVal * 0.85)), 1.0);

          const spinBoost = 1.0 + voiceEnergy * 1.6 + smoothThinking * 2.1 + groovePulse * 1.2;
          for (let ri = 0; ri < synapticRings.length; ri++) {
            const sr = synapticRings[ri];
            sr.mesh.rotation.z += dt * sr.speed * spinBoost;
            sr.mesh.rotation.y += dt * sr.speed * 0.35 * spinBoost;
            sr.mat.opacity = 0.34 + voiceEnergy * 0.34 + smoothThinking * 0.24;
          }
        }

        const pArr = moteGeo.attributes.position.array;
        const orbitSpeed = 0.22 + odeVel * 1.4 + voiceEnergy * 1.15 + smoothThinking * 0.75;
        for (let i = 0; i < moteCount; i++) {
          const baseAng = moteBase[i * 3] + t * orbitSpeed * (0.55 + (i % 5) * 0.14);
          const baseRad = moteBase[i * 3 + 1] + Math.sin(t * 1.3 + i) * 0.035 + voiceEnergy * 0.09;
          const baseY = moteBase[i * 3 + 2] + Math.sin(t * 1.7 + i * 0.7) * 0.045;
          pArr[i * 3] = Math.cos(baseAng) * baseRad;
          pArr[i * 3 + 1] = baseY;
          pArr[i * 3 + 2] = Math.sin(baseAng) * baseRad - 0.08;
        }
        moteGeo.attributes.position.needsUpdate = true;
        moteMat.color.lerp(moodColor, Math.min(1, dt * 4));
        moteMat.opacity = 0.42 + voiceEnergy * 0.42 + smoothThinking * 0.24;

        if (avatarRoot && avatarRoot.visible) {
          const breath = Math.sin(t * (1.35 + driveEnergy * 0.45)) * 0.5 + 0.5;
          const sway = Math.sin(t * 0.45) * 0.65 + Math.sin(t * 0.29 + 1.1) * 0.35 + grooveBeat * 0.85;
          const saccadeX = Math.sin(t * 0.73) * 0.02 + Math.sin(t * 2.3) * 0.008;
          const attentiveTilt = (!speaking && (wakeRoomHearing || activeThinking)) ? 0.052 : (musicPlaying ? grooveBeat * 0.065 : 0);
          avatarRoot.position.x = sway * 0.015;
          avatarRoot.position.y = baseFloorY + breath * 0.0028 + groovePulse * 0.016;
          avatarRoot.rotation.y = sway * 0.038 + pointerX * 0.09 + (rightPanelActive ? 0.09 : 0);
          poseBone('Spine02', -groovePulse * 0.03, sway * 0.022, -sway * 0.028, smoothPose);
          poseBone('Spine01', -breath * 0.022 - groovePulse * 0.02, sway * 0.02, grooveBeat * 0.025, smoothPose);
          poseBone('Spine', -breath * 0.026 - (speaking ? 0.02 : 0), speaking ? Math.sin(t * 1.4) * 0.025 : grooveBeat * 0.03, 0, smoothPose);
          const speakNod = speaking ? (-mouthOpen * 0.048 + Math.sin(t * 4.8) * 0.02) : (-groovePulse * 0.055);
          const gazeYaw = pointerX * 0.14 + saccadeX + Math.sin(t * 0.52) * 0.03;
          if (Math.abs(gazeYaw - lastGazeYaw) > 0.06 && (t - blinkStart) > 0.55) { blinkStart = t; nextBlinkAt = t + 2.8; }
          lastGazeYaw = gazeYaw;
          poseBone('neck', -0.045, gazeYaw * 0.35, attentiveTilt * 0.4, smoothPose);
          poseBone('Head', -0.165 + pointerY * 0.06 + speakNod + breath * 0.012, gazeYaw * 0.75, Math.sin(t * 0.37) * 0.02 + attentiveTilt, smoothPose);
          const gEnv = (speaking ? (0.38 + 0.62 * Math.min(1, voiceEnergy * 1.4)) : 0) + (musicPlaying ? 0.55 : 0);
          const gL = Math.max(0, Math.sin(t * (musicPlaying ? 6.1 : 2.15)) * 0.65 + Math.sin(t * 1.15 + 0.5) * 0.35) * gEnv;
          const gR = Math.max(0, Math.sin(t * (musicPlaying ? 6.1 : 1.85) + 1.9) * 0.65 + Math.sin(t * 1.05 + 2.4) * 0.35) * gEnv;
          const waving = performance.now() < waveUntil ? 1 : 0, wOsc = Math.sin(t * 8.2) * waving;
          poseBone('LeftShoulder', 0, 0, -breath * 0.016 - groovePulse * 0.03, smoothPose);
          poseBone('RightShoulder', 0, 0, breath * 0.016 + waving * 0.08 + groovePulse * 0.03, smoothPose);
          poseBone('LeftArm', -0.03 - gL * 0.16, gL * 0.08, 0.11 - breath * 0.014 - gL * 0.04, smoothPose);
          poseBone('RightArm', -0.03 - gR * 0.16 - waving * 0.58, -gR * 0.08, -0.11 + breath * 0.014 + gR * 0.04 - waving * 0.25, smoothPose);
          poseBone('LeftForeArm', -0.07 - breath * 0.015 - gL * 0.42, gL * 0.14, 0.02, smoothPose);
          poseBone('RightForeArm', -0.07 - breath * 0.015 - gR * 0.44 - waving * 1.05, -gR * 0.14 + wOsc * 0.26, -0.02 + wOsc * 0.20, smoothPose);
          poseBone('LeftHand', -gL * 0.12, gL * 0.18, gL * 0.15, smoothPose);
          poseBone('RightHand', -gR * 0.12, -gR * 0.18 + wOsc * 0.30, -gR * 0.15 + wOsc * 0.24, smoothPose);
        }
        renderer.render(scene, camera);
      }
      animate();
    }

    // --- 2. Unified Single-Voice Engine (Shared ChatGPT/Codex v3 WebRTC Wire + Fallback Neural Clause Queue) ---
    let currentTtsAbort = null;
    let speechQueue = [];
    let speechQueueDraining = false;
    let speechGen = 0;

    let sharedVoiceWire = null;
    let sharedVoiceWireConnecting = null;
    let sharedVoiceWireConnectingKey = '';
    let sharedVoiceWireFailed = false;
    let sharedVoiceWireRetryAfter = 0;
    let unifiedSpeechQueue = [];
    let unifiedSpeechDraining = false;

    function unlockWebAudioOnGesture() {
      userUnlockedAudio = true;
      if (currentAudioCtx && currentAudioCtx.state === 'suspended') {
        currentAudioCtx.resume().catch(() => {});
      }
      const audioEl = $('rt-remote-audio');
      if (audioEl && audioEl.srcObject && audioEl.paused && audioEnabled) {
        audioEl.play().catch(() => {});
      }
    }
    window.addEventListener('pointerdown', unlockWebAudioOnGesture, { passive: true });
    window.addEventListener('keydown', unlockWebAudioOnGesture, { passive: true });

    function canUseUnifiedCodexVoice() {
      if (sharedVoiceWireFailed && Date.now() < sharedVoiceWireRetryAfter) return false;
      const rt = stage?.realtime_voice || {};
      const model = rt.selected_model || 'gpt-realtime-2.1';
      if (model.startsWith('gemini')) return false;
      return !!(rt.ready && (rt.codex_webrtc_ready || rt.has_openai_key));
    }

    function clearSharedWireIdleTimer(wire) {
      if (wire?.idleTimer) {
        clearTimeout(wire.idleTimer);
        wire.idleTimer = null;
      }
    }

    function touchSharedWireIdleTimer(wire) {
      if (!wire || wire.micActive) return;
      clearSharedWireIdleTimer(wire);
      // Keep the shared single-voice WebRTC wire warm for 12 minutes of inactivity so both typing and Live Gesprek stay instant!
      wire.idleTimer = setTimeout(() => {
        if (sharedVoiceWire === wire && !wire.micActive) {
          closeUnifiedVoiceWire();
        }
      }, 12 * 60 * 1000);
    }

    function createSilentAudioTrack() {
      const ctx = ensureAudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      gain.gain.value = 0;
      const dest = ctx.createMediaStreamDestination();
      osc.connect(gain);
      gain.connect(dest);
      try { osc.start(); } catch (_e) {}
      const track = dest.stream.getAudioTracks()[0];
      return {
        track,
        stream: dest.stream,
        stop() {
          try { osc.stop(); } catch (_e) {}
          try { osc.disconnect(); } catch (_e) {}
          try { gain.disconnect(); } catch (_e) {}
          try { dest.stream.getTracks().forEach(t => t.stop()); } catch (_e) {}
        }
      };
    }

    function closeUnifiedVoiceWire(useKeepalive = false) {
      const wire = sharedVoiceWire;
      sharedVoiceWire = null;
      if (!wire) return;
      clearSharedWireIdleTimer(wire);
      if (wire.connectTimer) { clearTimeout(wire.connectTimer); wire.connectTimer = null; }
      if (wire.delegationWatchdog) { clearTimeout(wire.delegationWatchdog); wire.delegationWatchdog = null; }
      if (wire.ttsDoneResolve) {
        const fn = wire.ttsDoneResolve;
        wire.ttsDoneResolve = null;
        try { fn(); } catch (_e) {}
      }
      wire.micActive = false;
      wire.liveSess = null;
      try { wire.dc?.close(); } catch (_e) {}
      try { wire.pc?.close(); } catch (_e) {}
      try { wire.remoteSrc?.disconnect(); } catch (_e) {}
      try { wire.silent?.stop(); } catch (_e) {}
      const audioEl = $('rt-remote-audio');
      if (audioEl && !liveCallSession) {
        try { audioEl.pause(); audioEl.srcObject = null; } catch (_e) {}
      }
      if (wire.sessionId) {
        const body = JSON.stringify({ session_id: wire.sessionId });
        if (useKeepalive && navigator.sendBeacon) {
          try {
            navigator.sendBeacon(
              '/internal/v1/appliance/living/realtime/stop',
              new Blob([body], { type: 'application/json' })
            );
          } catch (_e) {}
        }
        fetch('/internal/v1/appliance/living/realtime/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body,
          keepalive: true
        }).catch(() => {});
      }
    }

    function noteSpokenTurnActivity() {
      fetch('/internal/v1/appliance/living/memory-sync', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}'
      }).catch(() => {});
    }

    async function ensureUnifiedVoiceWire({ model = '', voice = '', micStream = null, liveSess = null, forceReopen = false } = {}) {
      const rt = stage?.realtime_voice || {};
      const wantModel = model || rt.selected_model || 'gpt-realtime-2.1';
      const wantVoice = voice || rt.selected_voice || 'juniper';
      const wantMic = !!(micStream && micStream.getAudioTracks?.().length);
      const key = `${wantModel}::${wantVoice}::${wantMic ? 'mic' : 'tts'}`;

      if (
        !forceReopen &&
        !wantMic &&
        sharedVoiceWire &&
        sharedVoiceWire.requestedKey === key &&
        sharedVoiceWire.pc &&
        !['failed', 'closed'].includes(sharedVoiceWire.pc.connectionState) &&
        sharedVoiceWire.dc &&
        ['open', 'connecting'].includes(sharedVoiceWire.dc.readyState)
      ) {
        await sharedVoiceWire.readyPromise;
        return sharedVoiceWire;
      }

      if (!forceReopen && !wantMic && sharedVoiceWireConnecting && sharedVoiceWireConnectingKey === key) {
        return await sharedVoiceWireConnecting;
      }

      closeUnifiedVoiceWire();

      const connectPromise = (async () => {
        const ctx = ensureAudioCtx();
        // For Live Gesprek, attach the real hardware microphone track NATIVELY via pc.addTrack()
        // before createOffer() (avoids Chromium's replaceTrack WebAudio->hardware-mic silent bug!).
        // For passive typed replies & greetings, use a digital-silence track (zero mic prompt!).
        const silent = wantMic ? null : createSilentAudioTrack();
        // Include fast public STUN servers so real Chrome (including mDNS-masked pre-mic sessions
        // and home NAT routers) always gathers a routable `typ srflx` UDP candidate within ~150-350ms!
        const pc = new RTCPeerConnection({
          iceServers: [
            { urls: ['stun:stun.l.google.com:19302', 'stun:stun.cloudflare.com:3478'] }
          ]
        });
        const audioSender = wantMic
          ? pc.addTrack(micStream.getAudioTracks()[0], micStream)
          : pc.addTrack(silent.track, silent.stream);
        const dc = pc.createDataChannel('oai-events');

        let resolveReady = null;
        let rejectReady = null;
        let readySettled = false;
        const readyPromise = new Promise((res, rej) => {
          resolveReady = () => {
            if (readySettled) return;
            readySettled = true;
            if (wire.connectTimer) { clearTimeout(wire.connectTimer); wire.connectTimer = null; }
            wire.ready = true;
            res(wire);
          };
          rejectReady = err => {
            if (readySettled) return;
            readySettled = true;
            if (wire.connectTimer) { clearTimeout(wire.connectTimer); wire.connectTimer = null; }
            rej(err);
          };
        });

        const wire = {
          requestedKey: key,
          model: wantModel,
          voice: wantVoice,
          protocol: 'codex_v3',
          sessionId: null,
          data: null,
          pc,
          dc,
          audioSender,
          silent,
          remoteSrc: null,
          micActive: wantMic,
          liveSess: liveSess,
          ready: false,
          v3Started: false,
          activeSchema: 'ga',
          sentAltSchema: false,
          sentFallbackUpdate: false,
          evaTranscriptBuf: '',
          inFlightAssistantTurn: false,
          awaitingNewAssistantTurn: false,
          mutedByStop: false,
          ttsDoneResolve: null,
          connectTimer: null,
          delegationWatchdog: null,
          hadDelegation: false,
          idleTimer: null,
          readyPromise
        };
        sharedVoiceWire = wire;

        pc.ontrack = ev => {
          if (sharedVoiceWire !== wire) return;
          const remoteStream = ev.streams[0] || new MediaStream([ev.track]);
          const audioEl = $('rt-remote-audio');
          if (audioEl) {
            audioEl.srcObject = remoteStream;
            audioEl.muted = !audioEnabled || wire.mutedByStop;
            audioEl.play().then(() => {
              userUnlockedAudio = true;
              $('first-voice-unlock').hidden = true;
            }).catch(() => {
              if (!userUnlockedAudio) $('first-voice-unlock').hidden = false;
            });
          }
          try {
            const remSrc = ctx.createMediaStreamSource(remoteStream);
            wire.remoteSrc = remSrc;
            remSrc.connect(activeAnalyser);
          } catch (_e) {}
        };

        const handleWireDrop = (reason = 'webrtc_dropped') => {
          if (sharedVoiceWire !== wire) return;
          const activeSess = (wire.micActive && wire.liveSess && liveCallSession === wire.liveSess) ? wire.liveSess : null;
          if (!wire.ready) {
            sharedVoiceWireFailed = true;
            sharedVoiceWireRetryAfter = Date.now() + 20000;
            rejectReady(new Error(reason));
            closeUnifiedVoiceWire();
            if (activeSess && liveCallSession === activeSess) {
              startHybridContinuousVoiceSession(activeSess, reason);
            }
            return;
          }
          closeUnifiedVoiceWire();
          if (activeSess && liveCallSession === activeSess && activeSess.transport === 'webrtc') {
            if (activeSess.preferHybridFallback || !activeSess.connected) {
              sharedVoiceWireFailed = true;
              sharedVoiceWireRetryAfter = Date.now() + 20000;
              startHybridContinuousVoiceSession(activeSess, reason);
            } else {
              scheduleLiveCallReconnect();
            }
          }
        };

        pc.onconnectionstatechange = () => {
          if (sharedVoiceWire !== wire) return;
          if (['failed', 'disconnected'].includes(pc.connectionState)) {
            handleWireDrop(`pc_${pc.connectionState}`);
          } else if (pc.connectionState === 'connected') {
            liveReconnectAttempts = 0;
            if (wire.liveSess) wire.liveSess.connected = true;
          }
        };
        pc.oniceconnectionstatechange = () => {
          if (sharedVoiceWire !== wire) return;
          if (pc.iceConnectionState === 'failed') {
            handleWireDrop('ice_failed');
          }
        };

        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);

        // Gather public `typ srflx` STUN + host ICE candidates cleanly (60ms after first srflx, 1200ms max cap for mobile Wi-Fi).
        if (pc.iceGatheringState !== 'complete') {
          await new Promise(resolve => {
            let done = false;
            let hostFallbackTmr = null;
            const finish = () => {
              if (done) return;
              done = true;
              clearTimeout(tmr);
              if (hostFallbackTmr) clearTimeout(hostFallbackTmr);
              pc.removeEventListener('icegatheringstatechange', onGather);
              pc.removeEventListener('icecandidate', onCand);
              resolve();
            };
            const onGather = () => { if (pc.iceGatheringState === 'complete') finish(); };
            const onCand = ev => {
              if (!ev.candidate) { finish(); return; }
              const c = ev.candidate.candidate || '';
              if (c.includes('typ srflx')) {
                setTimeout(finish, 60);
              } else if (c && !hostFallbackTmr) {
                hostFallbackTmr = setTimeout(finish, 650);
              }
            };
            const tmr = setTimeout(finish, 1200);
            pc.addEventListener('icegatheringstatechange', onGather);
            pc.addEventListener('icecandidate', onCand);
          });
        }

        const fullOfferSdp = pc.localDescription?.sdp || offer.sdp;
        const res = await fetch('/internal/v1/appliance/living/realtime/webrtc', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            offer_sdp: fullOfferSdp,
            model: wantModel,
            voice: wantVoice,
            client_id: evaClientId,
            for_live_call: isPocketMode ? Boolean(wantMic && liveSess)
              : Boolean(liveCallSession || userIntendedLiveCall)
          })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.answer_sdp) {
          sharedVoiceWireFailed = true;
          sharedVoiceWireRetryAfter = Date.now() + 20000;
          const err = new Error(data.detail || `WebRTC fout (${res.status})`);
          rejectReady(err);
          closeUnifiedVoiceWire();
          throw err;
        }
        if (sharedVoiceWire !== wire) {
          throw new Error('voice_wire_superseded');
        }

        wire.sessionId = data.session_id || null;
        wire.data = data;
        wire.model = data.model || wantModel;
        wire.voice = data.voice || wantVoice;
        const isCodexV3 = data.protocol === 'codex_v3' || data.backend === 'chatgpt_codex_webrtc';
        wire.protocol = isCodexV3 ? 'codex_v3' : 'openai_realtime';

        // Watchdog: give home routers/NAT & mobile Wi-Fi up to 10.5s after SDP answer for ICE+DTLS DataChannel open!
        wire.connectTimer = setTimeout(() => {
          if (sharedVoiceWire === wire && !wire.ready) {
            handleWireDrop('webrtc_timeout');
          }
        }, 10500);

        dc.onopen = () => {
          if (sharedVoiceWire !== wire) return;
          liveReconnectAttempts = 0;
          if (isCodexV3) {
            // Codex v3 prompt/voice are configured in `thread/realtime/start`; wait for `session.started` (3.5s safety fallback, #66).
            setTimeout(() => {
              if (sharedVoiceWire === wire && dc.readyState === 'open' && !wire.ready) {
                resolveReady();
              }
            }, 3500);
            return;
          }
          if (data.session_update) {
            wire.activeSchema = data.session_update.session?.type === 'realtime' ? 'ga' : 'beta';
            dc.send(JSON.stringify(data.session_update));
          }
          resolveReady();
        };

        dc.onmessage = async msgEv => {
          if (sharedVoiceWire !== wire) return;
          let ev;
          try { ev = JSON.parse(msgEv.data); } catch (_e) { return; }
          const t = ev.type || '';
          const sess = (wire.micActive && wire.liveSess && liveCallSession === wire.liveSess) ? wire.liveSess : null;

          // --- A. Codex v3 FramelessBidi WebRTC protocol ---
          if (isCodexV3) {
            if (t === 'session.started') {
              wire.v3Started = true;
              resolveReady();
              if (sess) {
                touchConversationActivity();
                syncLiveCallUi(`🟢 Doorlopend gesprek actief (${wire.model}) — praat maar!`);
                sess.triggerInitialTurnOnce?.();
              }
              return;
            }
            if (t === 'turn.created') {
              const role = ev.turn?.role || '';
              if (role === 'user') {
                wire.turnHadDelegation = false;
                if (sess) {
                  touchConversationActivity();
                  stopSpeaking();
                  wire.evaTranscriptBuf = '';
                  sess.userTranscriptAcc = '';
                  $('eva-subtitle').textContent = '🟢 Eva hoort je…';
                }
              } else if (role === 'assistant') {
                if (wire.delegationWatchdog) {
                  clearTimeout(wire.delegationWatchdog);
                  wire.delegationWatchdog = null;
                }
                wire.inFlightAssistantTurn = true;
                wire.awaitingNewAssistantTurn = false;
                wire.outputBufferStopped = false;
                wire.mutedByStop = false;
                wire.resetSafetyTimer?.();
                const audioEl = $('rt-remote-audio');
                if (audioEl) audioEl.muted = !audioEnabled;
                ttsSpeaking = true;
                wire.evaTranscriptBuf = '';
                if (sess) touchConversationActivity();
              }
              return;
            }
            if (t === 'input_transcript.added') {
              if (sess) {
                touchConversationActivity();
                const rawPiece = String(ev.transcript || ev.delta || ev.text || '');
                const piece = rawPiece.trim();
                if (piece) {
                  const prevAcc = String(sess.userTranscriptAcc || '').trim();
                  if (ev.transcript) {
                    const pLow = piece.toLowerCase();
                    const prevLow = prevAcc.toLowerCase();
                    if (!prevAcc || pLow.startsWith(prevLow.slice(0, Math.min(18, prevLow.length)))) {
                      sess.userTranscriptAcc = piece;
                    } else if (!prevLow.endsWith(pLow)) {
                      sess.userTranscriptAcc = (prevAcc + ' ' + piece).trim();
                    }
                  } else {
                    sess.userTranscriptAcc = (prevAcc + ' ' + piece).trim();
                  }
                  sess.partialUserTranscript = sess.userTranscriptAcc || piece;
                  $('eva-subtitle').textContent = `🎙️ Jij: "${sess.partialUserTranscript}"`;
                  if (GOODBYE_PHRASE_RE.test(sess.partialUserTranscript) || GOODBYE_PHRASE_RE.test(piece)) {
                    scheduleGoodbyeHangup(sess);
                  }
                }
              }
              return;
            }
            if (t === 'output_transcript.added') {
              const piece = String(ev.delta || ev.transcript || ev.text || '');
              if (piece) {
                if (!wire.mutedByStop) ttsSpeaking = true;
                wire.evaTranscriptBuf += piece;
                if (sess) {
                  touchConversationActivity();
                  $('eva-subtitle').textContent = wire.evaTranscriptBuf.trim();
                }
              }
              return;
            }
            if (t === 'delegation.created') {
              wire.hadDelegation = true;
              wire.turnHadDelegation = true;
              wire.lastDelegationAtMs = Date.now();
              evaThinkingNow = true;
              setBackgroundStatusBanner('⏳ Eva zoekt het uit…');
              refreshStage().catch(() => {});
              if (sess) {
                touchConversationActivity();
                $('eva-subtitle').textContent = '⏳ Eva zoekt het uit…';
              }
              if (wire.delegationWatchdog) clearTimeout(wire.delegationWatchdog);
              const delegationStartedAt = Date.now();
              const checkDelegationProgress = async () => {
                wire.delegationWatchdog = null;
                if (sharedVoiceWire !== wire || !wire.hadDelegation || wire.inFlightAssistantTurn) return;
                try {
                  const pr = await fetch('/internal/v1/appliance/living/proactive/poll', {
                    method: 'POST',
                    credentials: 'same-origin',
                    cache: 'no-store',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ since_ms: delegationStartedAt - 1000, client_id: evaClientId })
                  });
                  if (pr.ok) {
                    const pd = await pr.json();
                    if (pd?.active_work?.running) {
                      const secs = pd.active_work.elapsed_s || Math.round((Date.now() - delegationStartedAt) / 1000);
                      const stepBit = pd.active_work.latest_step ? ` · ${pd.active_work.latest_step}` : '';
                      const statusMsg = `🛠️ Eva (${secs}s)${stepBit}`;
                      setBackgroundStatusBanner(statusMsg);
                      if (sess && !ttsSpeaking) $('eva-subtitle').textContent = statusMsg;
                      refreshStage().catch(() => {});
                      wire.delegationWatchdog = setTimeout(checkDelegationProgress, 1500);
                      return;
                    }
                    const doneVoiceEv = (pd?.messages || []).find(m => (m.kind === 'voice_delegation' || m.kind === 'work_return') && (m.created_ms || 0) >= delegationStartedAt - 500);
                    if (doneVoiceEv?.open_spatial_tab) {
                      if (activeDrawer) closeDrawer();
                      spatialVisible = true;
                      activeSpatialTab = doneVoiceEv.open_spatial_tab;
                      lastSpatialSignature = '';
                      renderSpatialStage();
                    }
                    if (doneVoiceEv?.navigate_url) {
                      scheduleLocalNavigation(doneVoiceEv.navigate_url);
                    }
                    if (doneVoiceEv?.live_followup) {
                      queueLiveVoiceFollowup(doneVoiceEv);
                      wire.hadDelegation = false;
                      evaThinkingNow = false;
                      return;
                    }
                    if (doneVoiceEv && (Date.now() - delegationStartedAt) < 42000) {
                      refreshStage().catch(() => {});
                      // Backend finished; give Codex v3 stream a moment to deliver spoken audio!
                      wire.delegationWatchdog = setTimeout(checkDelegationProgress, 2000);
                      return;
                    }
                    if (doneVoiceEv && doneVoiceEv.text) {
                      wire.hadDelegation = false;
                      wire.lastDelegationAtMs = Date.now();
                      evaThinkingNow = false;
                      await refreshStage();
                      if (Array.isArray(doneVoiceEv.applied_changes)) doneVoiceEv.applied_changes.forEach(pushHeardCard);
                      if (doneVoiceEv.conjure_panel) openDrawer(doneVoiceEv.conjure_panel, null, doneVoiceEv.conjure_preset || null);
                      setBackgroundStatusBanner('✅ Opdracht afgerond!', { isDone: true });
                      setTimeout(() => { if (!bgApplyRunning) setBackgroundStatusBanner(''); }, 3200);
                      const cleanDone = stripSpokenMarkdown(doneVoiceEv.text) || doneVoiceEv.text;
                      $('eva-subtitle').textContent = cleanDone;
                      if (wire.dc?.readyState === 'open') {
                        sendExactSpeechOverLiveSession(wire, cleanDone);
                      } else {
                        enqueueSpeechClause(cleanDone, { reset: false, updateSubtitle: false });
                      }
                      return;
                    }
                  }
                } catch (_e) {}

                if ((Date.now() - delegationStartedAt) < 36000) {
                  wire.delegationWatchdog = setTimeout(checkDelegationProgress, 8000);
                  return;
                }
                wire.hadDelegation = false;
                evaThinkingNow = false;
                // Lack of audio is not evidence that the underlying command never ran.
                // Keep watching for its existing result; never send the same command a second time.
                setBackgroundStatusBanner('Ik kan nog niet bevestigen wat er met je opdracht is gebeurd.');
                refreshStage().catch(() => {});
                pollBackgroundWorkReturns().catch(() => {});
              };
              wire.delegationWatchdog = setTimeout(checkDelegationProgress, 1200);
              return;
            }
            if (t === 'turn.done') {
              const role = ev.turn?.role || '';
              const rawFinal = String(ev.turn?.transcript || '').trim();
              if (role === 'user') {
                sess?.flushBioVoiceCheck?.(true);
                const accText = String(sess?.partialUserTranscript || sess?.userTranscriptAcc || '').trim();
                let finalText = rawFinal || accText;
                if (rawFinal && accText.length > rawFinal.length + 4) {
                  const rLow = rawFinal.toLowerCase();
                  const aLow = accText.toLowerCase();
                  if (aLow.endsWith(rLow) || !rLow.startsWith(aLow.slice(0, Math.min(14, aLow.length)))) {
                    finalText = aLow.endsWith(rLow) ? accText : `${accText} ${rawFinal}`.trim();
                  }
                }
                if (sess && finalText) {
                  touchConversationActivity();
                  sess.lastUserTranscript = finalText;
                  sess.partialUserTranscript = '';
                  sess.userTranscriptAcc = '';
                  $('eva-subtitle').textContent = `🎙️ Jij: "${finalText}"`;
                  if (GOODBYE_PHRASE_RE.test(finalText)) {
                    scheduleGoodbyeHangup(sess);
                  }
                }
              } else if (role === 'assistant') {
                if (wire.delegationWatchdog) {
                  clearTimeout(wire.delegationWatchdog);
                  wire.delegationWatchdog = null;
                }
                wire.inFlightAssistantTurn = false;
                evaThinkingNow = false;
                const finishedEva = rawFinal || wire.evaTranscriptBuf.trim();
                wire.evaTranscriptBuf = '';
                const delegatedInTurn = !!wire.turnHadDelegation || !!wire.hadDelegation;
                wire.turnHadDelegation = false;
                if (delegatedInTurn) wire.lastDelegationAtMs = Date.now();
                if (wire.hadDelegation) {
                  wire.hadDelegation = false;
                  setBackgroundStatusBanner('✅ Opdracht uitgevoerd!', { isDone: true });
                  setTimeout(() => { if (!bgApplyRunning) setBackgroundStatusBanner(''); }, 2800);
                  refreshStage().catch(() => {});
                  pollBackgroundWorkReturns().catch(() => {});
                }
                const pendingDoneFn = !wire.awaitingNewAssistantTurn ? wire.ttsDoneResolve : null;
                if (pendingDoneFn) wire.ttsDoneResolve = null;
                waitForWebrtcPlaybackDrain(wire, 14000).then(() => {
                  if (!wire.inFlightAssistantTurn) ttsSpeaking = false;
                  if (pendingDoneFn) {
                    try { pendingDoneFn(); } catch (_e) {}
                  }
                  drainLiveVoiceFollowups().catch(() => {});
                  if (sess && sess.sleepAfterReply && liveCallSession === sess) {
                    stopRealtimeLiveCall(
                      wakeSentinelEnabled
                        ? '💤 Tot zo! Ik luister op de achtergrond weer lokaal naar "Hé Eva".'
                        : '👋 Gesprek afgesloten. Klik op 🎙️ wanneer je weer wilt praten.'
                    );
                  }
                });
                if (sess) {
                  touchConversationActivity();
                  const spokenUser = (sess.lastUserTranscript || sess.partialUserTranscript || '').trim();
                  if (finishedEva) {
                    $('eva-subtitle').textContent = finishedEva;
                    sess.lastUserTranscript = '';
                    appendTranscriptTurn(spokenUser, finishedEva, '🎙️ Live');
                    noteSpokenTurnActivity();
                  }
                  if (sess.sleepAfterReply) {
                    // Handled after playback drain above so farewell speech never cuts off!
                  } else if (
                    !delegatedInTurn &&
                    (Date.now() - (wire.lastDelegationAtMs || 0)) > 18000 &&
                    (Date.now() - (wire.lastFallbackDispatchMs || 0)) > 18000 &&
                    spokenUser.length >= 12 &&
                    !GOODBYE_PHRASE_RE.test(spokenUser) &&
                    UNBACKED_PROMISE_RE.test(finishedEva)
                  ) {
                    wire.lastFallbackDispatchMs = Date.now();
                    wire.lastDelegationAtMs = Date.now();
                    // Safety net: if the voice model verbally promised 'ik ga kijken / ermee bezig' without calling delegation,
                    // immediately dispatch the real request to Eva's Core so it genuinely executes & shows on the Opdrachten card!
                    setBackgroundStatusBanner('🛠️ Eva voert je gesproken opdracht nu echt uit…');
                    setTimeout(() => refreshStage().catch(() => {}), 350);
                    const activeSp = sess?.currentSpeakerMatch || (window._lastEvaSpeakerMatch && (Date.now() - window._lastEvaSpeakerMatch.at < 28000) ? window._lastEvaSpeakerMatch.match : null);
                    fetch('/internal/v1/appliance/living/turn', {
                      method: 'POST',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify({ text: spokenUser, channel: '🎙️ Live Spraak', speaker_match: activeSp })
                    }).then(r => r.json()).then(d => {
                      setBackgroundStatusBanner('✅ Opdracht afgerond!', { isDone: true });
                      setTimeout(() => { if (!bgApplyRunning) setBackgroundStatusBanner(''); }, 3200);
                      if (d?.stage) applyStageState(d.stage, { preserveDrawerInputs: !!activeDrawer });
                      if (Array.isArray(d?.applied_changes)) d.applied_changes.forEach(pushHeardCard);
                      if (d?.conjure_panel) openDrawer(d.conjure_panel, null, d.conjure_preset || null);
                      const cleanAutoReply = stripSpokenMarkdown(d?.reply_text || '') || String(d?.reply_text || '').trim();
                      if (cleanAutoReply) {
                        $('eva-subtitle').textContent = cleanAutoReply;
                        appendTranscriptTurn('', cleanAutoReply, '🛠️ Uitkomst');
                        if (liveCallSession === sess && wire.dc?.readyState === 'open') {
                          sendExactSpeechOverLiveSession(wire, cleanAutoReply);
                        } else {
                          enqueueSpeechClause(cleanAutoReply, { reset: false, updateSubtitle: false });
                        }
                      }
                    }).catch(() => {
                      setBackgroundStatusBanner('');
                    });
                  }
                }
              }
              return;
            }
            if (t === 'error' || t === 'session.closed') {
              console.warn('[Eva Codex v3 voice]', t, ev);
              if (!wire.v3Started || t === 'session.closed') {
                handleWireDrop(ev.message || t);
              }
              return;
            }
            return;
          }

          // --- B. Direct OpenAI Platform `/v1/realtime` WebRTC protocol ---
          if (t === 'session.created' && dc.readyState === 'open') {
            const serverIsGa = ev.session?.type === 'realtime' || !!ev.session?.audio;
            if (serverIsGa && wire.activeSchema !== 'ga' && data.session_update_ga) {
              wire.activeSchema = 'ga';
              dc.send(JSON.stringify(data.session_update_ga));
            } else if (!serverIsGa && wire.activeSchema !== 'beta' && data.session_update_beta) {
              wire.activeSchema = 'beta';
              dc.send(JSON.stringify(data.session_update_beta));
            }
            return;
          }
          if (t === 'error') {
            console.warn('[Eva OpenAI Realtime error]', ev);
            if (!wire.sentAltSchema && dc.readyState === 'open') {
              wire.sentAltSchema = true;
              const alt = wire.activeSchema === 'ga' ? data.session_update_beta : data.session_update_ga;
              if (alt) { dc.send(JSON.stringify(alt)); return; }
            }
            if (!wire.sentFallbackUpdate && data.session_update_fallback && dc.readyState === 'open') {
              wire.sentFallbackUpdate = true;
              dc.send(JSON.stringify(data.session_update_fallback));
            }
            return;
          }
          if (t === 'response.created') {
            wire.inFlightAssistantTurn = true;
            wire.awaitingNewAssistantTurn = false;
            wire.outputBufferStopped = false;
            wire.mutedByStop = false;
            wire.resetSafetyTimer?.();
            const audioEl = $('rt-remote-audio');
            if (audioEl) audioEl.muted = !audioEnabled;
          } else if (t === 'output_audio_buffer.started') {
            wire.outputBufferStopped = false;
            if (!wire.mutedByStop) ttsSpeaking = true;
            wire.resetSafetyTimer?.();
          } else if (t === 'output_audio_buffer.stopped' || t === 'output_audio_buffer.cleared') {
            wire.outputBufferStopped = true;
          } else if (t === 'input_audio_buffer.speech_started') {
            if (sess) {
              touchConversationActivity();
              stopSpeaking();
              wire.evaTranscriptBuf = '';
              $('eva-subtitle').textContent = '🟢 Eva luistert…';
            }
          } else if (t === 'input_audio_buffer.speech_stopped') {
            sess?.flushBioVoiceCheck?.(true);
          } else if (t === 'conversation.item.input_audio_transcription.completed' && ev.transcript) {
            sess?.flushBioVoiceCheck?.(true);
            if (sess) {
              touchConversationActivity();
              const cleanTr = ev.transcript.trim();
              sess.lastUserTranscript = cleanTr;
              $('eva-subtitle').textContent = `🎙️ Jij: "${cleanTr}"`;
              if (GOODBYE_PHRASE_RE.test(cleanTr)) {
                scheduleGoodbyeHangup(sess);
              }
            }
          } else if ((t === 'response.audio_transcript.delta' || t === 'response.output_audio_transcript.delta') && ev.delta) {
            if (!wire.mutedByStop) ttsSpeaking = true;
            wire.resetSafetyTimer?.();
            wire.evaTranscriptBuf += ev.delta;
            if (sess) {
              touchConversationActivity();
              $('eva-subtitle').textContent = wire.evaTranscriptBuf;
            }
          } else if (t === 'response.done') {
            wire.inFlightAssistantTurn = false;
            const pendingDoneFn = !wire.awaitingNewAssistantTurn ? wire.ttsDoneResolve : null;
            if (pendingDoneFn) wire.ttsDoneResolve = null;
            const finishedEva = (wire.evaTranscriptBuf || '').trim();
            wire.evaTranscriptBuf = '';
            if (sess) {
              touchConversationActivity();
              if (finishedEva) {
                sess.lastUserTranscript = '';
                noteSpokenTurnActivity();
              }
            }
            waitForWebrtcPlaybackDrain(wire, 14000).then(() => {
              if (!wire.inFlightAssistantTurn) ttsSpeaking = false;
              if (pendingDoneFn) {
                try { pendingDoneFn(); } catch (_e) {}
              }
              if (sess && sess.sleepAfterReply && liveCallSession === sess) {
                stopRealtimeLiveCall(
                  wakeSentinelEnabled
                    ? '💤 Tot zo! Ik luister op de achtergrond weer lokaal naar "Hé Eva".'
                    : '👋 Gesprek afgesloten. Klik op 🎙️ wanneer je weer wilt praten.'
                );
              }
            });
          } else if (t === 'response.function_call_arguments.done') {
            if (sess) touchConversationActivity();
            const fnName = ev.name || '';
            const callId = ev.call_id || '';
            let args = {};
            try { args = JSON.parse(ev.arguments || '{}'); } catch (_e) {}

            let outputObj = { ok: true };
            if (fnName === 'snel_huis_lezen_of_bedienen' || fnName === 'gebruik_eigen_vaardigheid_of_kluis') {
              const r = await fetch('/internal/v1/appliance/living/fast-action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ tool: fnName, args })
              });
              const d = await r.json();
              if (d?.stage) applyStageState(d.stage, { preserveDrawerInputs: !!activeDrawer });
              outputObj = d;
            } else if (fnName === 'open_scherm_paneel') {
              const p = args.paneel || 'integrations';
              openDrawer(p);
              outputObj = { ok: true, geopend: p };
            } else if (fnName === 'zet_visite_modus') {
              const heardCtx = String(sess?.lastUserTranscript || sess?.partialUserTranscript || '').toLowerCase();
              if (heardCtx && !/\b(visite|gast|gasten|bezoek|priv[eé]|schild|borrel|vrienden|alleen|onder ons)\b/.test(heardCtx)) {
                outputObj = { ok: false, genegeerd: true, reden: 'Geen expliciete verwijzing naar visite of privéschild gehoord.' };
              } else {
                const r = await fetch('/internal/v1/appliance/living/guest-mode', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ enabled: !!args.actief })
                });
                const d = await r.json();
                if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: !!activeDrawer });
                outputObj = { ok: true, visite_modus: !!args.actief };
              }
            } else if (fnName === 'bekijk_camera_beeld') {
              const visRes = await captureOrFetchVisionLook(args.camera_hint || '', args.vraag || 'Beschrijf wat of wie je ziet.');
              outputObj = visRes.ok
                ? { camera: visRes.camera_label, waarneming_nl: visRes.summary_nl }
                : { fout: visRes.detail || 'Kon camerabeeld niet ophalen.' };
            } else {
              const verzoek = String(args.verzoek || '').trim() || 'Kijk even in huis';
              if (sess?.pendingBioCheckPromise) {
                await Promise.race([sess.pendingBioCheckPromise, new Promise(r => setTimeout(r, 350))]);
              }
              const activeSp = sess?.currentSpeakerMatch || (window._lastEvaSpeakerMatch && (Date.now() - window._lastEvaSpeakerMatch.at < 28000) ? window._lastEvaSpeakerMatch.match : null);
              const r = await fetch('/internal/v1/appliance/living/turn', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text: verzoek, channel: '🎙️ Live Spraak', speaker_match: activeSp })
              });
              const d = await r.json();
              if (r.ok) {
                if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: !!activeDrawer });
                if (Array.isArray(d.applied_changes)) d.applied_changes.forEach(pushHeardCard);
                if (d.conjure_preset) selectedIntegrationPreset = d.conjure_preset;
                if (d.conjure_panel && (activeDrawer !== 'wizard' || d.conjure_panel === 'wizard')) {
                  openDrawer(d.conjure_panel, null, d.conjure_preset || null);
                }
                outputObj = { geverifieerd_resultaat_uit_eva_kern: d.reply_text || 'Uitgevoerd.' };
              } else {
                outputObj = { fout: d.detail || 'Kon actie niet uitvoeren.' };
              }
            }

            if (dc.readyState === 'open' && callId) {
              dc.send(JSON.stringify({
                type: 'conversation.item.create',
                item: {
                  type: 'function_call_output',
                  call_id: callId,
                  output: JSON.stringify(outputObj)
                }
              }));
              dc.send(JSON.stringify({ type: 'response.create' }));
            }
          }
        };

        await pc.setRemoteDescription({ type: 'answer', sdp: data.answer_sdp });
        await readyPromise;
        if (!wire.micActive) touchSharedWireIdleTimer(wire);
        return wire;
      })();

      sharedVoiceWireConnecting = connectPromise;
      sharedVoiceWireConnectingKey = key;
      try {
        return await connectPromise;
      } finally {
        if (sharedVoiceWireConnecting === connectPromise) {
          sharedVoiceWireConnecting = null;
          sharedVoiceWireConnectingKey = '';
        }
      }
    }

    function splitIntoSpokenChunks(rawText, maxChars = 420) {
      const clean = String(rawText || '').replace(/\\s+/g, ' ').trim();
      if (!clean) return [];
      const bound = Math.max(140, maxChars);
      if (clean.length <= bound) return [clean];
      const sentences = clean.split(/(?<=[.!?])\\s+/).map(s => s.trim()).filter(Boolean);
      const chunks = [];
      let current = '';
      const pushLongSentence = sent => {
        let rem = sent;
        while (rem.length > bound) {
          let cut = rem.lastIndexOf(', ', bound);
          if (cut < Math.floor(bound / 3)) cut = rem.lastIndexOf(' ', bound);
          if (cut <= 0) cut = bound;
          else if (rem[cut] === ',') cut += 1;
          chunks.push(rem.slice(0, cut).trim());
          rem = rem.slice(cut).trim();
        }
        return rem;
      };
      for (const sent of sentences) {
        if (!current) {
          current = sent.length <= bound ? sent : pushLongSentence(sent);
        } else if (current.length + 1 + sent.length <= bound) {
          current = `${current} ${sent}`;
        } else {
          chunks.push(current);
          current = sent.length <= bound ? sent : pushLongSentence(sent);
        }
      }
      if (current) chunks.push(current);
      return chunks;
    }

    function waitForWebrtcPlaybackDrain(wire, maxTailMs = 14000) {
      return new Promise(resolve => {
        if (!wire || sharedVoiceWire !== wire || wire.mutedByStop) {
          resolve();
          return;
        }
        if (wire.outputBufferStopped === true) {
          setTimeout(resolve, 110);
          return;
        }
        const startedAt = Date.now();
        let quietTicks = 0;
        const iv = setInterval(() => {
          if (!wire || sharedVoiceWire !== wire || wire.mutedByStop || wire.inFlightAssistantTurn) {
            clearInterval(iv);
            resolve();
            return;
          }
          if (wire.outputBufferStopped === true || (Date.now() - startedAt) >= maxTailMs) {
            clearInterval(iv);
            resolve();
            return;
          }
          if (activeAnalyser && freqBins) {
            try {
              activeAnalyser.getByteFrequencyData(freqBins);
              let sum = 0;
              const n = Math.min(48, freqBins.length);
              for (let i = 0; i < n; i++) sum += freqBins[i];
              const avg = n > 0 ? (sum / n) : 0;
              if (avg < 3.2) {
                quietTicks += 1;
                if (quietTicks >= 5) {
                  clearInterval(iv);
                  resolve();
                  return;
                }
              } else {
                quietTicks = 0;
              }
            } catch (_e) {
              if ((Date.now() - startedAt) >= 900) {
                clearInterval(iv);
                resolve();
              }
            }
          } else if ((Date.now() - startedAt) >= 900) {
            clearInterval(iv);
            resolve();
          }
        }, 80);
      });
    }

    async function sendExactSpeechOverLiveSession(wire, fullText) {
      if (!wire || !wire.dc || wire.dc.readyState !== 'open') return;
      const chunks = splitIntoSpokenChunks(fullText, 460);
      if (!chunks.length) return;
      const myGen = speechGen;
      if (wire.inFlightAssistantTurn) {
        await waitForWebrtcPlaybackDrain(wire, 9000);
      }
      for (const piece of chunks) {
        if (myGen !== speechGen || !audioEnabled || !wire.dc || wire.dc.readyState !== 'open' || wire.mutedByStop) break;
        const proto = wire.protocol || 'codex_v3';
        await new Promise(resolve => {
          let settled = false;
          const finishPiece = () => {
            if (settled) return;
            settled = true;
            clearTimeout(pieceSafety);
            if (wire.ttsDoneResolve === finishPiece) wire.ttsDoneResolve = null;
            resolve();
          };
          wire.awaitingNewAssistantTurn = false;
          wire.ttsDoneResolve = finishPiece;
          let pieceSafety = setTimeout(finishPiece, Math.max(9000, Math.min(180000, piece.length * 150 + 9000)));
          wire.resetSafetyTimer = () => {
            if (!settled) {
              clearTimeout(pieceSafety);
              pieceSafety = setTimeout(finishPiece, Math.max(9000, Math.min(180000, piece.length * 150 + 9000)));
            }
          };
          try {
            if (proto === 'codex_v3') {
              wire.dc.send(JSON.stringify({
                type: 'session.context.append',
                channel: 'commentary',
                content: [{ type: 'input_text', text: `Spreek exact uit: ${JSON.stringify(piece)}` }]
              }));
              wire.dc.send(JSON.stringify({
                type: 'session.context.append',
                channel: 'speakable',
                content: [{ type: 'input_text', text: piece }]
              }));
            } else {
              wire.dc.send(JSON.stringify({
                type: 'response.create',
                response: {
                  instructions: `Spreek deze Nederlandse tekst precies één keer warm en vloeiend uit zonder iets toe te voegen of weg te laten: ${JSON.stringify(piece)}`
                }
              }));
            }
          } catch (_e) {
            finishPiece();
          }
        });
      }
    }

    async function speakTextOverSharedWire(wire, text, gen) {
      if (!wire || !wire.dc || wire.dc.readyState !== 'open' || gen !== speechGen || !audioEnabled) return;
      const clean = String(text || '').trim();
      if (!clean) return;
      touchSharedWireIdleTimer(wire);

      const audioEl = $('rt-remote-audio');
      if (audioEl) {
        if (!wire.inFlightAssistantTurn) {
          wire.mutedByStop = false;
          audioEl.muted = !audioEnabled;
        }
        try {
          await audioEl.play();
          userUnlockedAudio = true;
          $('first-voice-unlock').hidden = true;
        } catch (_playErr) {
          if (!userUnlockedAudio) {
            $('first-voice-unlock').hidden = false;
            return;
          }
        }
      }
      if (gen !== speechGen || wire.dc.readyState !== 'open') return;

      wire.awaitingNewAssistantTurn = true;
      await new Promise((resolve, reject) => {
        let finished = false;
        const safetyMs = Math.max(9000, Math.min(180000, clean.length * 150 + 9000));
        let safetyTimer = null;
        const done = () => {
          if (finished) return;
          finished = true;
          if (safetyTimer) clearTimeout(safetyTimer);
          clearTimeout(turnStartTimer);
          wire.resetSafetyTimer = null;
          if (wire.ttsDoneResolve === done) wire.ttsDoneResolve = null;
          resolve();
        };
        const failStart = () => {
          if (finished) return;
          if (!wire.awaitingNewAssistantTurn || wire.inFlightAssistantTurn || ttsSpeaking) return;
          finished = true;
          if (safetyTimer) clearTimeout(safetyTimer);
          wire.resetSafetyTimer = null;
          if (wire.ttsDoneResolve === done) wire.ttsDoneResolve = null;
          // Mute & close the WebRTC wire BEFORE falling back to Edge TTS so two different voices can NEVER overlap!
          wire.mutedByStop = true;
          const remEl = $('rt-remote-audio');
          if (remEl) remEl.muted = true;
          if (!liveCallSession) closeUnifiedVoiceWire();
          sharedVoiceWireFailed = true;
          sharedVoiceWireRetryAfter = Date.now() + 25000;
          reject(new Error('webrtc_tts_no_turn'));
        };
        wire.ttsDoneResolve = done;
        const turnStartTimer = setTimeout(failStart, 6500);
        safetyTimer = setTimeout(done, safetyMs);
        wire.resetSafetyTimer = () => {
          if (!finished) {
            clearTimeout(safetyTimer);
            safetyTimer = setTimeout(done, safetyMs);
          }
        };
        try {
          if (wire.protocol === 'codex_v3') {
            wire.dc.send(JSON.stringify({
              type: 'session.context.append',
              channel: 'commentary',
              content: [{ type: 'input_text', text: `Spreek exact uit: ${JSON.stringify(clean)}` }]
            }));
            wire.dc.send(JSON.stringify({
              type: 'session.context.append',
              channel: 'speakable',
              content: [{ type: 'input_text', text: clean }]
            }));
          } else {
            wire.dc.send(JSON.stringify({
              type: 'response.create',
              response: {
                instructions: `Spreek deze Nederlandse tekst precies één keer warm en vloeiend uit zonder iets toe te voegen of weg te laten: ${JSON.stringify(clean)}`
              }
            }));
          }
        } catch (_sendErr) {
          done();
        }
      });
    }

    async function drainUnifiedSpeechQueue() {
      if (unifiedSpeechDraining) return;
      unifiedSpeechDraining = true;
      try {
        while (unifiedSpeechQueue.length > 0) {
          const item = unifiedSpeechQueue.shift();
          if (item.gen !== speechGen || !audioEnabled) continue;
          if (liveCallSession && liveCallSession.transport !== 'hybrid_https') continue;
          if (!canUseUnifiedCodexVoice()) {
            const bufPromise = fetchNeuralBuffer(item.text, item.gen);
            speechQueue.push({ gen: item.gen, text: item.text, bufPromise });
            drainSpeechQueue();
            continue;
          }
          try {
            const wire = await ensureUnifiedVoiceWire();
            if (item.gen !== speechGen || !audioEnabled) continue;
            if (liveCallSession && liveCallSession.transport !== 'hybrid_https') continue;
            await speakTextOverSharedWire(wire, item.text, item.gen);
          } catch (_err) {
            if (item.gen === speechGen && audioEnabled) {
              const bufPromise = fetchNeuralBuffer(item.text, item.gen);
              speechQueue.push({ gen: item.gen, text: item.text, bufPromise });
              drainSpeechQueue();
            }
          }
        }
      } finally {
        unifiedSpeechDraining = false;
        if (unifiedSpeechQueue.length === 0 && speechQueue.length === 0 && !liveCallSession) {
          ttsSpeaking = false;
        }
      }
    }

    function ensureAudioCtx() {
      if (!currentAudioCtx) currentAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
      if (currentAudioCtx.state === 'suspended') currentAudioCtx.resume().catch(() => {});
      if (!activeAnalyser) {
        activeAnalyser = currentAudioCtx.createAnalyser();
        activeAnalyser.fftSize = 512;
        activeAnalyser.smoothingTimeConstant = 0.62;
        freqBins = new Uint8Array(activeAnalyser.frequencyBinCount);
      }
      return currentAudioCtx;
    }

    function playWakeChime() {
      if (!audioEnabled) return;
      try {
        const ctx = ensureAudioCtx();
        const now = ctx.currentTime;
        const gain = ctx.createGain();
        gain.gain.setValueAtTime(0.0001, now);
        gain.gain.exponentialRampToValueAtTime(0.085, now + 0.025);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.24);
        gain.connect(ctx.destination);
        const osc1 = ctx.createOscillator();
        osc1.type = 'sine';
        osc1.frequency.setValueAtTime(587.33, now);
        osc1.frequency.exponentialRampToValueAtTime(880.0, now + 0.13);
        osc1.connect(gain);
        osc1.start(now);
        osc1.stop(now + 0.25);
      } catch (_e) {}
    }

    function stopSpeaking() {
      speechGen += 1;
      speechQueue = [];
      unifiedSpeechQueue = [];
      ttsSpeaking = false;
      if (currentTtsAbort) {
        try { currentTtsAbort.abort(); } catch (_e) {}
        currentTtsAbort = null;
      }
      if (sharedVoiceWire && !sharedVoiceWire.micActive) {
        if (sharedVoiceWire.inFlightAssistantTurn) {
          sharedVoiceWire.mutedByStop = true;
          const audioEl = $('rt-remote-audio');
          if (audioEl) audioEl.muted = true;
          if (sharedVoiceWire.protocol === 'openai_realtime' && sharedVoiceWire.dc?.readyState === 'open') {
            try { sharedVoiceWire.dc.send(JSON.stringify({ type: 'response.cancel' })); } catch (_e) {}
          }
        }
        if (sharedVoiceWire.ttsDoneResolve) {
          const fn = sharedVoiceWire.ttsDoneResolve;
          sharedVoiceWire.ttsDoneResolve = null;
          try { fn(); } catch (_e) {}
        }
      }
      try { window.speechSynthesis?.cancel(); } catch (_e) {}
      if (currentSource) {
        try { currentSource.stop(); } catch (_e) {}
        currentSource = null;
      }
    }

    async function fetchNeuralBuffer(text, gen) {
      const clean = String(text || '').trim();
      if (!clean || !audioEnabled) return null;
      const ttsCtrl = new AbortController();
      currentTtsAbort = ttsCtrl;
      try {
        const res = await fetch('/internal/v1/appliance/living/speech', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: clean }),
          signal: ttsCtrl.signal
        });
        if (ttsCtrl.signal.aborted || gen !== speechGen || res.status !== 200) return null;
        const buf = await res.arrayBuffer();
        if (buf.byteLength <= 256) return null;
        const ctx = ensureAudioCtx();
        return await ctx.decodeAudioData(buf);
      } catch (_e) {
        return null;
      }
    }

    function stripSpokenMarkdown(raw) {
      return String(raw || '')
        .replace(/\\[([^\\]]+)\\]\\([^)]+\\)/g, '$1')
        .replace(/\\(\\s*https?:\\/\\/[^\\s)]+\\s*\\)/g, '')
        .replace(/\\*\\*([^*]+)\\*\\*/g, '$1')
        .replace(/\\s+([.,!?;:])/g, '$1')
        .trim();
    }

    function enqueueSpeechClause(text, { reset = false, updateSubtitle = true } = {}) {
      const clean = stripSpokenMarkdown(text);
      if (!clean) return;
      if (updateSubtitle) $('eva-subtitle').textContent = clean;
      if (!audioEnabled || (liveCallSession && liveCallSession.transport !== 'hybrid_https')) return;
      if (reset) stopSpeaking();
      const gen = speechGen;
      const chunks = splitIntoSpokenChunks(clean, 420);
      if (!chunks.length) return;
      if (canUseUnifiedCodexVoice()) {
        for (const piece of chunks) {
          unifiedSpeechQueue.push({ gen, text: piece });
        }
        drainUnifiedSpeechQueue();
        return;
      }
      // Fallback neural clause queue (prefetch first chunk immediately, fetch subsequent chunks smoothly in order)
      chunks.forEach((piece, idx) => {
        const bufPromise = idx === 0 ? fetchNeuralBuffer(piece, gen) : null;
        speechQueue.push({ gen, text: piece, bufPromise });
      });
      drainSpeechQueue();
    }

    function prefetchSpeech(text) {
      const clean = String(text || '').trim();
      if (!clean || !audioEnabled) return;
      if (canUseUnifiedCodexVoice()) {
        ensureUnifiedVoiceWire().catch(() => {});
        return;
      }
      fetch('/internal/v1/appliance/living/speech', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: clean })
      }).catch(() => {});
    }

    let bgApplyRunning = false;
    function setBackgroundStatusBanner(text, { isDone = false, pillText = '' } = {}) {
      const pill = $('hud-bg-status');
      const banner = $('drawer-bg-banner');
      if (!text) {
        if (pill) pill.hidden = true;
        if (banner) banner.hidden = true;
        return;
      }
      if (pill) {
        pill.hidden = false;
        const rawLabel = pillText || String(text).trim();
        pill.textContent = rawLabel.length > 42 ? rawLabel.slice(0, 41).trimEnd() + '…' : rawLabel;
      }
      if (banner) {
        banner.hidden = false;
        banner.style.borderColor = isDone ? 'rgba(16,185,129,0.6)' : 'rgba(56,189,248,0.52)';
        banner.style.background = isDone ? 'rgba(6,78,59,0.68)' : 'rgba(8,47,73,0.78)';
        banner.textContent = text;
      }
    }

    async function runBackgroundApply(statusText = '⚙️ Eva start op de achtergrond haar AI-kern & geheugen op (~20 sec) — je kunt gewoon alvast doorgaan!') {
      if (bgApplyRunning) return;
      bgApplyRunning = true;
      setBackgroundStatusBanner(statusText, { pillText: '⏳ Eva start kern op…' });
      try {
        const res = await fetch('/internal/v1/appliance/apply', { method: 'POST' });
        const result = await res.json().catch(() => null);
        if (!res.ok || result?.ok !== true) throw new Error(result?.detail || 'Eva kon niet worden ingesteld.');
        const updated = await refreshStage();
        const ready = result.restart_requested && (updated?.runtime ?? result.runtime)?.core_ready === true;
        setBackgroundStatusBanner(ready ? '✅ Eva is klaar.' : 'Instellingen opgeslagen, maar Eva is nog niet klaar.',
          { isDone: ready, pillText: ready ? '✅ Eva-kern actief' : 'Eva nog niet klaar' });
        if (ready) setTimeout(() => { if (!bgApplyRunning) setBackgroundStatusBanner(''); }, 4500);
      } catch (error) {
        setBackgroundStatusBanner(error.message || 'Eva kon niet worden ingesteld.', { pillText: 'Instellen mislukt' });
      } finally { bgApplyRunning = false; }
    }

    async function drainSpeechQueue() {
      if (speechQueueDraining) return;
      speechQueueDraining = true;
      try {
        while (speechQueue.length > 0) {
          const item = speechQueue.shift();
          if (item.gen !== speechGen) continue;
          if (speechQueue.length > 0 && !speechQueue[0].bufPromise && speechQueue[0].gen === speechGen) {
            speechQueue[0].bufPromise = fetchNeuralBuffer(speechQueue[0].text, speechQueue[0].gen);
          }
          const decoded = await (item.bufPromise || fetchNeuralBuffer(item.text, item.gen));
          if (!decoded || item.gen !== speechGen) continue;
          const ctx = ensureAudioCtx();
          if (ctx.state === 'suspended') await ctx.resume();
          await new Promise(resolve => {
            const src = ctx.createBufferSource();
            src.buffer = decoded;
            src.connect(activeAnalyser);
            src.connect(ctx.destination);
            currentSource = src;
            ttsSpeaking = true;
            userUnlockedAudio = true;
            $('first-voice-unlock').hidden = true;
            let finished = false;
            const done = () => {
              if (finished) return;
              finished = true;
              clearTimeout(safetyTimer);
              if (currentSource === src) currentSource = null;
              if (speechQueue.length === 0) ttsSpeaking = false;
              resolve();
            };
            const safetyTimer = setTimeout(done, Math.max(2500, Math.round((decoded.duration || 3) * 1000) + 1800));
            src.onended = done;
            try { src.start(0); } catch (_e) { done(); }
          });
        }
      } finally {
        speechQueueDraining = false;
        if (speechQueue.length === 0 && !liveCallSession) ttsSpeaking = false;
      }
    }

    async function speakDutch(text) {
      enqueueSpeechClause(text, { reset: true, updateSubtitle: true });
    }

    // --- 3. Fixed-Duration 16 kHz PCM Helper (for Wizard Step 3 Enroll & Live Voice Test) ---
    function floatTo16BitPcmB64(chunks, total) {
      const merged = new Int16Array(total);
      let off = 0;
      for (const c of chunks) { merged.set(c, off); off += c.length; }
      const bytes = new Uint8Array(merged.buffer);
      let bin = '';
      for (let i = 0; i < bytes.length; i += 0x8000) {
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      }
      return btoa(bin);
    }

    async function captureFixedPcm16B64(durationMs = 3400) {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const src = ctx.createMediaStreamSource(stream);
      const proc = ctx.createScriptProcessor(4096, 1, 1);
      const chunks = [];
      let total = 0;
      const inRate = ctx.sampleRate || 48000;
      proc.onaudioprocess = ev => {
        const input = ev.inputBuffer.getChannelData(0);
        const ratio = inRate / 16000;
        const outLen = Math.floor(input.length / ratio);
        const int16 = new Int16Array(outLen);
        for (let i = 0; i < outLen; i++) {
          const s = Math.max(-1, Math.min(1, input[Math.floor(i * ratio)]));
          int16[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
        }
        chunks.push(int16);
        total += outLen;
      };
      src.connect(proc);
      proc.connect(ctx.destination);
      await new Promise(r => setTimeout(r, durationMs));
      proc.disconnect();
      await ctx.close();
      stream.getTracks().forEach(t => t.stop());
      return floatTo16BitPcmB64(chunks, total);
    }

    // --- 4. Zero-Cloud Local "Hé Eva" Wake-Word Sentinel + Auto-Sleep + Realtime Live Call ---
    let liveCallSession = null;
    let livingTurnInFlight = false;
    let userIntendedLiveCall = false;
    let liveReconnectAttempts = 0;
    let liveReconnectTimer = null;
    let lastConversationActivityAt = 0;
    let idleSleepWatchdog = null;

    let wakeSentinelEnabled = false;
    let wakeSentinelActiveObj = null;
    let wakeTriggerLock = false;

    const WAKE_PHRASE_RE = /(?:^|\\b)(?:h[eé]y?|hoi|hallo|dag|lieve|luister|ok[eé])\\s+eva\\b[\\s,!.:?-]*(.*)$/i;
    const GOODBYE_PHRASE_RE = /\\b(?:doei(?:\\s+doei)?|doeg|daag|houdoe|tot\\s+(?:zo|straks|ziens|later|morgen)(?:\\s+eva)?|slaap\\s+lekker(?:\\s+eva)?|welterusten(?:\\s+eva)?|(?:we\\s+)?sluiten\\s+(?:nu\\s+)?(?:het\\s+|dit\\s+|ons\\s+|de\\s+)?(?:gesprek|sessie)(?:\\s+af)?|(?:sluit|stop|be[eë]indig|verlaat)\\s+(?:nu\\s+)?(?:het\\s+|dit\\s+|ons\\s+|de\\s+)?(?:gesprek|sessie|verbinding)|(?:gesprek|sessie)\\s+(?:af)?sluiten|hang\\s+(?:maar\\s+)?op|ophangen|dat\\s+was\\s+het(?:\\s+eva)?|klaar\\s+voor\\s+nu)\\b/i;
    const UNBACKED_PROMISE_RE = /\\b(?:ik\\s+ga\\s+(?:even\\s+|meteen\\s+|direct\\s+|nu\\s+)?(?:kijken|zoeken|uitzoeken|controleren|checken|proberen|bouwen|maken|regelen|ophalen|halen|samenvoegen)|ik\\s+duik\\s+er(?:\\s*even)?\\s+in|ik\\s+zet\\s+het\\s+(?:voor\\s+je\\s+)?in\\s+gang|ik\\s+ben\\s+ermee\\s+bezig|ik\\s+pak\\s+het\\s+(?:meteen\\s+)?op)\\b/i;
    const AUTO_SLEEP_IDLE_MS = 5000;

    function scheduleGoodbyeHangup(sess) {
      if (!sess || sess.sleepAfterReply) return;
      sess.sleepAfterReply = true;
      if (sess.hangupSafetyTimer) clearTimeout(sess.hangupSafetyTimer);
      sess.hangupSafetyTimer = setTimeout(() => {
        if (liveCallSession === sess) {
          stopRealtimeLiveCall(
            wakeSentinelEnabled
              ? '💤 Gesprek afgesloten — ik luister op de achtergrond weer lokaal naar "Hé Eva".'
              : '👋 Gesprek afgesloten. Klik op 🎙️ wanneer je weer wilt praten.'
          );
        }
      }, 4200);
    }

    function touchConversationActivity() {
      lastConversationActivityAt = Date.now();
    }

    function syncWakeSentinelUi() {
      const btn = $('btn-wake-sentinel');
      const lbl = $('wake-sentinel-label');
      if (!btn || !lbl) return;
      btn.classList.toggle('active-cyan', wakeSentinelEnabled);
      if (!wakeSentinelEnabled) {
        lbl.textContent = 'Hé Eva';
      } else if (liveCallSession) {
        lbl.textContent = 'Auto-slaap aan';
      } else {
        lbl.textContent = 'Hé Eva · Aan';
      }
      if ($('mob-btn-wake')) $('mob-btn-wake').classList.toggle('active-cyan', wakeSentinelEnabled);
      if ($('mob-wake-lbl')) $('mob-wake-lbl').textContent = wakeSentinelEnabled ? 'Hé Eva AAN' : 'Hé Eva';
      const drwBtn = $('btn-rt-toggle-wake');
      if (drwBtn) {
        drwBtn.textContent = wakeSentinelEnabled
          ? '👂 "Hé Eva" Waker staat AAN (klik om uit te zetten)'
          : '👂 Zet lokale "Hé Eva" Waker + Auto-Slaapstand AAN';
      }
    }

    function releaseStageWakeGraph(graph) {
      if (!graph) return;
      if (graph.proc?.port) graph.proc.port.onmessage = null;
      else if (graph.proc) graph.proc.onaudioprocess = null;
      for (const node of [graph.proc, graph.filter, graph.src, graph.zeroGain]) {
        try { node?.disconnect(); } catch (_e) {}
      }
    }

    async function pauseWakeSentinelCapture() {
      wakeRoomHearing = false;
      const obj = wakeSentinelActiveObj;
      wakeSentinelActiveObj = null;
      if (!obj) return;
      obj.stopped = true;
      if (obj.pendingWakeTimer) {
        clearTimeout(obj.pendingWakeTimer);
        obj.pendingWakeTimer = null;
      }
      const hadSr = !!obj.sr;
      try {
        if (obj.sr) {
          obj.sr.onend = null;
          obj.sr.onresult = null;
          obj.sr.stop?.();
          obj.sr.abort?.();
        }
      } catch (_e) {}
      releaseStageWakeGraph(obj.graph);
      const hadTracks = (obj.stream?.getTracks() || []).length > 0;
      for (const t of (obj.stream?.getTracks() || [])) {
        try { t.stop(); } catch (_e) {}
      }
      if (hadSr || hadTracks) {
        await new Promise(r => setTimeout(r, hadSr ? 180 : 80));
      }
    }

    async function armWakeSentinelCapture() {
      if (!wakeSentinelEnabled || liveCallSession || wakeSentinelActiveObj) {
        syncWakeSentinelUi();
        return;
      }
      const stateObj = { stream: null, stopped: false, webSpeechHealthy: false };
      wakeSentinelActiveObj = stateObj;
      let stream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
          video: false
        });
      } catch (_e) {
        if (wakeSentinelActiveObj !== stateObj) return;
        wakeSentinelActiveObj = null;
        wakeSentinelEnabled = false;
        try { localStorage.setItem('eva_wake_sentinel_enabled', '0'); } catch (_err) {}
        syncWakeSentinelUi();
        $('eva-subtitle').textContent = 'Geef eenmalig microfoontoestemming om de lokale "Hé Eva" waker te activeren.';
        return;
      }

      if (stateObj.stopped || wakeSentinelActiveObj !== stateObj) {
        for (const track of stream.getTracks()) track.stop();
        return;
      }
      stateObj.stream = stream;
      let ctx;
      try {
        ctx = ensureAudioCtx();
        if (ctx.state === 'suspended') ctx.resume().catch(() => {});
      } catch (_e) {
        await pauseWakeSentinelCapture();
        return;
      }
      syncWakeSentinelUi();

      const triggerWake = async (remainderText = '') => {
        if (stateObj.stopped || wakeTriggerLock || liveCallSession) return;
        wakeTriggerLock = true;
        try {
          await pauseWakeSentinelCapture();
          playWakeChime();
          waveUntil = performance.now() + 2400;
          const cleanRem = String(remainderText || '').trim();
          await toggleRealtimeLiveCall({ wokenByVoice: true, initialUserPrompt: cleanRem });
        } finally {
          setTimeout(() => { wakeTriggerLock = false; }, 1200);
        }
      };

      // Engine 1: Instant browser SpeechRecognition when available (desktop Chrome/Edge; skip GMS-free Android WebView!)
      const isAndroidWebView = /EvaUnifiDisplay|; wv\\)/i.test(navigator.userAgent || '');
      const sr = isAndroidWebView ? null : window.createEvaLocalSpeechRecognition?.();
      if (sr) {
        try {
          sr.lang = (typeof stage !== 'undefined' && stage?.household?.language) || 'nl-NL';
          sr.continuous = true;
          sr.interimResults = true;
          sr.maxAlternatives = 1;
          stateObj.sr = sr;
          // IMPORTANT: Do NOT set webSpeechHealthy=true in onstart — stub SpeechRecognition on WebView/Chromium
          // can fire onstart while never emitting results! Only mark healthy once real transcript text arrives.
          sr.onstart = () => {};
          sr.onerror = ev => {
            if (ev?.error === 'service-not-allowed' || ev?.error === 'not-allowed' || ev?.error === 'language-not-supported' || ev?.error === 'network') {
              stateObj.webSpeechHealthy = false;
            }
          };
          sr.onend = () => {
            if (!stateObj.stopped && stateObj.webSpeechHealthy && !liveCallSession && wakeSentinelEnabled) {
              setTimeout(() => {
                if (!stateObj.stopped && !liveCallSession) {
                  try { sr.start(); } catch (_e) {}
                }
              }, 280);
            }
          };
          sr.onresult = ev => {
            if (stateObj.stopped || ttsSpeaking || liveCallSession) return;
            for (let i = ev.resultIndex; i < ev.results.length; i++) {
              const transcript = String(ev.results[i][0]?.transcript || '').trim();
              if (transcript) stateObj.webSpeechHealthy = true;
              const m = transcript.match(WAKE_PHRASE_RE);
              if (m) {
                const rem = (m[1] || '').trim();
                if (ev.results[i].isFinal) {
                  if (stateObj.pendingWakeTimer) {
                    clearTimeout(stateObj.pendingWakeTimer);
                    stateObj.pendingWakeTimer = null;
                  }
                  triggerWake(rem);
                  return;
                }
                // Wait briefly on interim "Hey Eva..." so one-breath "Hey Eva, doe dit of dat" finishes first
                stateObj.pendingWakeRem = rem;
                if (stateObj.pendingWakeTimer) clearTimeout(stateObj.pendingWakeTimer);
                stateObj.pendingWakeTimer = setTimeout(() => {
                  const capturedRem = stateObj.pendingWakeRem || '';
                  stateObj.pendingWakeTimer = null;
                  stateObj.pendingWakeRem = '';
                  if (!stateObj.stopped && !liveCallSession) triggerWake(capturedRem);
                }, 700);
                return;
              }
            }
          };
          sr.start();
        } catch (_e) {
          stateObj.webSpeechHealthy = false;
        }
      }

      // Use the same PCM clock and pause cutoff as the wall display.
      let checkingServer = false;
      const isPaused = () => stateObj.stopped || !wakeSentinelEnabled || Boolean(liveCallSession)
        || ttsSpeaking || stateObj.webSpeechHealthy;
      try {
        const graph = await window.createEvaWakeSentinel({
          ctx, stream, isPaused,
          onSpeechState: kind => { wakeRoomHearing = kind === 'speech' && !isPaused(); },
          onUtterance: async (b64, sampleRate) => {
            if (isPaused() || checkingServer) return;
            checkingServer = true;
            try {
              const res = await fetch('/internal/v1/appliance/living/wake-check', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ audio_pcm_b64: b64, client_id: evaClientId, src_sample_rate: sampleRate })
              });
              const outcome = await res.json();
              if (res.ok && outcome?.detected && !isPaused()) await triggerWake(outcome.remainder_nl || '');
            } catch (_err) {
              // No wake action on a rejected or unreachable verifier.
            } finally { checkingServer = false; }
          }
        });
        if (stateObj.stopped || wakeSentinelActiveObj !== stateObj) releaseStageWakeGraph(graph);
        else stateObj.graph = graph;
      } catch (_e) {
        if (wakeSentinelActiveObj === stateObj && !stateObj.sr) await pauseWakeSentinelCapture();
      }
    }

    async function toggleWakeSentinel(forceState = null) {
      userUnlockedAudio = true;
      wakeSentinelEnabled = typeof forceState === 'boolean' ? forceState : !wakeSentinelEnabled;
      touchConversationActivity();
      try { localStorage.setItem('eva_wake_sentinel_enabled', wakeSentinelEnabled ? '1' : '0'); } catch (_e) {}
      if (wakeSentinelEnabled) {
        if (liveCallSession) {
          // Never disconnect an active live conversation when toggling "Hé Eva" ON!
          $('eva-subtitle').textContent = '🟢 Live gesprek blijft actief — na afloop luister ik automatisch lokaal naar "Hé Eva".';
        } else {
          await armWakeSentinelCapture();
          $('eva-subtitle').textContent = '👂 Lokale waker actief — zeg gewoon "Hé Eva" (0 cloudverbruik in rust, automatische slaapstand na gesprek).';
        }
      } else {
        await pauseWakeSentinelCapture();
        if (!liveCallSession) {
          $('eva-subtitle').textContent = 'Lokale "Hé Eva" waker staat uit. Klik op 👂 of 🎙️ wanneer je wilt praten.';
        }
      }
      syncWakeSentinelUi();
    }

    function startIdleSleepWatchdog() {
      if (idleSleepWatchdog) clearInterval(idleSleepWatchdog);
      touchConversationActivity();
      idleSleepWatchdog = setInterval(() => {
        if (!liveCallSession) return;
        const wire = liveCallSession.wire;
        if (
          !liveCallSession.connected ||
          ttsSpeaking ||
          evaThinkingNow ||
          livingTurnInFlight ||
          liveCallSession.sttBusy ||
          wire?.inFlightAssistantTurn ||
          wire?.awaitingNewAssistantTurn ||
          wire?.hadDelegation
        ) {
          touchConversationActivity();
          return;
        }
        // Stop listening cleanly after 5 seconds of silence (re-arms local "Hé Eva" sentinel if enabled)
        if (Date.now() - lastConversationActivityAt >= AUTO_SLEEP_IDLE_MS) {
          stopRealtimeLiveCall(
            wakeSentinelEnabled
              ? '💤 Na 5s stilte gestopt — zeg "Hé Eva" voor een volgende opdracht.'
              : '💤 Na 5s stilte gestopt.'
          );
        }
      }, 500);
    }

    function syncLiveCallUi(stateText = null) {
      const active = !!liveCallSession;
      const isMob = window.innerWidth <= 760;
      $('btn-mic').classList.toggle('recording', active);
      $('btn-live-call').classList.toggle('active-guest', active);
      $('btn-live-call').classList.toggle('active-emerald', !active);
      $('live-call-label').textContent = isMob ? (active ? 'Stop' : 'Live') : (active ? 'Stop Gesprek' : 'Live Gesprek');
      if ($('btn-rt-test-call')) {
        $('btn-rt-test-call').textContent = active ? '🎙️ Beëindig Live Gesprek' : '🎙️ Start nu Live Gesprek';
      }
      $('talk-input').placeholder = isMob
        ? (active ? '🟢 Live — praat of typ…' : 'Praat of typ tegen Eva…')
        : (active
            ? '🟢 Doorlopend gesprek actief — praat gewoon door of onderbreek Eva met je stem…'
            : (wakeSentinelEnabled
                ? '👂 Zeg gewoon "Hé Eva" om handsfree te praten, of typ hier je vraag…'
                : 'Klik op 🎙️ voor doorlopend live gesprek, of typ Nederlands tegen Eva…'));
      syncWakeSentinelUi();
      if (stateText) $('eva-subtitle').textContent = stateText;
    }

    async function stopRealtimeLiveCall(reasonMsg = null, { keepIntent = false, resumeWake = true } = {}) {
      if (!keepIntent) {
        userIntendedLiveCall = false;
        liveReconnectAttempts = 0;
        if (liveReconnectTimer) { clearTimeout(liveReconnectTimer); liveReconnectTimer = null; }
        if (idleSleepWatchdog) { clearInterval(idleSleepWatchdog); idleSleepWatchdog = null; }
      }
      const sess = liveCallSession;
      liveCallSession = null;
      ttsSpeaking = false;
      if ($('btn-mic')) $('btn-mic').style.boxShadow = '';
      syncLiveCallUi(reasonMsg);
      const audioEl = $('rt-remote-audio');
      if (audioEl) {
        try { audioEl.pause(); audioEl.srcObject = null; } catch (_e) {}
      }
      if (sess) {
        sess.onPcm16Chunk = null;
        if (sess.hangupSafetyTimer) { clearTimeout(sess.hangupSafetyTimer); sess.hangupSafetyTimer = null; }
        if (sess.connectTimer) clearTimeout(sess.connectTimer);
        if (sess.bioTimer) clearInterval(sess.bioTimer);
        if (sess.bioDiagnosticTimer) clearTimeout(sess.bioDiagnosticTimer);
        if (isPocketMode && $('hud-speaker-pill')) $('hud-speaker-pill').hidden = true;
        if (sess.hybridSr) {
          try {
            sess.hybridSr.onend = null;
            sess.hybridSr.onresult = null;
            sess.hybridSr.stop?.();
            sess.hybridSr.abort?.();
          } catch (_e) {}
        }
        if (sess.wire && sess.wire === sharedVoiceWire) {
          closeUnifiedVoiceWire();
        } else {
          try { sess.dc?.close(); } catch (_e) {}
          try { sess.pc?.close(); } catch (_e) {}
          try { sess.remoteSrc?.disconnect(); } catch (_e) {}
          if (sess.sessionId) {
            fetch('/internal/v1/appliance/living/realtime/stop', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ session_id: sess.sessionId }),
              keepalive: true
            }).catch(() => {});
          }
        }
        try {
          if (sess.ws && sess.ws.readyState === WebSocket.OPEN) {
            sess.ws.send(JSON.stringify({ type: 'stop' }));
          }
          sess.ws?.close();
        } catch (_e) {}
        try { sess.proc?.disconnect(); } catch (_e) {}
        try { sess.micSrc?.disconnect(); } catch (_e) {}
        for (const t of (sess.bioStream?.getTracks() || [])) {
          try { t.stop(); } catch (_e) {}
        }
        for (const t of (sess.stream?.getTracks() || [])) {
          try { t.stop(); } catch (_e) {}
        }
      }
      if (!keepIntent && resumeWake && wakeSentinelEnabled) {
        setTimeout(() => {
          if (!liveCallSession && wakeSentinelEnabled) armWakeSentinelCapture();
        }, 350);
      }
    }

    function stopLostPrivatePocket(sess) {
      if (liveCallSession !== sess || sess?.privatePocket !== true) return false;
      stopRealtimeLiveCall('Privéverbinding weggevallen. Tik op de microfoon om opnieuw privé te verbinden.', { resumeWake: false });
      return true;
    }

    function scheduleLiveCallReconnect() {
      if (!userIntendedLiveCall || stopLostPrivatePocket(liveCallSession)) return;
      if (liveReconnectAttempts >= 1 && liveCallSession) {
        startHybridContinuousVoiceSession(liveCallSession);
        return;
      }
      if (liveReconnectAttempts >= 2) {
        stopRealtimeLiveCall('De live spraakverbinding is gesloten. Klik op 🎙️ om te hervatten.');
        return;
      }
      liveReconnectAttempts += 1;
      const delayMs = 1500;
      stopRealtimeLiveCall(`🔄 WebRTC-verbinding opnieuw opbouwen (poging ${liveReconnectAttempts})…`, { keepIntent: true });
      if (liveReconnectTimer) clearTimeout(liveReconnectTimer);
      liveReconnectTimer = setTimeout(() => {
        if (userIntendedLiveCall && !liveCallSession) {
          toggleRealtimeLiveCall({ isAutoReconnect: true, preferHybridFallback: liveReconnectAttempts >= 1 }).catch(() => {});
        }
      }, delayMs);
    }

    window.addEventListener('online', () => {
      if (userIntendedLiveCall && !liveCallSession) {
        if (liveReconnectTimer) clearTimeout(liveReconnectTimer);
        liveReconnectAttempts = 0;
        toggleRealtimeLiveCall({ isAutoReconnect: true }).catch(() => {});
      }
    });

    function evaSecureVoiceUrl(httpsPort, href = window.location.href) {
      const url = new URL(href);
      url.protocol = 'https:';
      url.port = String(httpsPort);
      url.hash = '';
      return url.href;
    }

    function admitPocketVoiceUi(sess, wire) {
      if (!isPocketMode || liveCallSession !== sess || wire.data?.private_pocket !== true) return false;
      sess.privatePocket = true;
      if (sess.bioDiagnosticTimer) {
        clearTimeout(sess.bioDiagnosticTimer);
        sess.bioDiagnosticTimer = null;
      }
      const pill = $('hud-speaker-pill');
      if (pill) {
        pill.hidden = false;
        pill.textContent = 'Privé via dit toestel';
        pill.title = 'Deze Pocket is vooraf bevestigd. Eva controleert de toestemming opnieuw bij iedere actie.';
      }
      return true;
    }

    function showPocketSpeakerDiagnostic(sess, reason, status = 0) {
      if (!isPocketMode || liveCallSession !== sess || sess.privatePocket) return;
      const pill = $('hud-speaker-pill');
      if (!pill) return;
      let text, detail;
      if (reason === 'no_sample') {
        text = '🎙️ Geen bruikbaar stemfragment';
        detail = 'Zeg een volledige zin dicht bij de microfoon terwijl Eva stil is.';
      } else if (reason === 'capture_unavailable') {
        text = '🎙️ Geen invoer voor stemherkenning';
        detail = 'De browser geeft geen microfoongegevens door aan de stemherkenning. Open Pocket rechtstreeks in je browser.';
      } else if (reason === 'unconfigured') {
        text = '🎙️ Geen stemprofiel beschikbaar';
        detail = 'Er is geen geschikt stemprofiel beschikbaar. Controleer je gezinsinstellingen.';
      } else if (status === 401 || status === 403) {
        text = '🎙️ Stemcheck niet toegestaan';
        detail = 'Open Eva opnieuw op hetzelfde gekoppelde HTTPS-adres.';
      } else {
        text = '🎙️ Stemcheck niet gelukt';
        detail = 'De stemcontrole kon niet worden afgerond. Probeer nog één volledige zin.';
      }
      pill.hidden = false;
      pill.textContent = text;
      pill.title = detail;
    }

    async function toggleRealtimeLiveCall({ isAutoReconnect = false, wokenByVoice = false, initialUserPrompt = '', preferHybridFallback = false } = {}) {
      userUnlockedAudio = true;
      if (liveCallSession && !isAutoReconnect) {
        await stopRealtimeLiveCall(
          wakeSentinelEnabled
            ? '💤 Live gesprek gepauzeerd — ik luister weer lokaal naar "Hé Eva" (0 cloudverbruik).'
            : 'Live gesprek gepauzeerd. Klik op 🎙️ Start Live Gesprek of zet 👂 "Hé Eva" aan.'
        );
        return;
      }
      await pauseWakeSentinelCapture();
      userIntendedLiveCall = true;
      markLocalInteraction();
      stopSpeaking();
      const rtCfg = stage?.realtime_voice || {};
      const selModel = rtCfg.selected_model || 'gpt-realtime-2.1';
      const selVoice = rtCfg.selected_voice || (selModel.startsWith('gemini') ? 'Aoede' : 'juniper');

      if (selModel.startsWith('gemini') && !rtCfg.has_gemini_key) {
        openDrawer('voice_engine');
        $('eva-subtitle').textContent = 'Plak rechts eenmalig je Google Gemini API-sleutel in de Kluis om Gemini 3.8 Live te starten.';
        return;
      }

      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        if (window.isSecureContext) {
          $('eva-subtitle').textContent = '⚠️ Deze browser geeft Eva geen toegang tot de microfoon. Open Pocket rechtstreeks in je browser en controleer de microfoontoestemming.';
        } else {
          const secureUrl = evaSecureVoiceUrl(stage?.main_display?.https_port || 8766);
          $('eva-subtitle').innerHTML = `⚠️ Je browser blokkeert de microfoon op onbeveiligde HTTP. Open Eva via <a href="${escapeHtml(secureUrl)}" style="color:#38bdf8; text-decoration:underline;">${escapeHtml(secureUrl)}</a>.`;
        }
        return;
      }

      let stream;
      try {
        try {
          stream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
            video: false
          });
        } catch (constraintErr) {
          if (constraintErr?.name === 'NotAllowedError' || constraintErr?.name === 'SecurityError') throw constraintErr;
          stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
        }
      } catch (micErr) {
        $('eva-subtitle').textContent = `⚠️ Microfoon niet bereikbaar (${micErr?.name || 'geweigerd'}). Geef microfoontoestemming in je browser en probeer opnieuw.`;
        return;
      }

      const ctx = ensureAudioCtx();
      if (ctx.state === 'suspended') await ctx.resume();

      const sess = {
        model: selModel,
        voice: selVoice,
        stream,
        sessionId: null,
        connected: false,
        startedAtMs: Date.now(),
        transport: 'webrtc',
        isReconnect: !!isAutoReconnect,
        wokenByVoice: !!wokenByVoice,
        preferHybridFallback: !!preferHybridFallback,
        initialUserPrompt: String(initialUserPrompt || '').trim()
      };
      liveCallSession = sess;
      startIdleSleepWatchdog();
      syncLiveCallUi(`🎙️ Microfoon actief — live verbinding openen met ${selModel}…`);

      // Background local 64-D speaker verification + mic level glow on a CLONED track
      // so the primary hardware `stream` handed to WebRTC `pc.addTrack()` stays 100% untouched!
      try {
        const rawMicTrack = stream.getAudioTracks()[0];
        const bioStream = rawMicTrack && typeof rawMicTrack.clone === 'function'
          ? new MediaStream([rawMicTrack.clone()])
          : stream;
        sess.bioStream = bioStream !== stream ? bioStream : null;
        const micSrc = ctx.createMediaStreamSource(bioStream);
        const bioProc = ctx.createScriptProcessor(4096, 1, 1);
        sess.micSrc = micSrc;
        sess.proc = bioProc;
        let bioChunks = [], bioSamples = 0, lastBioCheck = 0, bioSilenceFrames = 0, bioInFlight = false;
        const inRate = ctx.sampleRate || 48000;
        const pushSpeakerContextToLiveSession = (noteText) => {
          if (!noteText || liveCallSession !== sess) return;
          const dc = sess.dc || sess.wire?.dc;
          const proto = sess.protocol || sess.wire?.protocol || '';
          if (dc?.readyState === 'open') {
            if (proto === 'codex_v3') {
              dc.send(JSON.stringify({
                type: 'session.context.append',
                channel: 'commentary',
                content: [{ type: 'input_text', text: noteText }]
              }));
            } else {
              dc.send(JSON.stringify({
                type: 'conversation.item.create',
                item: { type: 'message', role: 'user', content: [{ type: 'input_text', text: noteText }] }
              }));
            }
          } else if (sess.ws && sess.ws.readyState === WebSocket.OPEN) {
            sess.ws.send(JSON.stringify({ type: 'text', text: noteText }));
          }
        };
        const hasEnrolledSpeaker = () => (stage?.household?.members || []).some(m => m.voice_enrolled);
        const flushBioVoiceCheck = (forceUtteranceEnd = false) => {
          const minSamples = forceUtteranceEnd ? 6800 : 10400;
          if (bioInFlight || bioSamples < minSamples) {
            if (forceUtteranceEnd && !bioInFlight && hasEnrolledSpeaker()
                && Date.now() - lastBioCheck > 2200 && !ttsSpeaking) {
              showPocketSpeakerDiagnostic(sess, 'no_sample');
            }
            if (!forceUtteranceEnd && bioSamples < minSamples && bioSilenceFrames >= 14) {
              bioChunks = [];
              bioSamples = 0;
            }
            return sess.pendingBioCheckPromise || null;
          }
          bioInFlight = true;
          lastBioCheck = Date.now();
          const b64 = floatTo16BitPcmB64(bioChunks, bioSamples);
          bioChunks = [];
          bioSamples = 0;
          const p = fetch('/internal/v1/appliance/living/voice-check', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ audio_pcm_b64: b64, client_id: evaClientId })
          }).then(async r => {
            if (liveCallSession !== sess || sess.privatePocket) return;
            if (!r.ok) {
              showPocketSpeakerDiagnostic(sess, 'check_failed', r.status);
              return;
            }
            const sp = (await r.json())?.match;
            if (liveCallSession !== sess || sess.privatePocket) return;
            if (!sp) {
              showPocketSpeakerDiagnostic(sess, 'check_failed');
              return;
            }
            if (sp.status === 'unconfigured') showPocketSpeakerDiagnostic(sess, 'unconfigured');
            sess.currentSpeakerMatch = sp;
            window._lastEvaSpeakerMatch = { at: Date.now(), match: sp };
            const spKey = `${sp.status}:${sp.member_id || sp.display_name || ''}`;
            const sinceLastPush = Date.now() - (sess.lastSpeakerPushAt || 0);
            if (sp.status === 'household_voice_candidate') {
              const pill = $('hud-speaker-pill');
              pill.hidden = false;
              pill.textContent = `🎙️ Stem herkend: ${sp.display_name} (${sp.similarity_pct}%)`;
              pill.title = '';
              if (window.innerWidth <= 760 && $('live-call-label')) {
                $('live-call-label').textContent = `Live · ${sp.display_name}`;
              }
              if (sess.lastSpeakerKey !== spKey || sinceLastPush > 45000) {
                sess.lastSpeakerKey = spKey;
                sess.lastSpeakerPushAt = Date.now();
                pushSpeakerContextToLiveSession(
                  `[Lokale stemherkenning op deze uitspraak: de huidige spreker aan de microfoon is ${sp.display_name} (${sp.similarity_pct}% match). Spreek ${sp.display_name} natuurlijk en persoonlijk aan.]`
                );
              }
            } else if (sp.status === 'unknown_voice') {
              const pill = $('hud-speaker-pill');
              pill.hidden = false;
              // The matcher counts voiced analysis frames at 16 ms hops. This
              // only gives a retry hint; unknown always remains a guest result.
              const littleVoicedAudio = isPocketMode && Number.isInteger(sp.voiced_frames)
                && sp.voiced_frames < 38;
              pill.textContent = littleVoicedAudio
                ? '🛡️ Onbekende stem · spreek iets langer'
                : '🛡️ Onbekende stem · Privéschild actief';
              pill.title = littleVoicedAudio
                ? 'Er was weinig bruikbaar stemgeluid. Zeg rustig een volledige zin dicht bij de microfoon; Eva houdt privézaken afgeschermd.'
                : '';
              if (window.innerWidth <= 760 && $('live-call-label')) {
                $('live-call-label').textContent = littleVoicedAudio ? 'Live · 🛡️ Gast (spreek langer)' : 'Live · 🛡️ Gast';
              }
              if (sess.lastSpeakerKey !== spKey || sinceLastPush > 45000) {
                sess.lastSpeakerKey = spKey;
                sess.lastSpeakerPushAt = Date.now();
                pushSpeakerContextToLiveSession(
                  '[Lokale stemherkenning op deze uitspraak: onbekende stem gedetecteerd — scherm privézaken van het gezin af.]'
                );
              }
            }
          }).catch(() => showPocketSpeakerDiagnostic(sess, 'check_failed')).finally(() => {
            bioInFlight = false;
            if (sess.pendingBioCheckPromise === p) sess.pendingBioCheckPromise = null;
          });
          sess.pendingBioCheckPromise = p;
          return p;
        };
        sess.flushBioVoiceCheck = flushBioVoiceCheck;
        if (isPocketMode && hasEnrolledSpeaker()) {
          sess.bioDiagnosticTimer = setTimeout(() => {
            sess.bioDiagnosticTimer = null;
            showPocketSpeakerDiagnostic(sess, 'capture_unavailable');
          }, 6000);
        }
        bioProc.onaudioprocess = ev => {
          if (liveCallSession !== sess) return;
          if (sess.bioDiagnosticTimer) {
            clearTimeout(sess.bioDiagnosticTimer);
            sess.bioDiagnosticTimer = null;
          }
          const inp = ev.inputBuffer.getChannelData(0);
          let sumSq = 0;
          for (let i = 0; i < inp.length; i += 4) sumSq += inp[i] * inp[i];
          const rms = Math.sqrt(sumSq / (inp.length / 4));
          const micEl = $('btn-mic');
          if (micEl) {
            if (!ttsSpeaking && rms > 0.008) {
              touchConversationActivity();
              const glow = Math.min(28, Math.round(rms * 240));
              micEl.style.boxShadow = `0 0 ${glow}px rgba(16, 185, 129, 0.9)`;
            } else {
              micEl.style.boxShadow = '';
            }
          }
          const ratio = inRate / 16000;
          const outLen = Math.floor(inp.length / ratio);
          const int16 = new Int16Array(outLen);
          for (let i = 0; i < outLen; i++) {
            const s = Math.max(-1, Math.min(1, inp[Math.floor(i * ratio)]));
            int16[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
          }
          if (sess.onPcm16Chunk) sess.onPcm16Chunk(int16, rms);
          if (sess.privatePocket || !hasEnrolledSpeaker() || ttsSpeaking) {
            bioSilenceFrames = 0;
            return;
          }
          if (rms > 0.015) {
            bioSilenceFrames = 0;
            bioChunks.push(int16);
            bioSamples += outLen;
            if (bioSamples >= 16000 && (Date.now() - lastBioCheck) > 2200) {
              flushBioVoiceCheck();
            }
          } else if (bioSamples > 0) {
            bioSilenceFrames += 1;
            if (bioSilenceFrames >= 7) {
              flushBioVoiceCheck();
            }
          }
        };
        const silentGain = ctx.createGain();
        silentGain.gain.value = 0;
        micSrc.connect(bioProc);
        bioProc.connect(silentGain);
        silentGain.connect(ctx.destination);
      } catch (_e) {
        if (sess.bioDiagnosticTimer) clearTimeout(sess.bioDiagnosticTimer);
        sess.bioDiagnosticTimer = null;
        showPocketSpeakerDiagnostic(sess, 'capture_unavailable');
      }

      if (selModel.startsWith('gemini')) {
        await startGeminiLiveWsSession(sess, ctx);
      } else {
        await startOpenAiOrCodexWebrtcSession(sess, ctx);
      }
    }

    function startHybridContinuousVoiceSession(sess, reason = '') {
      if (!sess || liveCallSession !== sess || stopLostPrivatePocket(sess)) return;
      if (sess.connectTimer) { clearTimeout(sess.connectTimer); sess.connectTimer = null; }
      sharedVoiceWireFailed = true;
      sharedVoiceWireRetryAfter = Date.now() + 20000;
      sess.fallbackReason = String(reason || '').trim();
      if (sess.wire && sess.wire === sharedVoiceWire) {
        closeUnifiedVoiceWire();
      } else {
        try { sess.dc?.close(); } catch (_e) {}
        try { sess.pc?.close(); } catch (_e) {}
      }
      sess.wire = null;
      sess.dc = null;
      sess.pc = null;
      sess.transport = 'hybrid_https';
      sess.connected = true;
      liveReconnectAttempts = 0;
      touchConversationActivity();

      let turnBusy = false;
      const dispatchUtterance = async rawUtterance => {
        const text = String(rawUtterance || '').trim();
        if (!text || turnBusy || liveCallSession !== sess) return;
        turnBusy = true;
        stopSpeaking();
        $('eva-subtitle').textContent = `🎙️ Jij: "${text}"`;
        if (GOODBYE_PHRASE_RE.test(text)) {
          await speakDutch('Doei, tot straks!');
          setTimeout(() => {
            if (liveCallSession === sess) {
              stopRealtimeLiveCall(
                wakeSentinelEnabled
                  ? '💤 Ik luister weer lokaal naar "Hé Eva".'
                  : '👋 Gesprek afgesloten. Klik op 🎙️ wanneer je weer wilt praten.'
              );
            }
          }, 1900);
          turnBusy = false;
          return;
        }
        try {
          await sendLivingTurn({ text });
        } finally {
          turnBusy = false;
          touchConversationActivity();
        }
      };

      const startLocalVoskVoiceLoop = () => {
        if (liveCallSession !== sess || sess.voskFallbackActive) return;
        sess.voskFallbackActive = true;
        if (sess.hybridSr) {
          try {
            sess.hybridSr.onend = null;
            sess.hybridSr.onresult = null;
            sess.hybridSr.onerror = null;
            sess.hybridSr.stop?.();
            sess.hybridSr.abort?.();
          } catch (_e) {}
          sess.hybridSr = null;
        }
        const why = sess.fallbackReason ? ` · ${sess.fallbackReason}` : '';
        syncLiveCallUi(`🟢 Doorlopend gesprek actief (Lokale Spraak · Vosk${why}) — praat gewoon tegen Eva!`);
        waveUntil = performance.now() + 2000;

        let preRoll = [];
        let speechChunks = [];
        let speechSamples = 0;
        let inSpeech = false;
        let silenceFrames = 0;
        let noiseFloor = 0.008;
        let sttBusy = false;

        sess.onPcm16Chunk = (int16, rms) => {
          if (liveCallSession !== sess || !sess.voskFallbackActive) return;
          if (ttsSpeaking || turnBusy) {
            inSpeech = false;
            speechChunks = [];
            speechSamples = 0;
            silenceFrames = 0;
            return;
          }
          if (!inSpeech) {
            noiseFloor = noiseFloor * 0.96 + Math.min(rms, 0.045) * 0.04;
          }
          const threshold = Math.max(0.014, noiseFloor * 2.5);
          if (rms > threshold) {
            touchConversationActivity();
            if (!inSpeech) {
              inSpeech = true;
              speechChunks = [...preRoll];
              speechSamples = speechChunks.reduce((acc, c) => acc + c.length, 0);
              $('eva-subtitle').textContent = '🟢 Eva luistert…';
            }
            silenceFrames = 0;
            speechChunks.push(int16);
            speechSamples += int16.length;
          } else if (inSpeech) {
            touchConversationActivity();
            speechChunks.push(int16);
            speechSamples += int16.length;
            silenceFrames += 1;
          } else {
            preRoll.push(int16);
            if (preRoll.length > 4) preRoll.shift();
          }

          // Commit spoken Dutch phrase after ~0.55s silence (5 frames @ 4096/48kHz) or max 8s
          if (inSpeech && (silenceFrames >= 5 || speechSamples >= 128000)) {
            const captured = speechChunks;
            const totalSmp = speechSamples;
            inSpeech = false;
            speechChunks = [];
            speechSamples = 0;
            silenceFrames = 0;
            if (!sttBusy && totalSmp >= 5600) {
              sttBusy = true;
              sess.sttBusy = true;
              touchConversationActivity();
              $('eva-subtitle').textContent = '🧠 Even verstaan…';
              const b64 = floatTo16BitPcmB64(captured, totalSmp);
              fetch('/internal/v1/appliance/living/stt', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ audio_pcm_b64: b64 })
              }).then(r => r.json()).then(async d => {
                const tr = String(d?.transcript || d?.text || '').trim();
                if (tr) {
                  touchConversationActivity();
                  await dispatchUtterance(tr);
                } else if (liveCallSession === sess) {
                  $('eva-subtitle').textContent = '🟢 Eva luistert (Lokale Spraak) — zeg gerust iets!';
                }
              }).catch(() => {
                if (liveCallSession === sess) {
                  $('eva-subtitle').textContent = '🟢 Eva luistert (Lokale Spraak) — probeer nog een keer.';
                }
              }).finally(() => {
                sttBusy = false;
                sess.sttBusy = false;
                touchConversationActivity();
              });
            }
          }
        };
      };

      const isAndroidWebView = /EvaUnifiDisplay|; wv\\)/i.test(navigator.userAgent || '');
      const sr = isAndroidWebView ? null : window.createEvaLocalSpeechRecognition?.();
      if (!sr) {
        startLocalVoskVoiceLoop();
      } else {
        const whyH = sess.fallbackReason ? ` · ${sess.fallbackReason}` : '';
        syncLiveCallUi(`🟢 Doorlopend gesprek actief (Hybride Spraak${whyH}) — praat gewoon tegen Eva!`);
        waveUntil = performance.now() + 2200;

        sr.lang = stage?.household?.language || 'nl-NL';
        sr.continuous = true;
        sr.interimResults = true;
        sr.maxAlternatives = 1;
        sess.hybridSr = sr;
        let interimDebounce = null;
        let latestInterim = '';
        let srHealthy = false;
        let srErrorCount = 0;

        sr.onstart = () => { srHealthy = true; srErrorCount = 0; };
        sr.onresult = async ev => {
          if (liveCallSession !== sess || sess.voskFallbackActive) return;
          touchConversationActivity();
          srHealthy = true;
          for (let i = ev.resultIndex; i < ev.results.length; i++) {
            const text = String(ev.results[i][0]?.transcript || '').trim();
            if (!text) continue;
            if (!ev.results[i].isFinal) {
              if (ttsSpeaking && text.split(/\\s+/).length >= 3) stopSpeaking();
              if (!ttsSpeaking && !turnBusy) {
                latestInterim = text;
                $('eva-subtitle').textContent = `🎙️ Jij: "${text}…"`;
                if (interimDebounce) clearTimeout(interimDebounce);
                interimDebounce = setTimeout(() => {
                  if (latestInterim && !turnBusy && !ttsSpeaking && !sess.voskFallbackActive) {
                    const commitTxt = latestInterim;
                    latestInterim = '';
                    dispatchUtterance(commitTxt);
                  }
                }, 950);
              }
            } else if (!turnBusy && !ttsSpeaking) {
              if (interimDebounce) { clearTimeout(interimDebounce); interimDebounce = null; }
              latestInterim = '';
              await dispatchUtterance(text);
            }
          }
        };

        sr.onerror = ev => {
          if (liveCallSession !== sess || sess.voskFallbackActive) return;
          const code = String(ev?.error || '');
          if (code === 'no-speech' || code === 'aborted') return;
          srErrorCount += 1;
          if (['network', 'service-not-allowed', 'language-not-supported', 'audio-capture'].includes(code) || srErrorCount >= 2) {
            startLocalVoskVoiceLoop();
          }
        };
        sr.onend = () => {
          if (liveCallSession === sess && sess.transport === 'hybrid_https' && !sess.voskFallbackActive) {
            if (!srHealthy && srErrorCount > 0) {
              startLocalVoskVoiceLoop();
              return;
            }
            setTimeout(() => {
              if (liveCallSession === sess && !sess.voskFallbackActive) {
                try { sr.start(); } catch (_e) { startLocalVoskVoiceLoop(); }
              }
            }, 140);
          }
        };

        try {
          sr.start();
        } catch (_e) {
          startLocalVoskVoiceLoop();
        }
      }

      if (sess.initialUserPrompt) {
        const initP = sess.initialUserPrompt;
        sess.initialUserPrompt = '';
        sendLivingTurn({ text: initP }).catch(() => {});
      } else if (!sess.isReconnect) {
        // Silent ready state — no unsolicited greeting so the user can immediately state their request
        $('eva-subtitle').textContent = '🟢 Ik luister — zeg je opdracht…';
      }
    }

    async function startOpenAiOrCodexWebrtcSession(sess, _ctx) {
      try {
        // Open Live Gesprek with the real hardware microphone track NATIVELY attached via pc.addTrack()
        // before createOffer() (no replaceTrack WebAudio->hardware-mic swap!), using the exact same
        // Codex v3 / OpenAI Realtime voice (`juniper`) as typed replies & greetings!
        sharedVoiceWireFailed = false;
        sharedVoiceWireRetryAfter = 0;
        const micTrack = sess.stream?.getAudioTracks?.()[0];
        if (!micTrack) {
          startHybridContinuousVoiceSession(sess);
          return;
        }
        micTrack.enabled = true;

        const wire = await ensureUnifiedVoiceWire({
          model: sess.model,
          voice: sess.voice,
          micStream: sess.stream,
          liveSess: sess,
          forceReopen: true
        });
        if (liveCallSession !== sess) {
          closeUnifiedVoiceWire();
          return;
        }

        clearSharedWireIdleTimer(wire);
        wire.micActive = true;
        wire.liveSess = sess;
        wire.mutedByStop = false;
        wire.awaitingNewAssistantTurn = false;

        sess.wire = wire;
        sess.pc = wire.pc;
        sess.dc = wire.dc;
        sess.sessionId = wire.sessionId;
        sess.protocol = wire.protocol;
        sess.connected = true;
        if (admitPocketVoiceUi(sess, wire) && wire.dc.readyState === 'open' && wire.protocol === 'codex_v3') {
          try {
            wire.dc.send(JSON.stringify({
              type: 'session.context.append',
              channel: 'commentary',
              content: [{type: 'input_text', text:
                'Deze verbinding komt van een expliciet bevestigd privétoestel. Gebruik de normale Eva-delegatie voor opdrachten en actuele bronnen. De server controleert rechten en aflevering; meld geen onbevestigde uitvoering.'}]
            }));
          } catch (_closed) {}
        }
        liveReconnectAttempts = 0;

        const audioEl = $('rt-remote-audio');
        if (audioEl) {
          audioEl.muted = !audioEnabled;
          audioEl.play().catch(() => {});
        }

        const isCodexV3 = wire.protocol === 'codex_v3';
        const triggerInitialTurnOnce = () => {
          if (sess.initialTurnSent || sess.isReconnect || wire.dc.readyState !== 'open') return;
          sess.initialTurnSent = true;
          if (!sess.initialUserPrompt) {
            // Silent ready state — no unsolicited greeting; wait for user's command directly
            $('eva-subtitle').textContent = '🟢 Ik luister — zeg je opdracht…';
            return;
          }
          if (isCodexV3) {
            wire.inFlightAssistantTurn = true;
            wire.awaitingNewAssistantTurn = true;
            touchConversationActivity();
            wire.dc.send(JSON.stringify({
              type: 'session.context.append',
              channel: 'commentary',
              content: [{ type: 'input_text', text: `De spreker zei net direct na het wakeword: "${sess.initialUserPrompt}". Reageer hier NU direct hardop op in het Nederlands.` }]
            }));
            wire.dc.send(JSON.stringify({
              type: 'session.context.append',
              channel: 'speakable',
              content: [{ type: 'input_text', text: sess.initialUserPrompt }]
            }));
            return;
          }
          wire.inFlightAssistantTurn = true;
          wire.awaitingNewAssistantTurn = true;
          touchConversationActivity();
          wire.dc.send(JSON.stringify({
            type: 'conversation.item.create',
            item: { type: 'message', role: 'user', content: [{ type: 'input_text', text: sess.initialUserPrompt }] }
          }));
          wire.dc.send(JSON.stringify({ type: 'response.create' }));
        };
        sess.triggerInitialTurnOnce = triggerInitialTurnOnce;

        touchConversationActivity();
        syncLiveCallUi(`🟢 Doorlopend gesprek actief (${wire.model}) — praat maar!`);
        waveUntil = performance.now() + 2000;
        if (!isCodexV3 || wire.v3Started) {
          triggerInitialTurnOnce();
        }
      } catch (err) {
        if (liveCallSession === sess) {
          startHybridContinuousVoiceSession(sess, err?.message || 'webrtc_fout');
        }
      }
    }

    async function startGeminiLiveWsSession(sess, ctx) {
      const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const url = `${wsProto}//${location.host}/internal/v1/appliance/living/realtime/gemini-ws?model=${encodeURIComponent(sess.model)}&voice=${encodeURIComponent(sess.voice)}`;
      const ws = new WebSocket(url);
      sess.ws = ws;
      let nextPlayTime = 0;
      const activeGeminiSources = [];

      const flushGeminiAudio = () => {
        ttsSpeaking = false;
        nextPlayTime = ctx.currentTime;
        while (activeGeminiSources.length) {
          const s = activeGeminiSources.pop();
          try { s.stop(); } catch (_e) {}
        }
      };

      sess.onPcm16Chunk = (int16) => {
        if (ws.readyState !== WebSocket.OPEN) return;
        const bytes = new Uint8Array(int16.buffer);
        let bin = '';
        for (let i = 0; i < bytes.length; i += 0x8000) {
          bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
        }
        ws.send(JSON.stringify({ type: 'audio', pcm16_b64: btoa(bin) }));
      };

      ws.onmessage = ev => {
        if (liveCallSession !== sess) return;
        let msg;
        try { msg = JSON.parse(ev.data); } catch (_e) { return; }
        if (msg.type === 'ready') {
          syncLiveCallUi(`🟢 Doorlopend gesprek actief (${msg.model}) — praat gewoon tegen Eva!`);
          if (sess.initialUserPrompt) {
            const initP = sess.initialUserPrompt;
            sess.initialUserPrompt = '';
            ws.send(JSON.stringify({ type: 'text', text: initP }));
          } else {
            $('eva-subtitle').textContent = '🟢 Ik luister — zeg je opdracht…';
          }
        } else if (msg.type === 'interrupted') {
          flushGeminiAudio();
          $('eva-subtitle').textContent = '🟢 Eva luistert…';
        } else if (msg.type === 'audio' && msg.pcm24_b64 && audioEnabled) {
          const bin = atob(msg.pcm24_b64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          const int16 = new Int16Array(bytes.buffer);
          const float32 = new Float32Array(int16.length);
          for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 32768.0;
          const audioBuf = ctx.createBuffer(1, float32.length, 24000);
          audioBuf.getChannelData(0).set(float32);
          const src = ctx.createBufferSource();
          src.buffer = audioBuf;
          src.connect(activeAnalyser);
          activeAnalyser.connect(ctx.destination);
          const startAt = Math.max(ctx.currentTime + 0.02, nextPlayTime);
          nextPlayTime = startAt + audioBuf.duration;
          ttsSpeaking = true;
          activeGeminiSources.push(src);
          src.onended = () => {
            const idx = activeGeminiSources.indexOf(src);
            if (idx >= 0) activeGeminiSources.splice(idx, 1);
            if (activeGeminiSources.length === 0) ttsSpeaking = false;
          };
          src.start(startAt);
        } else if (msg.type === 'transcript' && msg.text) {
          $('eva-subtitle').textContent = msg.text;
        } else if (msg.type === 'conjure_panel' && msg.panel) {
          openDrawer(msg.panel);
        } else if (msg.type === 'stage_update') {
          if (msg.stage) applyStageState(msg.stage, { preserveDrawerInputs: !!activeDrawer });
          if (Array.isArray(msg.applied_changes)) msg.applied_changes.forEach(pushHeardCard);
          if (msg.conjure_preset) selectedIntegrationPreset = msg.conjure_preset;
          if (msg.conjure_panel) openDrawer(msg.conjure_panel, null, msg.conjure_preset || null);
        } else if (msg.type === 'error') {
          if (msg.need_key) openDrawer('voice_engine');
          stopRealtimeLiveCall(`⚠️ ${msg.detail || 'Gemini Live verbinding gestopt.'}`);
        }
      };

      ws.onerror = () => {
        if (liveCallSession === sess) scheduleLiveCallReconnect();
      };
      ws.onclose = () => {
        if (liveCallSession === sess) scheduleLiveCallReconnect();
      };
    }

    // --- 5. Helpers & Reversible Cards ---
    function escapeHtml(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[c]));
    }

    function renderSafeInlineLinks(raw) {
      const escaped = escapeHtml(raw);
      return escaped
        .replace(/\\[([^\\]]+)\\]\\(((?:\\/creaties\\/[a-z0-9-]+|https?:\\/\\/[^\\s)"'<>]+))\\)/g, (_m, lbl, href) => {
          return `<a href="${href}" target="_blank" rel="noopener" style="color:#7dd3fc;text-decoration:underline;font-weight:600;">${lbl}</a>`;
        })
        .replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>');
    }

    function pushHeardCard(change) {
      const stack = $('heard-stack');
      const el = document.createElement('div');
      el.className = 'heard-card';
      el.innerHTML = `
        <div class="heard-head" style="display:flex;justify-content:space-between;align-items:center;gap:6px;"><span>✨ ${escapeHtml(change.title || 'Ik heb je gehoord')}</span><button type="button" data-close-heard="1" style="background:none;border:none;color:#a7f3d0;font-size:0.78rem;cursor:pointer;padding:0 2px;">✕</button></div>
        <div class="heard-body">${escapeHtml(change.summary || '')}</div>
        ${change.undoable && change.change_id ? `<button type="button" class="undo-btn" data-undo="${escapeHtml(change.change_id)}">↩ Ongedaan maken</button>` : ''}
      `;
      const cb = el.querySelector('[data-close-heard]');
      if (cb) cb.onclick = () => el.remove();
      const ub = el.querySelector('[data-undo]');
      if (ub) {
        ub.onclick = async () => {
          ub.disabled = true;
          const r = await fetch(`/internal/v1/appliance/living/undo/${encodeURIComponent(change.change_id)}`, { method: 'POST' });
          const d = await r.json();
          if (r.ok && d.stage) {
            applyStageState(d.stage);
            el.innerHTML = `<div class="heard-head">↩ Teruggedraaid</div><div class="heard-body">${escapeHtml(d.label || '')}</div>`;
            setTimeout(() => el.remove(), 3000);
          }
        };
      }
      stack.prepend(el);
      setTimeout(() => { if (el.parentNode) el.remove(); }, 18000);
    }

    function appendTranscriptTurn(userText, evaText, channelTag = '') {
      const u = String(userText || '').trim();
      const e = String(evaText || '').trim();
      if (!u && !e) return;
      transcriptHistory.push({ user: u, eva: e, tag: channelTag, at: new Date().toLocaleTimeString('nl-NL', { hour: '2-digit', minute: '2-digit' }) });
      if (transcriptHistory.length > 30) transcriptHistory.shift();
      const list = $('transcript-list');
      if (!list) return;
      list.innerHTML = transcriptHistory.map(row => `
        ${row.user ? `<div class="tr-msg user"><div style="font-size:0.7rem;opacity:0.7;margin-bottom:2px;">Jij ${escapeHtml(row.tag ? '· ' + row.tag : '')} · ${escapeHtml(row.at)}</div>${escapeHtml(row.user)}</div>` : ''}
        ${row.eva ? `<div class="tr-msg eva"><div style="font-size:0.7rem;color:#6ee7b7;margin-bottom:2px;">${escapeHtml(stage?.eva?.display_name || 'Eva')} · ${escapeHtml(row.at)}</div>${escapeHtml(row.eva)}</div>` : ''}
      `).join('');
      list.scrollTop = list.scrollHeight;
    }

    function captureLiveAstraFrameB64() {
      const vid = $('astra-vision-video');
      if (!astraStream || !vid || !vid.videoWidth) return '';
      try {
        const maxW = 1120;
        const scale = Math.min(1, maxW / Math.max(1, vid.videoWidth));
        const cnv = document.createElement('canvas');
        cnv.width = Math.max(320, Math.round(vid.videoWidth * scale));
        cnv.height = Math.max(180, Math.round(vid.videoHeight * scale));
        cnv.getContext('2d').drawImage(vid, 0, 0, cnv.width, cnv.height);
        return cnv.toDataURL('image/jpeg', 0.82);
      } catch (_e) {
        return '';
      }
    }

    function renderAtelierModal() {
      const modal = $('atelier-modal');
      if (!modal || modal.hidden || !stage) return;
      const auto = stage.autonomy || {};
      const creations = (Array.isArray(auto.all_creations) && auto.all_creations.length)
        ? auto.all_creations
        : (Array.isArray(auto.creations) ? auto.creations : []);
      const browser = auto.browser || {};
      const tabsEl = $('atelier-tabs');
      const iframe = $('atelier-modal-iframe');
      const bFull = $('atelier-browser-full');
      const openExt = $('atelier-open-ext');
      const dlLink = $('atelier-download-link');

      if (!activeAtelierTab) {
        activeAtelierTab = creations.length ? creations[0].slug : (browser.active ? '__browser__' : '');
      }
      if (activeAtelierTab !== '__browser__' && creations.length && !creations.some(c => c.slug === activeAtelierTab)) {
        activeAtelierTab = creations[0].slug;
      }

      const tabButtons = creations.map(c => `
        <button type="button" class="pill ${activeAtelierTab === c.slug ? 'active-cyan' : ''}" data-at-tab="${escapeHtml(c.slug)}">
          🎨 ${escapeHtml(c.titel || c.slug)}
        </button>
      `);
      if (browser.active || !creations.length) {
        const bSuffix = (window.innerWidth > 760 && browser.title) ? ' · ' + escapeHtml(browser.title.slice(0, 28)) : '';
        tabButtons.push(`
          <button type="button" class="pill ${activeAtelierTab === '__browser__' ? 'active-cyan' : ''}" data-at-tab="__browser__">
            🌐 Eigen Browser${bSuffix}
          </button>
        `);
      }
      tabsEl.innerHTML = tabButtons.join('');
      tabsEl.querySelectorAll('[data-at-tab]').forEach(btn => {
        btn.onclick = () => {
          activeAtelierTab = btn.dataset.atTab || '';
          renderAtelierModal();
        };
      });

      if (activeAtelierTab === '__browser__' || !creations.length) {
        iframe.hidden = true;
        bFull.hidden = false;
        if (openExt) {
          openExt.hidden = !browser.url;
          if (browser.url) openExt.href = browser.url;
        }
        if (dlLink) dlLink.hidden = true;
        const browserTitle = browser.title || browser.url || 'Eva’s Live Chromium Weergave';
        $('atelier-browser-meta').innerHTML = browser.active
          ? `<div><strong style="color:#e0f2fe;font-size:0.92rem;">🌐 ${escapeHtml(browserTitle)}</strong>${browser.url ? `<div style="font-size:0.76rem;color:#7dd3fc;">${escapeHtml(browser.url)}</div>` : ''}</div><span class="badge-ok">Headless Chromium Live</span>`
          : `<div style="color:var(--muted);font-size:0.86rem;">Eva heeft in deze sessie nog geen website geopend — geef hieronder een opdracht of klik op de autonome puls!</div>`;
        const bImg = $('atelier-browser-img');
        if (bImg) {
          bImg.hidden = !browser.has_screenshot;
          if (browser.has_screenshot) {
            bImg.src = `/internal/v1/appliance/living/browser-shot?t=${encodeURIComponent(browser.updated_at || '1')}`;
          }
        }
        $('atelier-browser-summary').textContent = browser.summary_preview || 'Vraag Eva gerust om een website te openen, prijzen/weer/nieuws te vergelijken of er direct een interactieve webapp van te bouwen.';
      } else {
        const picked = creations.find(c => c.slug === activeAtelierTab) || creations[0];
        bFull.hidden = true;
        iframe.hidden = false;
        const targetSrc = `/creaties/${encodeURIComponent(picked.slug)}?v=${encodeURIComponent(picked.updated_at || '1')}`;
        if (iframe.getAttribute('data-loaded-src') !== targetSrc) {
          iframe.setAttribute('data-loaded-src', targetSrc);
          iframe.src = targetSrc;
        }
        if (openExt) {
          openExt.hidden = false;
          openExt.href = `/creaties/${encodeURIComponent(picked.slug)}`;
        }
        if (dlLink) {
          dlLink.hidden = false;
          dlLink.href = `/creaties/${encodeURIComponent(picked.slug)}?download=1`;
        }
      }
    }

    function openAtelierModal(targetTab = '') {
      const modal = $('atelier-modal');
      if (!modal) return;
      if ($('command-hub-popover')) $('command-hub-popover').hidden = true;
      if (targetTab) activeAtelierTab = targetTab;
      modal.hidden = false;
      renderAtelierModal();
    }

    function closeAtelierModal() {
      const modal = $('atelier-modal');
      if (modal) modal.hidden = true;
    }

    async function triggerAutonomousPulse(focusHint = '') {
      userUnlockedAudio = true;
      spatialVisible = true;
      if (activeDrawer) closeDrawer();
      $('eva-subtitle').textContent = '⚡ Eva denkt nu zelf na, opent haar Chromium-browser en bouwt een live creatie in het Atelier…';
      try {
        const r = await fetch('/internal/v1/appliance/living/autonomy/pulse', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ async: true, force: true, focus_hint: String(focusHint || '').trim() })
        });
        const d = await r.json().catch(() => ({}));
        if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        if (d.detail) $('eva-subtitle').textContent = `⚡ ${d.detail}`;
      } catch (_e) {
        $('eva-subtitle').textContent = 'Kon autonome puls niet starten.';
      }
    }

    function syncTopHudClearance() {
      const hud = document.querySelector('.top-hud');
      if (!hud) return;
      const bottomPx = Math.max(52, Math.ceil(hud.getBoundingClientRect().bottom + 8));
      document.documentElement.style.setProperty('--hud-clear-top', `${bottomPx}px`);
    }

    function renderSpatialStage() {
      syncTopHudClearance();
      const wrap = $('spatial-stage');
      if (!wrap || !stage) return;
      const guestOn = !!(stage.household?.guest_mode_active);
      const sh = stage.channels?.smart_home || {};
      const auto = guestOn ? { running: false, creations: [], all_creations: [], missions: [], thoughts: [], browser: {} } : (stage.autonomy || {});
      const creations = Array.isArray(auto.creations) ? auto.creations : [];
      const allCreations = Array.isArray(auto.all_creations) && auto.all_creations.length ? auto.all_creations : creations;
      const missions = Array.isArray(auto.missions) ? auto.missions : [];
      const thoughts = Array.isArray(auto.thoughts) ? auto.thoughts : [];
      const browser = auto.browser || {};
      const spCards = guestOn ? [] : (stage.spatial_cards || []);
      const fb = stage.family_board || { groceries: [], focus_items: [], pinned_note: {} };

      const haBroken = !guestOn && sh.enabled && sh.secret_present && sh.health_status === 'auth_invalid';
      let haAlertHtml = '';
      if (haBroken) {
        const haUrl = (sh.url || 'http://homeassistant.local:8123').replace(/\\/+$/, '');
        haAlertHtml = `
          <div class="spatial-card accent-amber">
            <div class="sp-head">
              <div class="sp-title">🔑 Home Assistant sleutel verlopen</div>
              <span style="font-size:0.7rem;color:#fde68a;font-weight:700;">HTTP 401</span>
            </div>
            <div class="sp-sub">
              Home Assistant op <code>${escapeHtml(haUrl)}</code> weigert het huidige token. Plak direct een vers <em>Long-Lived Access Token</em>:
            </div>
            <div style="display:flex;gap:6px;margin-bottom:7px;">
              <input id="inline-ha-tok" type="password" autocomplete="off" placeholder="Plak nieuw HA token…" style="flex:1;min-width:0;padding:8px 10px;border-radius:10px;background:rgba(2,6,23,0.82);border:1px solid rgba(245,158,11,0.45);color:#fff;font-size:0.81rem;" />
              <button type="button" class="btn-primary" id="btn-inline-ha-fix" style="width:auto;padding:8px 13px;font-size:0.79rem;white-space:nowrap;">Herstel ↵</button>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.74rem;">
              <a href="${escapeHtml(haUrl)}/profile/security" target="_blank" rel="noopener" style="color:#fde68a;text-decoration:none;font-weight:600;">↗ Open /profile/security</a>
              <span id="inline-ha-msg" style="color:#cbd5e1;"></span>
            </div>
          </div>
        `;
      }

      let astraCardHtml = '';
      if (astraStream) {
        astraCardHtml = `
          <div class="spatial-card accent-violet">
            <div class="sp-head">
              <div class="sp-title">${astraMode === 'screen' ? '🖥️ Scherm-Co-Pilot actief' : '📷 Live Camera-Co-Pilot'}</div>
              <button type="button" class="close-x" id="btn-stop-astra">Stop ✕</button>
            </div>
            <div class="sp-sub" style="margin-bottom:7px;">
              Eva kijkt live met je mee. Stel gerust een vraag onderaan of klik op <em>Analyseer nu</em>.
            </div>
            <video id="astra-preview-card-video" autoplay playsinline muted style="width:100%;max-height:175px;object-fit:cover;border-radius:12px;border:1px solid rgba(168,85,247,0.42);background:#020617;margin-bottom:7px;"></video>
            ${lastVisionSummary ? `<div style="font-size:0.78rem;color:#e9d5ff;line-height:1.42;margin-bottom:7px;padding:7px 9px;border-radius:10px;background:rgba(59,7,100,0.38);">👁️ ${escapeHtml(lastVisionSummary)}</div>` : ''}
            <div class="sp-actions">
              <button type="button" class="sp-act-btn" id="btn-astra-analyze-now">🔍 Analyseer nu</button>
              <button type="button" class="sp-act-btn" data-sp-say="Kijk op mijn gedeelde beeld en vat de belangrijkste punten samen op een interactieve kaart.">✨ Vat samen op kaart</button>
            </div>
          </div>
        `;
      }

      let atelierCardHtml = '';
      const visibleCreations = creations.length ? creations : allCreations;
      if (!guestOn && visibleCreations.length > 0) {
        const topC = visibleCreations[0];
        const isHtmlApp = String(topC.media_type || '').startsWith('text/html');
        const otherCreations = allCreations.filter(x => x.slug !== topC.slug).slice(0, 4);
        atelierCardHtml = `
          <div class="spatial-card accent-cyan">
            <div class="sp-head">
              <div class="sp-title">🎨 ${escapeHtml(topC.titel || topC.slug)}</div>
              <div style="display:flex;gap:5px;align-items:center;">
                <span style="font-size:0.68rem;padding:2px 7px;border-radius:999px;background:rgba(16,185,129,0.22);border:1px solid rgba(16,185,129,0.5);color:#a7f3d0;font-weight:700;">ATELIER LIVE</span>
                ${creations.length > 0 ? `<button type="button" class="close-x" data-dismiss-creation="${escapeHtml(topC.slug)}" title="Verberg uit podium (blijft bewaard in Atelier)">✕</button>` : ''}
              </div>
            </div>
            ${topC.samenvatting ? `<div class="sp-sub" style="margin-bottom:6px;">${escapeHtml(topC.samenvatting)}</div>` : ''}
            ${isHtmlApp ? `
              <iframe
                class="atelier-inline-frame"
                sandbox="allow-scripts allow-forms allow-downloads"
                src="/creaties/${encodeURIComponent(topC.slug)}?v=${encodeURIComponent(topC.updated_at || '1')}"
                title="${escapeHtml(topC.titel || topC.slug)}"
              ></iframe>
            ` : ''}
            <div class="sp-actions">
              <button type="button" class="sp-act-btn" data-open-atelier="${escapeHtml(topC.slug)}">⛶ Open Studio groot</button>
              <a href="/creaties/${encodeURIComponent(topC.slug)}" target="_blank" rel="noopener" class="sp-act-btn" style="text-decoration:none;">↗ Los openen</a>
              <a href="/creaties/${encodeURIComponent(topC.slug)}?download=1" class="sp-act-btn" style="text-decoration:none;">⬇ Download</a>
            </div>
            ${otherCreations.length ? `
              <div style="margin-top:8px;padding-top:7px;border-top:1px solid rgba(148,163,184,0.16);display:flex;flex-wrap:wrap;gap:5px;">
                ${otherCreations.map(oc => `<button type="button" class="close-x" data-open-atelier="${escapeHtml(oc.slug)}" style="font-size:0.72rem;color:#bae6fd;">🎨 ${escapeHtml((oc.titel || oc.slug).slice(0, 26))}</button>`).join('')}
              </div>
            ` : ''}
          </div>
        `;
      }

      let browserCardHtml = '';
      if (!guestOn && browser.active) {
        let hostBadge = 'Chromium';
        try { if (browser.url) hostBadge = new URL(browser.url).hostname.replace(/^www\\./, ''); } catch (_e) {}
        browserCardHtml = `
          <div class="spatial-card accent-violet">
            <div class="sp-head">
              <div class="sp-title">🌐 ${escapeHtml((browser.title || 'Eva’s Eigen Browser').slice(0, 42))}</div>
              <span style="font-size:0.69rem;color:#d8b4fe;font-weight:700;">${escapeHtml(hostBadge)}</span>
            </div>
            ${browser.has_screenshot ? `
              <img
                class="browser-shot-img"
                src="/internal/v1/appliance/living/browser-shot?t=${encodeURIComponent(browser.updated_at || '1')}"
                alt="Live Chromium weergave"
                data-open-atelier="__browser__"
              />
            ` : ''}
            ${browser.summary_preview ? `<div style="font-size:0.75rem;color:#cbd5e1;line-height:1.4;margin-bottom:6px;">${escapeHtml(browser.summary_preview.slice(0, 160))}${browser.summary_preview.length > 160 ? '…' : ''}</div>` : ''}
            <div class="sp-actions">
              <button type="button" class="sp-act-btn" data-open-atelier="__browser__">🔍 Bekijk groot</button>
              ${browser.url ? `<a href="${escapeHtml(browser.url)}" target="_blank" rel="noopener" class="sp-act-btn" style="text-decoration:none;">↗ Open site</a>` : ''}
            </div>
          </div>
        `;
      }

      let autonomyCardHtml = '';
      if (!guestOn && stage.wizard_completed) {
        const topThought = thoughts[0] || null;
        const activeMissions = missions.slice(0, 3);
        const aide2 = auto.aide2 || {};
        const aideTrees = Array.isArray(aide2.trees) ? aide2.trees.slice(0, 2) : [];
        const aideUpdates = Array.isArray(aide2.installed_updates) ? aide2.installed_updates.filter(u => !u.rolled_back) : [];
        const aideOpenInc = Number(aide2.open_incidents_count || 0);
        autonomyCardHtml = `
          <div class="spatial-card ${auto.running ? 'accent-violet' : 'accent-cyan'}">
            <div class="sp-head">
              <div class="sp-title">🧬 AIDE² Geest, Zelfherstel &amp; Evolutie</div>
              <span style="font-size:0.7rem;font-weight:700;color:${auto.running ? '#e9d5ff' : '#7dd3fc'};">
                ${auto.running ? '⚡ Bezig…' : `${aide2.trees_count || 0} bomen · ${aideUpdates.length} updates`}
              </span>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:5px;margin-bottom:7px;">
              <span style="font-size:0.69rem;padding:3px 7px;border-radius:8px;background:rgba(16,185,129,0.16);border:1px solid rgba(16,185,129,0.4);color:#a7f3d0;">
                🛡️ Zelfherstel: ${aideOpenInc === 0 ? '0 open fouten' : `${aideOpenInc} in herstel`}
              </span>
              ${aideTrees.map(t => `
                <span style="font-size:0.69rem;padding:3px 7px;border-radius:8px;background:rgba(56,189,248,0.14);border:1px solid rgba(56,189,248,0.34);color:#bae6fd;">
                  🌳 ${escapeHtml(t.tree_id)} · score ${escapeHtml(String(t.best_score ?? 0))} (${t.node_count} stappen)
                </span>
              `).join('')}
            </div>
            ${topThought ? `
              <div style="padding:8px 10px;border-radius:12px;background:rgba(8,47,73,0.46);border:1px solid rgba(56,189,248,0.28);margin-bottom:7px;">
                <div style="font-size:0.72rem;color:#7dd3fc;font-weight:700;margin-bottom:2px;">💭 ${escapeHtml(topThought.titel || 'Reflectie')}</div>
                <div style="font-size:0.76rem;color:#e2e8f0;line-height:1.42;">${renderSafeInlineLinks(topThought.tekst || '')}</div>
                ${topThought.creatie_slug ? `<button type="button" class="sp-act-btn" data-open-atelier="${escapeHtml(topThought.creatie_slug)}" style="margin-top:6px;padding:4px 9px;font-size:0.71rem;">🎨 Open webapp</button>` : ''}
              </div>
            ` : `
              <div class="sp-sub" style="margin-bottom:7px;">
                Eva denkt zelfstandig na, opent haar eigen browser voor echte data en bouwt interactieve webapps voor Jaap &amp; Lola.
              </div>
            `}
            ${activeMissions.map(m => `
              <div style="padding:7px 9px;border-radius:11px;background:rgba(15,23,42,0.62);border:1px solid rgba(148,163,184,0.16);margin-bottom:6px;">
                <div style="display:flex;justify-content:space-between;gap:6px;font-size:0.77rem;font-weight:700;color:#f1f5f9;">
                  <span>${m.status === 'afgerond' ? '✓' : '🎯'} ${escapeHtml(m.titel)}</span>
                  <span style="font-size:0.68rem;color:${m.status === 'afgerond' ? '#6ee7b7' : '#7dd3fc'};">${escapeHtml(m.status || 'actief')}</span>
                </div>
                ${m.volgende_stap_of_inzicht ? `<div style="font-size:0.73rem;color:#94a3b8;margin-top:2px;line-height:1.35;">${renderSafeInlineLinks(m.volgende_stap_of_inzicht.slice(0, 140))}</div>` : ''}
              </div>
            `).join('')}
            <form id="auto-pulse-form" style="display:flex;gap:5px;margin-top:7px;">
              <input id="auto-focus-in" type="text" placeholder="Optioneel onderwerp…" style="flex:1;min-width:0;padding:6px 9px;border-radius:9px;background:rgba(2,6,23,0.82);border:1px solid var(--border);color:#fff;font-size:0.76rem;" />
              <button type="submit" class="btn-primary" id="btn-auto-pulse-now" ${auto.running ? 'disabled' : ''} style="width:auto;padding:6px 11px;font-size:0.75rem;white-space:nowrap;">
                ${auto.running ? '⏳ Bezig…' : '⚡ Onderneem nu'}
              </button>
            </form>
          </div>
        `;
      }

      const spatialCardHtmls = spCards.map(c => {
        const acc = ['cyan', 'emerald', 'amber', 'violet'].includes(c.accent) ? c.accent : 'cyan';
        const metrics = Array.isArray(c.metrics) ? c.metrics : [];
        const items = Array.isArray(c.items) ? c.items : [];
        const acties = Array.isArray(c.acties) ? c.acties : [];
        return `
          <div class="spatial-card accent-${acc}">
            <div class="sp-head">
              <div class="sp-title">✨ ${escapeHtml(c.titel || 'Overzicht')}</div>
              <button type="button" class="close-x" data-dismiss-sp="${escapeHtml(c.card_id)}" title="Sluit kaart">✕</button>
            </div>
            ${c.ondertitel ? `<div class="sp-sub">${escapeHtml(c.ondertitel)}</div>` : ''}
            ${metrics.length ? `
              <div class="sp-metrics">
                ${metrics.map(m => `
                  <div class="sp-metric">
                    <div class="sp-metric-lbl">${escapeHtml(m.label || '')}</div>
                    <div class="sp-metric-val">${escapeHtml(m.waarde || '')}</div>
                    ${m.hint ? `<div class="sp-metric-hint">${escapeHtml(m.hint)}</div>` : ''}
                  </div>
                `).join('')}
              </div>
            ` : ''}
            ${items.map((it, idx) => `
              <div class="sp-item ${it.klaar ? 'done' : ''}" data-toggle-sp="${escapeHtml(c.card_id)}" data-sp-idx="${idx}">
                <span class="sp-check">${it.klaar ? '✓' : ''}</span>
                <div style="flex:1;min-width:0;">
                  <div class="sp-item-txt" style="font-size:0.82rem;font-weight:600;color:#f1f5f9;">
                    ${it.badge ? `<span style="font-size:0.68rem;padding:2px 6px;border-radius:6px;background:rgba(56,189,248,0.18);color:#7dd3fc;margin-right:5px;">${escapeHtml(it.badge)}</span>` : ''}${escapeHtml(it.tekst || '')}
                  </div>
                  ${it.detail ? `<div style="font-size:0.74rem;color:var(--muted);margin-top:1px;">${escapeHtml(it.detail)}</div>` : ''}
                </div>
              </div>
            `).join('')}
            ${acties.length ? `
              <div class="sp-actions">
                ${acties.map(a => `<button type="button" class="sp-act-btn" data-sp-say="${escapeHtml(a.zeg || '')}">${escapeHtml(a.label || '')}</button>`).join('')}
              </div>
            ` : ''}
          </div>
        `;
      });

      let familyBoardHtml = '';
      if (!guestOn && stage.wizard_completed) {
        const groceries = Array.isArray(fb.groceries) ? fb.groceries : [];
        const focusItems = Array.isArray(fb.focus_items) ? fb.focus_items : [];
        const noteTxt = fb.pinned_note?.text || '';
        const anyDone = groceries.some(g => g.done) || focusItems.some(f => f.done);

        familyBoardHtml = `
          <div class="spatial-card accent-emerald">
            <div class="sp-head">
              <div class="sp-title">🏡 Gezinsbord · ${escapeHtml(stage.household?.owner_name || 'Jaap')}${(stage.household?.family_members || []).length ? ' &amp; ' + escapeHtml(stage.household.family_members.join(', ')) : ''}</div>
              ${anyDone ? '<button type="button" class="close-x" id="btn-fb-clear-done" style="font-size:0.72rem;">Wis klaar</button>' : '<span style="font-size:0.72rem;color:#6ee7b7;">Live</span>'}
            </div>
            ${noteTxt ? `<div style="font-size:0.77rem;color:#a7f3d0;padding:7px 9px;border-radius:10px;background:rgba(6,78,59,0.38);margin-bottom:8px;">📌 ${escapeHtml(noteTxt)}</div>` : ''}
            ${focusItems.map(f => `
              <div class="sp-item ${f.done ? 'done' : ''}" data-fb-op="toggle_focus" data-fb-id="${escapeHtml(f.id)}">
                <span class="sp-check">${f.done ? '✓' : ''}</span>
                <div style="flex:1;min-width:0;">
                  <div class="sp-item-txt" style="font-size:0.8rem;font-weight:600;">
                    <span style="font-size:0.68rem;color:#6ee7b7;margin-right:4px;">[${escapeHtml(f.for_whom || 'Gezin')}]</span>${escapeHtml(f.label)}
                  </div>
                  ${f.detail ? `<div style="font-size:0.72rem;color:var(--muted);">${escapeHtml(f.detail)}</div>` : ''}
                </div>
              </div>
            `).join('')}
            ${groceries.map(g => `
              <div class="sp-item ${g.done ? 'done' : ''}" data-fb-op="toggle_grocery" data-fb-id="${escapeHtml(g.id)}">
                <span class="sp-check">${g.done ? '✓' : ''}</span>
                <div style="flex:1;min-width:0;">
                  <div class="sp-item-txt" style="font-size:0.8rem;">🛒 ${escapeHtml(g.label)}${g.detail ? ` <span style="color:var(--muted);">(${escapeHtml(g.detail)})</span>` : ''}</div>
                </div>
              </div>
            `).join('')}
            <form id="fb-quick-form" style="display:flex;gap:5px;margin-top:7px;">
              <select id="fb-quick-kind" style="padding:6px 7px;border-radius:9px;background:rgba(2,6,23,0.78);border:1px solid var(--border);color:#cbd5e1;font-size:0.74rem;">
                <option value="grocery">🛒 Boodschap</option>
                <option value="focus">🎯 Actiepunt</option>
              </select>
              <input id="fb-quick-in" type="text" placeholder="Voeg snel toe…" style="flex:1;min-width:0;padding:6px 9px;border-radius:9px;background:rgba(2,6,23,0.78);border:1px solid var(--border);color:#fff;font-size:0.78rem;" />
              <button type="submit" class="btn-ghost" style="padding:6px 10px;font-size:0.76rem;">+</button>
            </form>
          </div>
        `;
      }

      const taskSnap = guestOn ? { active_count: 0, items: [] } : (stage.tasks || { active_count: 0, items: [] });
      const taskItems = Array.isArray(taskSnap.items) ? taskSnap.items : [];
      const activeTasksCount = Number(taskSnap.active_count || 0);
      const anyFinishedTasks = taskItems.some(t => t.status !== 'running');
      let tasksCardHtml = '';
      if (!guestOn && stage.wizard_completed) {
        tasksCardHtml = `
          <div class="spatial-card ${activeTasksCount > 0 ? 'accent-cyan' : 'accent-emerald'}">
            <div class="sp-head">
              <div class="sp-title">📋 Opdrachten &amp; Uitkomsten</div>
              <div style="display:flex;gap:6px;align-items:center;">
                <span style="font-size:0.69rem;font-weight:700;padding:2px 7px;border-radius:999px;background:${activeTasksCount > 0 ? 'rgba(56,189,248,0.22)' : 'rgba(16,185,129,0.18)'};border:1px solid ${activeTasksCount > 0 ? 'rgba(56,189,248,0.55)' : 'rgba(16,185,129,0.42)'};color:${activeTasksCount > 0 ? '#bae6fd' : '#a7f3d0'};">
                  ${activeTasksCount > 0 ? `⏳ ${activeTasksCount} bezig` : `${taskItems.length} uitgevoerd`}
                </span>
                ${anyFinishedTasks ? '<button type="button" class="close-x" id="btn-tasks-clear-done" style="font-size:0.71rem;" title="Wis afgeronde opdrachten">Wis klaar</button>' : ''}
              </div>
            </div>
            ${taskItems.length === 0 ? `
              <div class="sp-sub">Nog geen opdrachten op dit scherm. Voor je privé-achtergrondopdrachten open je de eigenaarcockpit op de Eva-pc.</div>
            ` : `
              <div style="max-height:${activeSpatialTab === 'opdrachten' ? '420px' : '260px'};overflow-y:auto;display:flex;flex-direction:column;gap:7px;padding-right:2px;">
                ${taskItems.slice(0, activeSpatialTab === 'opdrachten' ? 12 : 4).map(tk => {
                  const isRun = tk.status === 'running';
                  const isFail = tk.status === 'failed';
                  const badgeBg = isRun ? 'rgba(56,189,248,0.22)' : (isFail ? 'rgba(244,63,94,0.2)' : 'rgba(16,185,129,0.18)');
                  const badgeBorder = isRun ? 'rgba(56,189,248,0.62)' : (isFail ? 'rgba(244,63,94,0.5)' : 'rgba(16,185,129,0.42)');
                  const badgeCol = isRun ? '#7dd3fc' : (isFail ? '#fda4af' : '#6ee7b7');
                  const startedMs = Number(tk.started_epoch_ms || 0);
                  const liveSec = isRun && startedMs > 0 ? Math.max(1, Math.round((Date.now() - startedMs) / 1000)) : Number(tk.elapsed_s || 0);
                  const durLabel = liveSec ? `${liveSec}s` : '';
                  const badgeTxt = isRun ? `⏳ BEZIG${durLabel ? ' · ' + durLabel : ''}` : (isFail ? `⚠️ NIET GELUKT${durLabel ? ' · ' + durLabel : ''}` : `✅ KLAAR${durLabel ? ' · ' + durLabel : ''}`);
                  const steps = Array.isArray(tk.steps) ? tk.steps : [];
                  const curAct = String(tk.current_activity || '').trim();
                  let timeStr = '';
                  try {
                    if (tk.started_at) timeStr = new Date(tk.started_at).toLocaleTimeString('nl-NL', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
                  } catch (_e) {}
                  return `
                    <div style="padding:8px 10px;border-radius:11px;background:rgba(15,23,42,0.78);border:1px solid ${badgeBorder};">
                      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:4px;">
                        <span ${isRun && startedMs > 0 ? `data-task-started-ms="${startedMs}"` : ''} style="font-size:0.68rem;font-weight:700;padding:2px 6px;border-radius:6px;background:${badgeBg};color:${badgeCol};">${escapeHtml(badgeTxt)}</span>
                        <span style="font-size:0.68rem;color:var(--muted);">${escapeHtml(tk.channel || 'Gesprek')}${timeStr ? ' · ' + escapeHtml(timeStr) : ''}</span>
                      </div>
                      <div style="font-size:0.8rem;font-weight:700;color:#f8fafc;line-height:1.35;margin-bottom:5px;">${escapeHtml(tk.prompt || '')}</div>
                      ${isRun && curAct ? `
                        <div style="font-size:0.73rem;color:#38bdf8;font-weight:600;margin-bottom:5px;padding:4px 7px;border-radius:7px;background:rgba(56,189,248,0.12);border:1px solid rgba(56,189,248,0.28);">
                          🔄 ${escapeHtml(curAct)}
                        </div>
                      ` : ''}
                      ${steps.length > 0 ? `
                        <div style="display:flex;flex-direction:column;gap:3px;margin-bottom:5px;padding:5px 7px;border-radius:8px;background:rgba(2,6,23,0.68);">
                          ${steps.slice(-6).map(st => {
                            const stRun = st.state === 'running';
                            const stFail = st.ok === false || st.state === 'failed';
                            const icon = stRun ? '⏳' : (stFail ? '⚠️' : '✓');
                            const col = stRun ? '#38bdf8' : (stFail ? '#fda4af' : '#bae6fd');
                            const elMs = !stRun && st.elapsed_ms ? ` (${st.elapsed_ms >= 1000 ? (st.elapsed_ms / 1000).toFixed(1) + 's' : st.elapsed_ms + 'ms'})` : '';
                            return `
                              <div style="font-size:0.72rem;color:${col};font-weight:${stRun ? '700' : '400'};line-height:1.34;">
                                <strong>${icon}</strong> ${stRun ? 'Nu bezig: ' : ''}${escapeHtml(st.label || st.tool || '')}${escapeHtml(elMs)}${st.detail ? ` <span style="color:#94a3b8;font-weight:400;">— ${escapeHtml(st.detail.slice(0, 82))}</span>` : ''}
                              </div>
                            `;
                          }).join('')}
                        </div>
                      ` : (isRun && !curAct ? `
                        <div style="font-size:0.72rem;color:#7dd3fc;margin-bottom:4px;">🧠 Eva analyseert je vraag en kiest de juiste tools…</div>
                      ` : (!isRun ? `
                        <div style="font-size:0.71rem;color:#94a3b8;margin-bottom:4px;">💬 Direct beantwoord zonder externe tool-aanroep</div>
                      ` : ''))}
                      ${tk.outcome ? `
                        <div style="font-size:0.75rem;color:#e2e8f0;line-height:1.38;padding-top:4px;border-top:1px solid rgba(148,163,184,0.14);">
                          <strong style="color:${isFail ? '#fda4af' : '#a7f3d0'};">Uitkomst:</strong> ${renderSafeInlineLinks(tk.outcome.slice(0, 240))}${tk.outcome.length > 240 ? '…' : ''}
                        </div>
                      ` : ''}
                      ${!isRun && tk.prompt ? `
                        <div style="margin-top:5px;display:flex;justify-content:flex-end;">
                          <button type="button" class="close-x" data-retry-task="${escapeHtml(tk.prompt)}" style="font-size:0.69rem;color:#7dd3fc;">↻ Opnieuw uitvoeren</button>
                        </div>
                      ` : ''}
                    </div>
                  `;
                }).join('')}
              </div>
            `}
          </div>
        `;
      }

      const anyContent = !!(haAlertHtml || astraCardHtml || tasksCardHtml || atelierCardHtml || browserCardHtml || autonomyCardHtml || spatialCardHtmls.length || familyBoardHtml);
      hasActiveSpatialCards = anyContent;
      const cardCountBadge = allCreations.length + (browser.active ? 1 : 0) + spCards.length + (astraStream ? 1 : 0) + (haBroken ? 1 : 0) + activeTasksCount;
      const isMobStage = window.innerWidth <= 760;
      if ($('tasks-hud-label')) {
        $('tasks-hud-label').textContent = activeTasksCount > 0
          ? `⏳ ${activeTasksCount} bezig`
          : (taskItems.length > 0
              ? (isMobStage ? `(${taskItems.length})` : `Opdrachten (${taskItems.length})`)
              : (isMobStage ? 'Taken' : 'Opdrachten'));
      }
      if ($('btn-tasks-hud')) {
        $('btn-tasks-hud').hidden = guestOn || !stage.wizard_completed;
        $('btn-tasks-hud').classList.toggle('active-cyan', activeTasksCount > 0 || (spatialVisible && activeSpatialTab === 'opdrachten'));
      }
      if ($('spatial-hud-label')) {
        $('spatial-hud-label').textContent = activeTasksCount > 0
          ? `⏳ Opdrachten (${activeTasksCount} bezig)`
          : (isMobStage
              ? (cardCountBadge > 0 ? `Podium (${cardCountBadge})` : 'Podium')
              : (cardCountBadge > 0 ? `Atelier & Podium (${cardCountBadge})` : 'Opdrachten & Podium'));
      }
      if ($('btn-spatial-toggle')) {
        $('btn-spatial-toggle').classList.toggle('active-cyan', spatialVisible && hasActiveSpatialCards);
      }

      wrap.hidden = !spatialVisible || !hasActiveSpatialCards || !!activeDrawer;
      document.body.classList.toggle('spatial-open', !wrap.hidden);

      const floatEl = $('live-task-float');
      if (floatEl) {
        const runningTask = taskItems.find(t => t.status === 'running');
        if (!guestOn && stage.wizard_completed && wrap.hidden && runningTask) {
          const rSteps = Array.isArray(runningTask.steps) ? runningTask.steps : [];
          const lastSt = rSteps.length ? rSteps[rSteps.length - 1] : null;
          const rStartMs = Number(runningTask.started_epoch_ms || 0);
          const rSec = rStartMs > 0 ? Math.max(1, Math.round((Date.now() - rStartMs) / 1000)) : Number(runningTask.elapsed_s || 1);
          const actTxt = runningTask.current_activity
            ? '🔄 ' + escapeHtml(runningTask.current_activity)
            : (lastSt ? `${lastSt.state === 'running' ? '⏳ Nu bezig: ' : '✓ '}${escapeHtml(lastSt.label || lastSt.tool || '')}` : '🧠 Tools & stappen worden uitgevoerd…');
          floatEl.hidden = false;
          floatEl.innerHTML = `
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:3px;">
              <strong ${rStartMs > 0 ? `data-float-started-ms="${rStartMs}"` : ''} style="font-size:0.74rem;color:#7dd3fc;">⏳ Eva voert opdracht uit · ${rSec}s</strong>
              <span style="font-size:0.69rem;color:#bae6fd;text-decoration:underline;">Open overzicht →</span>
            </div>
            <div style="font-size:0.8rem;font-weight:700;color:#f8fafc;line-height:1.32;">${escapeHtml((runningTask.prompt || '').slice(0, 110))}</div>
            <div style="font-size:0.73rem;color:#38bdf8;margin-top:3px;">${actTxt}</div>
          `;
        } else {
          floatEl.hidden = true;
        }
      }

      const blocks = [];
      if (!guestOn && stage.wizard_completed) {
        const taskTabBadge = activeTasksCount > 0
          ? ` (⏳${activeTasksCount})`
          : (taskItems.length ? ` (${taskItems.length})` : '');
        blocks.push(`
          <div class="spatial-seg-bar">
            <button type="button" class="spatial-seg-btn ${activeSpatialTab === 'focus' ? 'active' : ''}" data-seg-tab="focus">✨ Actueel</button>
            <button type="button" class="spatial-seg-btn ${activeSpatialTab === 'opdrachten' ? 'active' : ''}" data-seg-tab="opdrachten">📋 Opdrachten${taskTabBadge}</button>
            <button type="button" class="spatial-seg-btn ${activeSpatialTab === 'atelier' ? 'active' : ''}" data-seg-tab="atelier">🎨 Atelier${allCreations.length ? ` (${allCreations.length})` : ''}</button>
            <button type="button" class="spatial-seg-btn ${activeSpatialTab === 'gezin' ? 'active' : ''}" data-seg-tab="gezin">🧭 Geest</button>
            <button type="button" class="spatial-close-mob mobile-only" id="btn-close-spatial-mob" title="Terug naar 3D Eva">✕</button>
          </div>
        `);
        if (activeSpatialTab === 'opdrachten') {
          if (tasksCardHtml) blocks.push(tasksCardHtml);
        } else if (activeSpatialTab === 'atelier') {
          if (atelierCardHtml) blocks.push(atelierCardHtml);
          if (browserCardHtml) blocks.push(browserCardHtml);
          if (!atelierCardHtml && !browserCardHtml && autonomyCardHtml) blocks.push(autonomyCardHtml);
        } else if (activeSpatialTab === 'gezin') {
          if (autonomyCardHtml) blocks.push(autonomyCardHtml);
          if (familyBoardHtml) blocks.push(familyBoardHtml);
        } else {
          // 'focus': ALWAYS show 📋 Opdrachten & Uitkomsten FIRST so both running and completed tasks are immediately visible!
          if (tasksCardHtml && (taskItems.length > 0 || activeTasksCount > 0 || evaThinkingNow)) {
            blocks.push(tasksCardHtml);
          }
          if (astraCardHtml) blocks.push(astraCardHtml);
          if (haAlertHtml && blocks.length < 3) blocks.push(haAlertHtml);
          if (blocks.length < 3) {
            if (creations.length > 0 && atelierCardHtml) {
              blocks.push(atelierCardHtml);
            } else if (spatialCardHtmls.length > 0) {
              blocks.push(spatialCardHtmls[0]);
            } else if (browserCardHtml) {
              blocks.push(browserCardHtml);
            } else if (tasksCardHtml && !blocks.includes(tasksCardHtml)) {
              blocks.push(tasksCardHtml);
            } else if (autonomyCardHtml) {
              blocks.push(autonomyCardHtml);
            }
          }
          if (blocks.length <= 2 && !haAlertHtml && !astraCardHtml && familyBoardHtml && !spatialCardHtmls.length && activeTasksCount === 0) {
            blocks.push(familyBoardHtml);
          }
        }
      } else if (astraCardHtml) {
        blocks.push(astraCardHtml);
      }

      const newHtml = blocks.join('');
      const sig = JSON.stringify({
        tab: activeSpatialTab,
        guestOn,
        shHealth: sh.health_status,
        astraOn: !!astraStream,
        lastVisionSummary,
        tasks: taskItems.slice(0, 8).map(t => [
          t.task_id,
          t.status,
          t.current_activity || '',
          (t.steps || []).map(s => [s.step_id || '', s.state || '', s.ok, s.label || '', s.detail || '']),
          t.outcome
        ]),
        creations: creations.map(c => [c.slug, c.updated_at]),
        allCreations: allCreations.map(c => [c.slug, c.updated_at]),
        browser: [browser.active, browser.updated_at, browser.url, browser.title],
        autoRunning: !!auto.running,
        aide2: auto.aide2?.updated_at || '',
        thoughts: thoughts.slice(0, 1).map(t => t.id),
        missions: missions.slice(0, 3).map(m => [m.missie_id, m.status, m.updated_at]),
        spCards,
        fb
      });
      if (sig === lastSpatialSignature && wrap.children.length > 0) {
        if (astraStream && $('astra-preview-card-video') && !$('astra-preview-card-video').srcObject) {
          $('astra-preview-card-video').srcObject = astraStream;
        }
        return;
      }
      lastSpatialSignature = sig;
      wrap.innerHTML = newHtml;

      wrap.querySelectorAll('[data-seg-tab]').forEach(btn => {
        btn.onclick = () => {
          activeSpatialTab = btn.dataset.segTab || 'focus';
          lastSpatialSignature = '';
          renderSpatialStage();
        };
      });
      if ($('btn-close-spatial-mob')) {
        $('btn-close-spatial-mob').onclick = () => {
          spatialVisible = false;
          renderSpatialStage();
        };
      }

      if (astraStream && $('astra-preview-card-video')) {
        $('astra-preview-card-video').srcObject = astraStream;
      }

      // Wire interactive spatial handlers
      const fixBtn = $('btn-inline-ha-fix');
      if (fixBtn) {
        fixBtn.onclick = async () => {
          const tok = ($('inline-ha-tok')?.value || '').trim();
          const msg = $('inline-ha-msg');
          if (!tok) return;
          fixBtn.disabled = true;
          fixBtn.textContent = '⏳…';
          if (msg) msg.textContent = 'Testen & herstarten…';
          try {
            const r = await fetch('/internal/v1/appliance/living/smart-home/connect', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ url: sh.url || 'http://homeassistant.local:8123', token: tok, allow_effects: sh.allow_effects !== false })
            });
            const d = await r.json();
            if (!r.ok) {
              if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Token geweigerd'; }
              fixBtn.disabled = false;
              fixBtn.textContent = 'Herstel ↵';
              return;
            }
            if (d.stage) applyStageState(d.stage);
            speakDutch(`Top! Home Assistant is weer helemaal verbonden.`);
          } catch (_e) {
            fixBtn.disabled = false;
            fixBtn.textContent = 'Herstel ↵';
          }
        };
      }

      if ($('btn-stop-astra')) {
        $('btn-stop-astra').onclick = () => stopAstraVisionCoPilot();
      }
      if ($('btn-astra-analyze-now')) {
        $('btn-astra-analyze-now').onclick = async () => {
          const q = $('talk-input').value.trim() || 'Beschrijf concreet en behulpzaam wat je op mijn beeld ziet.';
          $('talk-input').value = '';
          await inspectActiveAstraStreamAndSpeak(q);
        };
      }

      wrap.querySelectorAll('[data-open-atelier]').forEach(el => {
        el.onclick = () => openAtelierModal(el.dataset.openAtelier || '');
      });

      if ($('btn-tasks-clear-done')) {
        $('btn-tasks-clear-done').onclick = async () => {
          const r = await fetch('/internal/v1/appliance/living/tasks/clear', { method: 'POST' });
          const d = await r.json().catch(() => ({}));
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        };
      }
      wrap.querySelectorAll('[data-retry-task]').forEach(btn => {
        btn.onclick = () => {
          const p = (btn.dataset.retryTask || '').trim();
          if (p) sendLivingTurn({ text: p });
        };
      });

      wrap.querySelectorAll('[data-dismiss-creation]').forEach(btn => {
        btn.onclick = async ev => {
          ev.stopPropagation();
          const slug = btn.dataset.dismissCreation;
          const r = await fetch(`/internal/v1/appliance/living/creations/${encodeURIComponent(slug)}/dismiss`, { method: 'POST' });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        };
      });

      const autoForm = $('auto-pulse-form');
      if (autoForm) {
        autoForm.onsubmit = async ev => {
          ev.preventDefault();
          const hint = ($('auto-focus-in')?.value || '').trim();
          if ($('auto-focus-in')) $('auto-focus-in').value = '';
          await triggerAutonomousPulse(hint);
        };
      }

      wrap.querySelectorAll('[data-toggle-sp]').forEach(el => {
        el.onclick = async () => {
          const cid = el.dataset.toggleSp;
          const idx = Number(el.dataset.spIdx || 0);
          const r = await fetch(`/internal/v1/appliance/living/spatial-cards/${encodeURIComponent(cid)}/toggle`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ item_index: idx })
          });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        };
      });

      wrap.querySelectorAll('[data-dismiss-sp]').forEach(btn => {
        btn.onclick = async ev => {
          ev.stopPropagation();
          const cid = btn.dataset.dismissSp;
          const r = await fetch(`/internal/v1/appliance/living/spatial-cards/${encodeURIComponent(cid)}/dismiss`, { method: 'POST' });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        };
      });

      wrap.querySelectorAll('[data-sp-say]').forEach(btn => {
        btn.onclick = () => {
          userUnlockedAudio = true;
          const prompt = btn.dataset.spSay;
          if (prompt) sendLivingTurn({ text: prompt });
        };
      });

      wrap.querySelectorAll('[data-fb-op]').forEach(el => {
        el.onclick = async () => {
          const r = await fetch('/internal/v1/appliance/living/family-board', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ op: el.dataset.fbOp, id: el.dataset.fbId })
          });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        };
      });

      if ($('btn-fb-clear-done')) {
        $('btn-fb-clear-done').onclick = async () => {
          const r = await fetch('/internal/v1/appliance/living/family-board', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ op: 'clear_done' })
          });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        };
      }

      const fbForm = $('fb-quick-form');
      if (fbForm) {
        fbForm.onsubmit = async ev => {
          ev.preventDefault();
          const txt = ($('fb-quick-in')?.value || '').trim();
          if (!txt) return;
          const kind = $('fb-quick-kind')?.value || 'grocery';
          $('fb-quick-in').value = '';
          const r = await fetch('/internal/v1/appliance/living/family-board', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ kind, text: txt, for_whom: 'Gezin' })
          });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        };
      }
    }

    function applyStageState(nextStage, { preserveDrawerInputs = false } = {}) {
      stage = nextStage;
      const eva = stage.eva || {};
      const hh = stage.household || {};
      document.documentElement.lang = String(hh.language || 'nl-NL').split('-')[0] || 'nl';
      const pendAuto = stage.integrations?.pending_request;
      if (pendAuto && pendAuto.service_id && activeDrawer !== 'wizard') {
        const autoKey = `${pendAuto.service_id}:${pendAuto.requested_at || ''}:${pendAuto.ha_flow_id || ''}:${pendAuto.instructions_nl || ''}`;
        if (window.__evaLastAutoPendKey !== autoKey) {
          window.__evaLastAutoPendKey = autoKey;
          setTimeout(() => { if (activeDrawer !== 'integrations' && activeDrawer !== 'wizard') openDrawer('integrations', null, pendAuto.service_kind || 'auto'); }, 40);
        }
      }
      const sh = stage.channels?.smart_home || {};
      const org = stage.organism || {};

      const famNames = (hh.family_members || []).filter(Boolean);
      const householdLabel = famNames.length ? `${hh.owner_name || 'Jaap'} & ${famNames.join(', ')}` : (hh.owner_name || 'Thuis');
      $('hud-eva-name').innerHTML = `<span>${escapeHtml(eva.display_name || 'Eva')}</span><span class="hide-mobile"> · ${escapeHtml(householdLabel)}</span>`;
      if ($('hud-pulse-tag')) {
        $('hud-pulse-tag').textContent = hh.guest_mode_active
          ? 'Privéschild'
          : `${org.mood_label_nl || 'Warm & betrokken'} · ⚡${org.drives?.energy_pct ?? 84}%`;
      }
      $('rules-count').textContent = `(${(hh.custom_rules || []).length})`;

      const haHealthy = !!(sh.enabled && sh.secret_present && sh.health_status !== 'auth_invalid');
      const vaultSvcs = stage.integrations?.services || [];
      const customCaps = stage.integrations?.capabilities || [];
      const totalConnected = (haHealthy ? 1 : 0) + vaultSvcs.filter(s => s.has_credential).length;
      $('btn-smart-home').classList.toggle('active-emerald', totalConnected > 0);
      const isMobHud = window.innerWidth <= 760;
      $('ha-hud-label').textContent = sh.health_status === 'auth_invalid'
        ? (isMobHud ? '⚠️ HA Sleutel' : '⚠️ HA Sleutel (401)')
        : (totalConnected > 0
            ? `Koppelingen (${totalConnected})${!isMobHud && customCaps.length ? ' · ' + customCaps.length + ' skills' : ''}`
            : (sh.lan_detected?.reachable || stage.integrations?.unifi_detected?.reachable ? 'Koppelingen (gevonden!)' : 'Koppelingen & Kluis'));

      const guestOn = !!hh.guest_mode_active;
      document.body.classList.toggle('guest-mode', guestOn);
      $('btn-guest-mode').classList.toggle('active-guest', guestOn);
      $('guest-mode-label').textContent = guestOn ? (isMobHud ? 'Privé' : 'Privéschild AAN') : 'Visite';
      if ($('mob-btn-guest')) $('mob-btn-guest').classList.toggle('active-guest', guestOn);
      if ($('mob-guest-lbl')) $('mob-guest-lbl').textContent = guestOn ? 'Privé AAN' : 'Visite';
      $('hud-dot').classList.toggle('warn', guestOn);

      if (guestOn) {
        evaMoodHex = 0xf59e0b;
      } else {
        const activePreset = (eva.presets || []).find(p => p.preset_id === eva.preset_id);
        if (activePreset?.color) evaMoodHex = parseInt(activePreset.color.replace('#', ''), 16) || 0x38bdf8;
      }

      // Hide top-bar Wizard pill once onboarding is completed (still accessible inside 🎛️ Regie!)
      $('btn-wizard').hidden = !!stage.wizard_completed;
      $('wiz-hud-label').textContent = stage.wizard_completed ? 'Wizard' : 'Kennismaking (' + wizardStep + '/6)';
      if ($('voice-engine-label') && stage.realtime_voice?.selected_model) {
        $('voice-engine-label').textContent = stage.realtime_voice.selected_model;
      }

      renderSpatialStage();
      if ($('atelier-modal') && !$('atelier-modal').hidden) {
        renderAtelierModal();
      }
      if (!window.__evaLiveSecondTicker) {
        window.__evaLiveSecondTicker = setInterval(() => {
          const nowMs = Date.now();
          document.querySelectorAll('[data-task-started-ms]').forEach(el => {
            const ms = Number(el.getAttribute('data-task-started-ms') || 0);
            if (ms > 0) {
              const sec = Math.max(1, Math.round((nowMs - ms) / 1000));
              el.textContent = `⏳ BEZIG · ${sec}s`;
            }
          });
          document.querySelectorAll('[data-float-started-ms]').forEach(el => {
            const ms = Number(el.getAttribute('data-float-started-ms') || 0);
            if (ms > 0) {
              const sec = Math.max(1, Math.round((nowMs - ms) / 1000));
              el.textContent = `⏳ Eva voert opdracht uit · ${sec}s`;
            }
          });
        }, 1000);
      }
      const needFastPoll = !!(stage.autonomy?.running || (stage.tasks?.active_count || 0) > 0);
      if (needFastPoll && !autonomyFastTimer) {
        autonomyFastTimer = setInterval(async () => {
          const st = await pollStage();
          await pollBackgroundWorkReturns();
          if (!st?.autonomy?.running && !(st?.tasks?.active_count > 0) && !evaThinkingNow && autonomyFastTimer) {
            clearInterval(autonomyFastTimer);
            autonomyFastTimer = null;
          }
        }, 1000);
      } else if (!needFastPoll && !evaThinkingNow && autonomyFastTimer) {
        clearInterval(autonomyFastTimer);
        autonomyFastTimer = null;
      }

      if (!preserveDrawerInputs && activeDrawer) {
        renderDrawer(activeDrawer);
      }
    }

    async function sendLivingTurn(payload) {
      livingTurnInFlight = true;
      touchConversationActivity();
      try {
        return await _sendLivingTurnImpl(payload);
      } finally {
        livingTurnInFlight = false;
        touchConversationActivity();
      }
    }

    async function _sendLivingTurnImpl(payload) {
      // If Astra Screen/Camera Co-Pilot is active, capture a fresh visual frame so Eva literally sees what you show her!
      if (astraStream && payload.text && !payload.preset_id && !payload.text.startsWith('/')) {
        const frameB64 = captureLiveAstraFrameB64();
        if (frameB64) {
          $('eva-subtitle').textContent = `${astraMode === 'screen' ? '🖥️' : '📷'} Eva kijkt mee op je beeld…`;
          try {
            const vr = await fetch('/internal/v1/appliance/living/vision-look', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                image_jpeg_b64: frameB64,
                camera_hint: astraMode === 'screen' ? 'Gedeeld scherm' : 'Live camera',
                prompt: payload.text
              })
            });
            const vd = await vr.json().catch(() => ({}));
            if (vd?.ok && vd.summary_nl) {
              lastVisionSummary = vd.summary_nl;
              renderSpatialStage();
            }
          } catch (_e) {}
        }
      }

      // If user is already in a live WebRTC/Gemini call and typed text, send straight into the live session!
      if (liveCallSession && payload.text && !payload.preset_id && !payload.text.startsWith('/')) {
        if (GOODBYE_PHRASE_RE.test(payload.text)) {
          await stopRealtimeLiveCall(
            wakeSentinelEnabled
              ? '💤 Gesprek afgesloten — ik luister op de achtergrond weer lokaal naar "Hé Eva".'
              : '👋 Gesprek afgesloten. Klik op 🎙️ wanneer je weer wilt praten.'
          );
          return;
        }
        if (liveCallSession.dc && liveCallSession.dc.readyState === 'open') {
          if (liveCallSession.protocol === 'codex_v3') {
            liveCallSession.dc.send(JSON.stringify({
              type: 'session.context.append',
              channel: 'commentary',
              content: [{ type: 'input_text', text: `De gebruiker typte zojuist tijdens ons live gesprek: ${payload.text}. Reageer direct en natuurlijk in het Nederlands (of delegeer direct als het om huis, geheugen, gezinsbord of ruimtelijke kaarten gaat).` }]
            }));
            liveCallSession.dc.send(JSON.stringify({
              type: 'session.context.append',
              channel: 'speakable',
              content: [{ type: 'input_text', text: payload.text }]
            }));
          } else {
            liveCallSession.dc.send(JSON.stringify({
              type: 'conversation.item.create',
              item: { type: 'message', role: 'user', content: [{ type: 'input_text', text: payload.text }] }
            }));
            liveCallSession.dc.send(JSON.stringify({ type: 'response.create' }));
          }
          return;
        }
        if (liveCallSession.ws && liveCallSession.ws.readyState === WebSocket.OPEN) {
          liveCallSession.ws.send(JSON.stringify({ type: 'text', text: payload.text }));
          return;
        }
      }

      $('btn-send').disabled = true;
      evaThinkingNow = true;
      markLocalInteraction();
      stopSpeaking();
      const useUnifiedVoice = canUseUnifiedCodexVoice();
      if (useUnifiedVoice && audioEnabled) {
        // Pre-warm the shared single-voice WebRTC wire in parallel while Eva thinks!
        ensureUnifiedVoiceWire().catch(() => {});
      }
      $('eva-subtitle').textContent = `${stage?.eva?.display_name || 'Eva'} denkt met je mee…`;
      setTimeout(() => { pollStage().catch(() => {}); }, 220);
      const liveTurnPoll = setInterval(() => { pollStage().catch(() => {}); }, 1000);
      try {
        const recentSp = liveCallSession?.currentSpeakerMatch || (window._lastEvaSpeakerMatch && (Date.now() - window._lastEvaSpeakerMatch.at < 28000) ? window._lastEvaSpeakerMatch.match : null);
        const turnPayload = (recentSp && !payload.speaker_match && liveCallSession)
          ? { ...payload, speaker_match: recentSp, client_id: evaClientId }
          : { ...payload, client_id: evaClientId };
        const res = await fetch('/internal/v1/appliance/living/turn-stream', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(turnPayload)
        });
        if (!res.ok || !res.body) {
          const d = await res.json().catch(() => ({}));
          $('eva-subtitle').textContent = d.detail || 'Er ging iets mis.';
          return;
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buf = '', draftText = '', clauseCount = 0;

        while (true) {
          const { value, done } = await reader.read();
          buf += decoder.decode(value || new Uint8Array(), { stream: !done });
          let nl;
          while ((nl = buf.indexOf('\\n')) >= 0) {
            const line = buf.slice(0, nl).trim();
            buf = buf.slice(nl + 1);
            if (!line) continue;
            let ev;
            try { ev = JSON.parse(line); } catch (_e) { continue; }
            if (ev.type === 'filler' && ev.text) {
              if (useUnifiedVoice) {
                $('eva-subtitle').textContent = ev.text;
              } else {
                enqueueSpeechClause(ev.text, { reset: true, updateSubtitle: true });
              }
            } else if (ev.type === 'progress' && ev.text) {
              if (!draftText) $('eva-subtitle').textContent = ev.text;
              setBackgroundStatusBanner(ev.text);
            } else if (ev.type === 'delta' && ev.text) {
              evaThinkingNow = false;
              setBackgroundStatusBanner('');
              draftText += ev.text;
              $('eva-subtitle').textContent = stripSpokenMarkdown(draftText) || draftText;
            } else if (ev.type === 'speech_clause' && ev.text) {
              evaThinkingNow = false;
              if (!useUnifiedVoice) {
                clauseCount += 1;
                enqueueSpeechClause(ev.text, { reset: false, updateSubtitle: !draftText });
              }
            } else if (ev.type === 'final') {
              evaThinkingNow = false;
              setBackgroundStatusBanner('');
              if (ev.stage) {
                applyStageState(ev.stage, { preserveDrawerInputs: !!activeDrawer });
              } else {
                refreshStage().catch(() => {});
              }
              if (Array.isArray(ev.applied_changes)) ev.applied_changes.forEach(pushHeardCard);
              if (ev.open_spatial_tab) {
                if (activeDrawer) closeDrawer();
                spatialVisible = true;
                activeSpatialTab = ev.open_spatial_tab;
                lastSpatialSignature = '';
                renderSpatialStage();
              }
              if (ev.navigate_url) {
                scheduleLocalNavigation(ev.navigate_url);
              }
              if (ev.conjure_preset) selectedIntegrationPreset = ev.conjure_preset;
              if (ev.conjure_panel && (activeDrawer !== 'wizard' || ev.conjure_panel === 'wizard')) {
                openDrawer(ev.conjure_panel, null, ev.conjure_preset || null);
              }
              waveUntil = performance.now() + 1800;
              if (ev.ok && ev.response_mode === 'silent') { $('eva-subtitle').textContent = 'Uitgevoerd.'; } else if (ev.reply_text) {
                appendTranscriptTurn(payload.text || '', ev.reply_text);
                const cleanReply = stripSpokenMarkdown(ev.reply_text) || ev.reply_text;
                $('eva-subtitle').textContent = cleanReply;
                if (useUnifiedVoice || clauseCount === 0) {
                  enqueueSpeechClause(cleanReply, { reset: false, updateSubtitle: false });
                }
              }
              if (ev.close_live_session) {
                setTimeout(() => {
                  if (liveCallSession) {
                    stopRealtimeLiveCall(
                      wakeSentinelEnabled
                        ? '💤 Sessie afgesloten — ik luister op de achtergrond weer lokaal naar "Hé Eva".'
                        : '👋 Sessie afgesloten. Klik op 🎙️ of typ wanneer je weer wilt praten.'
                    );
                  } else {
                    if (activeDrawer) closeDrawer();
                    $('eva-subtitle').textContent = wakeSentinelEnabled
                      ? '💤 Sessie afgesloten — ik luister lokaal naar "Hé Eva".'
                      : '👋 Sessie afgesloten.';
                  }
                }, 1600);
              }
            } else if (ev.type === 'error') {
              evaThinkingNow = false;
              $('eva-subtitle').textContent = ev.detail || 'Er ging iets mis.';
            }
          }
          if (done) break;
        }
      } finally {
        clearInterval(liveTurnPoll);
        evaThinkingNow = false;
        $('btn-send').disabled = false;
        refreshStage().catch(() => {});
      }
    }

    // --- 6. Guided 6-Step 3D Onboarding Wizard & Quick Drawers ---
    function openDrawer(kind, step = null, preset = null) {
      if ($('command-hub-popover')) $('command-hub-popover').hidden = true;
      activeDrawer = kind;
      if (step !== null) wizardStep = step;
      if (preset) {
        selectedIntegrationPreset = preset;
      } else if (kind === 'smart_home') {
        selectedIntegrationPreset = 'home_assistant';
      }
      $('stage-drawer').hidden = false;
      document.body.classList.add('drawer-open');
      syncTopHudClearance();
      renderSpatialStage();
      renderDrawer(kind);
    }

    function closeDrawer() {
      activeDrawer = null;
      $('stage-drawer').hidden = true;
      document.body.classList.remove('drawer-open');
      renderSpatialStage();
    }

    function buildSmartHomeSectionHtml(sh) {
      const authBad = sh.health_status === 'auth_invalid';
      const connected = !!(sh.enabled && sh.secret_present && !authBad);
      const det = sh.lan_detected || {};
      const defaultUrl = (sh.url || det.url || 'http://homeassistant.local:8123').replace(/\\/+$/, '');
      const statusBadge = authBad
        ? '<span style="font-size:0.75rem;padding:4px 9px;border-radius:999px;background:rgba(120,53,15,0.78);border:1px solid rgba(245,158,11,0.7);color:#fde68a;font-weight:700;">⚠️ Token verlopen (HTTP 401)</span>'
        : (connected
            ? '<span class="badge-ok">✓ Actief gekoppeld</span>'
            : (det.reachable
                ? `<span class="badge-info">🟢 Gevonden op ${escapeHtml(det.ip || 'thuisnetwerk')}</span>`
                : '<span style="font-size:0.76rem; color:var(--muted);">Nog niet gekoppeld</span>'));
      return `
        <div class="card-sec">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:8px;">
            <strong style="font-size:0.92rem;">🏡 Home Assistant Koppeling</strong>
            ${statusBadge}
          </div>
          <div style="padding:10px 12px; border-radius:12px; background:rgba(8,47,73,0.48); border:1px solid rgba(56,189,248,0.38); margin-bottom:10px;">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:6px;">
              <strong style="font-size:0.81rem; color:#bae6fd;">🔑 Hulp bij je Home Assistant Token maken</strong>
              <button type="button" class="btn-ghost" id="btn-ha-voice-guide" style="padding:4px 9px; font-size:0.75rem; border-color:rgba(56,189,248,0.5); color:#e0f2fe;">
                🔊 Laat Eva stap voor stap helpen
              </button>
            </div>
            <ol id="ha-steps-list" style="margin:0 0 8px; padding-left:18px; font-size:0.78rem; color:#e2e8f0; line-height:1.48;">
              <li>Klik hieronder op <strong>↗ Open mijn Home Assistant Beveiliging</strong> (en log zo nodig in).</li>
              <li>Scroll helemaal omlaag naar <strong>Langlevende toegangstokens</strong> (<em>Long-lived access tokens</em>).</li>
              <li>Klik op <strong>Token aanmaken</strong>, geef als naam <code>Eva</code> en kopieer de getoonde code.</li>
              <li>Plak die code hieronder in het token-veld en klik op <strong>Verbind &amp; Activeer</strong>!</li>
            </ol>
            <a id="btn-ha-open-sec" href="${escapeHtml(defaultUrl)}/profile/security" target="_blank" rel="noopener" class="btn-ghost" style="display:inline-flex; width:100%; justify-content:center; text-decoration:none; font-size:0.8rem; color:#7dd3fc; border-color:rgba(56,189,248,0.45);">
              ↗ Open mijn Home Assistant Beveiliging (/profile/security)
            </a>
          </div>
          <div class="field"><label for="ha-url-in">Home Assistant adres</label>
            <input id="ha-url-in" type="text" value="${escapeHtml(defaultUrl)}" placeholder="http://homeassistant.local:8123" /></div>
          ${('family_calendar_entity' in sh) && ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname) ? `<div class="field"><label for="ha-family-calendar">Gedeelde gezinsagenda voor bord en spraak (optioneel)</label>
            <input id="ha-family-calendar" type="text" value="${escapeHtml(sh.family_calendar_entity || '')}" placeholder="calendar.gezin" /><small>Vul het entiteit-ID van de gedeelde agenda in, niet dat van een privéagenda.</small></div>` : ''}
          <div class="field">
            <label>Long-Lived Access Token ${sh.secret_present ? '(opgeslagen — leeg laten om huidig token te houden)' : ''}</label>
            <input id="ha-tok-in" type="password" autocomplete="off" placeholder="Plak hier het gekopieerde Home Assistant token…" />
          </div>
          <label class="check-row">
            <input id="ha-eff-in" type="checkbox" ${sh.allow_effects !== false ? 'checked' : ''} />
            <span>Eva mag lampen &amp; schakelaars ook echt bedienen (niet alleen uitlezen)</span>
          </label>
          <button type="button" class="btn-primary" id="btn-connect-ha" style="margin-top:6px;">
            🔌 Verbind &amp; Activeer Home Assistant direct
          </button>
          <div id="ha-status-msg" style="margin-top:8px; font-size:0.82rem;"></div>
        </div>
      `;
    }

    let selectedIntegrationPreset = 'auto';

    function buildHeyEvaSectionHtml() {
      const hv = stage.modules?.ha_voice || {};
      const sh = stage.channels?.smart_home || {};
      const haAuthBad = sh.health_status === 'auth_invalid';
      const haOk = !!(sh.enabled && sh.secret_present && !haAuthBad);
      const sats = hv.discovered_satellites || [];
      const linkedCount = sats.length || Object.keys(hv.linked_devices || {}).length;
      const badge = hv.ha_auto_configured
        ? `<span class="badge-ok">✓ Gekoppeld (${linkedCount || 1} speaker${linkedCount === 1 ? '' : 's'})</span>`
        : (hv.enabled
            ? '<span class="badge-info">🔊 Module AAN · Klaar om te koppelen</span>'
            : '<span style="font-size:0.76rem; color:var(--gold);">Module staat nog uit (wordt automatisch aangezet)</span>');

      const satsHtml = sats.length
        ? `<div style="margin:8px 0 10px; display:flex; flex-wrap:wrap; gap:6px;">
             ${sats.map(s => `<span class="badge-info" style="font-size:0.75rem;">🔊 ${escapeHtml(s.name || s.satellite_id)} <span style="opacity:0.7;">(${escapeHtml(s.satellite_id)})</span></span>`).join('')}
           </div>`
        : (haAuthBad
            ? `<div style="margin:8px 0 10px; padding:9px 11px; border-radius:11px; background:rgba(120,53,15,0.45); border:1px solid rgba(245,158,11,0.65); font-size:0.78rem; color:#fde68a; line-height:1.44;">
                 ⚠️ <strong>Home Assistant weigert het huidige token (HTTP 401).</strong> Eva’s spraakpoort staat klaar, maar om jouw <code>assist_satellite.*</code> speakers op te vragen moet je eerst een vers Long-Lived Access Token plakken bij <button type="button" class="btn-ghost" data-integ-tab="home_assistant" style="display:inline-flex; width:auto; padding:2px 8px; font-size:0.74rem; margin-left:3px; border-color:rgba(245,158,11,0.7); color:#fef3c7;">🏡 Home Assistant vernieuwen →</button>
               </div>`
            : `<div style="font-size:0.78rem; color:var(--muted); margin:6px 0 10px;">
                 ${haOk
                   ? 'Klik hieronder om je Home Assistant Voice PE / Assist-satellieten automatisch te vinden en direct met Eva te koppelen.'
                   : 'Koppel eerst hierboven Home Assistant met je token — daarna koppelt Eva automatisch je Voice PE / Hey Eva speakers!'}
               </div>`);

      return `
        <div class="card-sec" style="border-color:rgba(56,189,248,0.42);">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:6px;">
            <strong style="font-size:0.92rem;">🔊 Home Assistant "Hey Eva" &amp; Huiskamerspeakers</strong>
            ${badge}
          </div>
          <div style="font-size:0.79rem; color:var(--muted); line-height:1.45;">
            Zet automatisch de module <strong>Spraak &amp; Huiskamerspeakers</strong> aan, ontdekt je <code>assist_satellite.*</code> speakers (zoals Home Assistant Voice PE) en koppelt de <strong>Eva2</strong>-spraakpipeline in Home Assistant rechtstreeks aan deze Eva op <code>${escapeHtml(hv.eva_voice_url || stage.primary_origin || 'http://127.0.0.1:8765')}</code>.
          </div>
          <div style="margin-top:7px; padding:7px 10px; border-radius:9px; background:rgba(15,23,42,0.65); border:1px solid rgba(56,189,248,0.28); font-size:0.75rem; color:#cbd5e1; line-height:1.42;">
            🎙️ <strong>Stemherkenning op Voice PE (zonder custom firmware):</strong> Eva biedt nu ook een eigen <strong>Wyoming STT + Stemherkenning-poort</strong> op <code>${escapeHtml(hv.wyoming_endpoint || 'poort 10310')}</code>. Klik op de koppelknop hieronder zodat Home Assistant de ruwe 16 kHz Voice PE-audio via Wyoming naar Eva stuurt en Eva direct herkent wie er in de kamer praat!
          </div>
          ${satsHtml}
          <button type="button" class="btn-primary" id="btn-connect-hey-eva" style="margin-top:4px;">
            🔗 ${hv.ha_auto_configured ? 'Hercontroleer &amp; Synchroniseer "Hey Eva" in Home Assistant' : 'Zet Spraakmodule Aan &amp; Koppel "Hey Eva" in Home Assistant'}
          </button>
          <div id="hey-eva-status-msg" style="margin-top:8px; font-size:0.81rem; line-height:1.44;"></div>
          <details style="margin-top:8px;">
            <summary style="font-size:0.76rem; color:var(--muted); cursor:pointer;">Geavanceerd / Nieuw Home Assistant systeem zonder eva2_voice component…</summary>
            <div style="margin-top:7px; font-size:0.76rem; color:#cbd5e1; line-height:1.45;">
              <div>Eva spraak-URL voor Home Assistant: <code>${escapeHtml(hv.eva_voice_url || stage.primary_origin || '')}</code></div>
              <div style="margin-top:5px;">
                Staat <code>custom_components/eva2_voice</code> nog niet op een nieuwe Home Assistant installatie?
                <a href="${escapeHtml(hv.zip_download_path || '/internal/v1/appliance/ha-voice/eva2_voice.zip')}" download="eva2_voice_home_assistant.zip" style="color:#38bdf8; font-weight:600;">Download eva2_voice.zip ↗</a>,
                pak uit in <code>/config/custom_components/eva2_voice</code>, herstart Home Assistant één keer en klik hierboven op koppelen.
              </div>
            </div>
          </details>
        </div>
      `;
    }

    function buildEvaModulesCardHtml() {
      const defaultCatalog = [
        { id: 'voice', title: 'Spraak & Huiskamerspeakers (Hey Eva)', summary: 'Spreek met Eva via Home Assistant Voice PE speakers, telefoon en browser.', ram_hint: '+0 MB extra', enabled: false, status_label: 'Uitgeschakeld' },
        { id: 'smart_home', title: 'Slim Huis & Sensoren (Home Assistant)', summary: 'Lees sensoren en bedien verlichting, scènes en klimaat lokaal.', ram_hint: '+0 MB extra', enabled: false, status_label: 'Uitgeschakeld' },
        { id: 'holostage', title: 'HoloStage & Schermen (3D Podium & Pocket)', summary: '3D Eva-weergave en live gezinskaarten op wandpaneel, tv en telefoon.', ram_hint: '+0 MB extra', enabled: true, status_label: '✓ Ingeschakeld' },
        { id: 'digital_work', title: 'Zelfstandig Werk & Veilige Browser', summary: 'Laat Eva op de achtergrond informatie uitzoeken en eigen Python-skills bouwen.', ram_hint: '+250 MB tijdens taak', enabled: true, status_label: '✓ Ingeschakeld' },
        { id: 'telegram', title: 'Telegram (Privé & Gezin)', summary: 'Chat onderweg veilig met Eva vanaf je telefoon zonder gebruikers-ID.', ram_hint: '+35 MB RAM', enabled: false, status_label: 'Uitgeschakeld' },
        { id: 'mail', title: 'E-mail & Postvak', summary: 'Geef Eva een eigen postvak of koppel IMAP/SMTP in de kluis.', ram_hint: '+0 MB extra', enabled: false, status_label: 'Uitgeschakeld' }
      ];
      const items = (stage.modules?.items && stage.modules.items.length) ? stage.modules.items : defaultCatalog;
      const icons = {
        voice: '🔊',
        smart_home: '🏡',
        holostage: '✨',
        digital_work: '🛠️',
        telegram: '✈️',
        mail: '✉️'
      };
      return `
        <div class="card-sec">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:6px;">
            <strong style="font-size:0.93rem;">🧩 Eva Modules Kiezen (Aan / Uit)</strong>
            <span class="badge-info">${items.filter(m => m.enabled).length} van ${items.length} actief</span>
          </div>
          <div style="font-size:0.78rem; color:var(--muted); margin-bottom:10px; line-height:1.42;">
            Kies precies welke onderdelen van Eva je wilt gebruiken (je kunt dit ook altijd gewoon aan Eva zelf vragen!). Zet <strong>Spraak &amp; Huiskamerspeakers</strong> aan om direct met Home Assistant <em>"Hey Eva"</em> te koppelen.
          </div>
          <div style="display:flex; flex-direction:column; gap:7px;">
            ${items.map(m => `
              <div class="list-item" style="align-items:center; gap:10px; padding:9px 11px; border-radius:11px; background:${m.enabled ? 'rgba(14,65,102,0.34)' : 'rgba(2,6,23,0.48)'}; border:1px solid ${m.enabled ? 'rgba(56,189,248,0.42)' : 'rgba(148,163,184,0.16)'};">
                <div style="flex:1; min-width:0;">
                  <div style="font-weight:700; font-size:0.84rem; display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                    <span>${icons[m.id] || '⚙️'} ${escapeHtml(m.title)}</span>
                    <span style="font-size:0.7rem; font-weight:600; color:${m.enabled ? '#6ee7b7' : '#94a3b8'};">${escapeHtml(m.status_label || (m.enabled ? 'Ingeschakeld' : 'Uit'))}</span>
                  </div>
                  <div style="font-size:0.74rem; color:var(--muted); line-height:1.36; margin-top:2px;">${escapeHtml(m.summary || '')} <span style="opacity:0.7;">(${escapeHtml(m.ram_hint || '')})</span></div>
                </div>
                <button type="button" class="${m.enabled ? 'btn-primary' : 'btn-ghost'}" data-toggle-mod="${escapeHtml(m.id)}" data-mod-next="${m.enabled ? '0' : '1'}" style="width:auto; min-width:86px; padding:7px 12px; font-size:0.78rem; white-space:nowrap;">
                  ${m.enabled ? '✓ Aan' : 'Zet aan'}
                </button>
              </div>
            `).join('')}
          </div>
          <div id="eva-modules-msg" style="margin-top:7px; font-size:0.8rem;"></div>
        </div>
      `;
    }

    function getIntegrationPresets(unifiUrl) {
      return {
        home_assistant: { label: '🏡 Home Assistant' },
        hey_eva: { label: '🔊 Hey Eva Speakers' },
        modules: { label: '🧩 Modules (6)' },
        unifi_network: {
          label: '📡 UniFi Netwerk',
          service_id: 'unifi_network',
          title: 'UniFi Netwerk & Wi-Fi',
          service_kind: 'unifi_network',
          base_url: unifiUrl || 'https://192.168.1.1',
          auth_mode: 'api_key',
          hint: 'Maak in UniFi OS → Instellingen → Control Plane → Integrations een API-Key aan (of kies Lokaal account hieronder).'
        },
        unifi_protect: {
          label: '🎥 UniFi Protect',
          service_id: 'unifi_protect',
          title: 'UniFi Protect Camera’s & Deurbel',
          service_kind: 'unifi_protect',
          base_url: unifiUrl || 'https://192.168.1.1',
          auth_mode: 'api_key',
          hint: 'Gebruik een UniFi OS Integration API-Key of een lokaal UniFi OS-account voor camera’s & slimme detecties.'
        },
        calendar: {
          label: '📅 Agenda',
          service_id: 'gezins_agenda',
          title: 'Agenda (CalDAV / iCloud / Google ICS)',
          service_kind: 'calendar',
          base_url: 'https://caldav.icloud.com',
          auth_mode: 'basic_auth',
          hint: 'Vul je CalDAV-adres + app-wachtwoord in, of kies "Geheime ICS-link" voor Google/Outlook agenda’s.'
        },
        email: {
          label: '✉️ E-mail',
          service_id: 'eigen_email',
          title: 'E-mail (IMAP & SMTP)',
          service_kind: 'email',
          base_url: 'imaps://imap.gmail.com:993',
          auth_mode: 'imap_password',
          hint: 'Vul je IMAP-server, e-mailadres en App-wachtwoord in (bijv. Gmail App-wachtwoord of eigen mailserver).'
        },
        smb: {
          label: '📁 Samba / NAS (smb://)',
          service_id: 'ha_samba_share',
          title: 'Samba Netwerkmap (HA /config of NAS)',
          service_kind: 'smb',
          base_url: 'smb://homeassistant.local/config',
          auth_mode: 'basic_auth',
          hint: 'Vul je Samba/NAS-adres in (bijv. smb://192.168.1.50/config) met gebruikersnaam en wachtwoord. Eva kan hiermee direct thema’s, YAML-configs en bestanden lezen & schrijven.'
        },
        ssh: {
          label: '🖥️ SSH / SFTP',
          service_id: 'ssh_server',
          title: 'SSH / SFTP Systeemtoegang',
          service_kind: 'ssh',
          base_url: 'ssh://homeassistant.local:22',
          auth_mode: 'basic_auth',
          hint: 'Vul je SSH-adres in (bijv. ssh://192.168.1.50:22) met gebruikersnaam en wachtwoord of SSH-sleutel.'
        },
        rest_api: {
          label: '🌐 Eigen API / Dienst',
          service_id: 'eigen_dienst',
          title: 'Eigen Dienst / API',
          service_kind: 'rest_api',
          base_url: 'https://',
          auth_mode: 'bearer_token',
          hint: 'Koppel elk systeem (zonnepanelen, NAS, P1-meter, webhook of REST-API). Eva bouwt zelf de ontbrekende logica erbij!'
        }
      };
    }

    function buildUniversalIntegrationsHtml() {
      const sh = stage.channels?.smart_home || {};
      const integ = stage.integrations || {};
      const pending = integ.pending_request;
      const unifiDet = integ.unifi_detected || {};
      const presets = getIntegrationPresets(unifiDet.reachable ? unifiDet.url : 'https://192.168.1.1');

      const pendUrlLow = String(pending?.default_url || '').trim().toLowerCase();
      const pendEffKind = (pendUrlLow.startsWith('smb://') || pendUrlLow.startsWith('cifs://') || pendUrlLow.startsWith('\\\\'))
        ? 'smb'
        : ((pendUrlLow.startsWith('ssh://') || pendUrlLow.startsWith('sftp://')) ? 'ssh' : (pending?.service_kind || ''));

      let activeKey = selectedIntegrationPreset;
      if (activeKey === 'auto') {
        if (pendEffKind && presets[pendEffKind]) {
          activeKey = pendEffKind;
        } else if (sh.health_status === 'auth_invalid' || (!(sh.enabled && sh.secret_present) && sh.lan_detected?.reachable)) {
          activeKey = 'home_assistant';
        } else if (unifiDet.reachable) {
          activeKey = 'unifi_network';
        } else {
          activeKey = 'home_assistant';
        }
      }

      const presetTabs = Object.entries(presets).map(([k, p]) => `
        <button type="button" class="chip" data-integ-tab="${escapeHtml(k)}" style="${k === activeKey ? 'border-color:#38bdf8;background:rgba(14,65,102,0.82);color:#fff;font-weight:700;' : ''}">
          ${escapeHtml(p.label)}
        </button>
      `).join('');

      const isHaFlowPending = !!(pending && pending.service_kind === 'ha_config_flow');
      const showPendingBanner = !!(pending && (isHaFlowPending || !pendEffKind || pendEffKind === activeKey));
      const haFlowFieldsHtml = isHaFlowPending && !pending.button_only
        ? (pending.flow_fields || []).map(f => f.input_type === 'boolean'
            ? `<label class="check-row"><input type="checkbox" data-stage-flow="${escapeHtml(f.name)}" ${f.default ? 'checked' : ''} /><span>${escapeHtml(f.label_nl)}</span></label>`
            : ((f.input_type === 'select' && Array.isArray(f.options) && f.options.length)
                ? `<div class="field"><label>${escapeHtml(f.label_nl)}</label><select data-stage-flow="${escapeHtml(f.name)}">${f.options.map(o => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`).join('')}</select></div>`
                : `<div class="field"><label>${escapeHtml(f.label_nl)}</label><input type="${f.input_type === 'password' ? 'password' : (f.input_type === 'number' ? 'number' : 'text')}" data-stage-flow="${escapeHtml(f.name)}" value="${escapeHtml(f.default ?? '')}" autocomplete="off" /></div>`)).join('')
        : '';
      const pendingBanner = showPendingBanner ? `
        <div class="card-sec" style="border-color:rgba(56,189,248,0.68); background:rgba(8,47,73,0.62);">
          <div style="font-size:0.82rem; font-weight:700; color:#7dd3fc; margin-bottom:4px;">✨ Eva staat klaar om te koppelen: ${escapeHtml(pending.title || pending.service_id)}</div>
          <div style="font-size:0.79rem; color:#e0f2fe; line-height:1.42;">${escapeHtml(pending.instructions_nl || 'Vul hieronder je gegevens veilig in Eva’s AES-256 Kluis in (buiten de chat om).')}</div>
          ${isHaFlowPending ? `${haFlowFieldsHtml}<button type="button" class="btn-primary" id="btn-ha-flow-submit" style="margin-top:8px;">${escapeHtml(pending.button_label_nl || '🔐 Koppel nu')}</button><div id="ha-flow-msg" style="margin-top:6px;font-size:0.79rem;"></div>` : ''}
        </div>
      ` : '';

      let formHtml = '';
      if (activeKey === 'home_assistant') {
        formHtml = buildSmartHomeSectionHtml(sh) + buildHeyEvaSectionHtml();
      } else if (activeKey === 'hey_eva') {
        formHtml = buildHeyEvaSectionHtml();
      } else if (activeKey === 'modules') {
        formHtml = buildEvaModulesCardHtml();
      } else {
        const p = presets[activeKey] || presets.rest_api;
        const usePending = !!(pending && pendEffKind === activeKey);
        const sid = usePending ? pending.service_id : p.service_id;
        const stitle = usePending ? pending.title : p.title;
        const surl = (usePending && pending.default_url) ? pending.default_url : p.base_url;
        const sauth = (activeKey === 'smb' || activeKey === 'ssh')
          ? 'basic_auth'
          : ((usePending && pending.auth_mode) ? pending.auth_mode : p.auth_mode);
        const shint = (usePending && pending.instructions_nl) ? pending.instructions_nl : p.hint;
        const unifiBadge = (activeKey.startsWith('unifi_') && unifiDet.reachable)
          ? `<span class="badge-info">🟢 Gevonden op ${escapeHtml(unifiDet.ip)}</span>`
          : '<span class="badge-info">🔐 AES-256 Kluis</span>';

        formHtml = `
          <div class="card-sec">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:8px;">
              <strong style="font-size:0.92rem;">${escapeHtml(p.label)} koppelen</strong>
              ${unifiBadge}
            </div>
            <div style="font-size:0.79rem; color:var(--muted); margin-bottom:10px; line-height:1.45;">
              ${escapeHtml(shint)}
            </div>
            <div class="uv-two-col" style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
              <div class="field"><label>Naam</label><input id="uv-title" type="text" value="${escapeHtml(stitle)}" /></div>
              <div class="field"><label>Kluis-ID</label><input id="uv-id" type="text" value="${escapeHtml(sid)}" /></div>
            </div>
            <input id="uv-kind" type="hidden" value="${escapeHtml(usePending ? (pendEffKind || pending.service_kind) : p.service_kind)}" />
            <div class="field"><label>Serveradres / URL</label><input id="uv-url" type="text" value="${escapeHtml(surl)}" placeholder="https://..." /></div>
            <div class="field"><label>Authenticatie</label>
              <select id="uv-auth">
                <option value="api_key" ${sauth === 'api_key' ? 'selected' : ''}>API-Key (bijv. UniFi X-API-KEY)</option>
                <option value="basic_auth" ${sauth === 'basic_auth' ? 'selected' : ''}>Gebruikersnaam + Wachtwoord (Lokaal UniFi / CalDAV)</option>
                <option value="imap_password" ${sauth === 'imap_password' ? 'selected' : ''}>E-mailadres + App-wachtwoord (IMAP/SMTP)</option>
                <option value="bearer_token" ${sauth === 'bearer_token' ? 'selected' : ''}>Bearer Token (REST / OAuth)</option>
                <option value="ics_url" ${sauth === 'ics_url' ? 'selected' : ''}>Alleen-lezen geheime ICS-link (zonder wachtwoord)</option>
              </select>
            </div>
            <div class="field" id="uv-user-wrap"><label>Gebruikersnaam / E-mailadres (alleen indien nodig)</label><input id="uv-user" type="text" autocomplete="off" placeholder="bijv. lokaal account of naam@voorbeeld.nl" /></div>
            <div class="field" id="uv-sec-wrap"><label>API-sleutel / Wachtwoord (blijft versleuteld buiten LLM)</label><input id="uv-secret" type="password" autocomplete="new-password" placeholder="Plak veilig in Eva’s Kluis…" /></div>
            ${activeKey.startsWith('unifi_') ? `<label class="check-row"><input id="uv-unifi-both" type="checkbox" checked /><span>Koppel met deze UniFi OS-sleutel direct zowel <strong>UniFi Netwerk</strong> als <strong>UniFi Protect</strong></span></label>` : ''}
            ${activeKey === 'email' ? `<div class="field"><label>Optioneel: SMTP-server (bijv. smtps://smtp.gmail.com:465)</label><input id="uv-smtp" type="text" placeholder="Automatisch afgeleid uit IMAP indien leeg" /></div>` : ''}
            <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;">
              <button type="button" class="btn-primary" id="btn-uv-connect" style="flex:1;">🔐 Test, Versleutel &amp; Activeer direct</button>
              <label class="btn-ghost" style="cursor:pointer;display:inline-flex;align-items:center;padding:8px 12px;">📥 Kluis-import (.json/.csv)<input id="stage-vault-imp" type="file" accept=".json,.csv,.1pux" hidden /></label>
            </div>
            <div id="uv-status-msg" style="margin-top:8px; font-size:0.82rem; line-height:1.42;"></div>
          </div>
        `;
      }

      const svcs = integ.services || [];
      const svcsHtml = svcs.length ? `
        <div class="card-sec">
          <strong style="display:block; font-size:0.86rem; margin-bottom:8px;">🔐 Actieve diensten in Eva's Kluis (${svcs.length})</strong>
          ${svcs.map(s => `
            <div class="list-item" style="align-items:flex-start;">
              <div>
                <div style="font-weight:700;">${escapeHtml(s.title)} <span style="font-size:0.72rem; color:#6ee7b7;">(${escapeHtml(s.service_id)})</span></div>
                <div style="font-size:0.75rem; color:var(--muted);">${escapeHtml(s.last_summary || s.base_url)}</div>
              </div>
              <button type="button" class="btn-ghost" data-del-svc="${escapeHtml(s.service_id)}" style="padding:5px 9px; font-size:0.75rem;">✕</button>
            </div>
          `).join('')}
        </div>
      ` : '';

      const caps = integ.capabilities || [];
      const capsHtml = `<div class="card-sec"><div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;"><strong style="font-size:0.86rem;">🛠️ Door Eva zelfgebouwde vaardigheden (${caps.length})</strong><span class="badge-info">Autonome Sandbox</span></div><div style="font-size:0.77rem; color:var(--muted); line-height:1.42; margin-bottom:${caps.length ? '8px' : '0'};">Vraag je Eva iets dat ze nog niet standaard kan? Dan zoekt ze zelf de documentatie op en programmeert, test en bewaart ze hier een nieuwe Python-vaardigheid.</div>${caps.map(c => `<div class="list-item" style="align-items:flex-start;"><div><div style="font-weight:700;">⚡ ${escapeHtml(c.title)} <span style="font-size:0.71rem; color:#7dd3fc;">(${escapeHtml(c.capability_id)})</span></div><div style="font-size:0.75rem; color:var(--muted);">${escapeHtml(c.description || 'Geverifieerd in geïsoleerde sandbox')}</div></div><button type="button" class="btn-ghost" data-del-cap="${escapeHtml(c.capability_id)}" style="padding:5px 9px; font-size:0.75rem;">✕</button></div>`).join('')}</div>`;

      const kbItems = integ.knowledge_bank || [];
      const kbHtml = `<div class="card-sec"><div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;"><strong style="font-size:0.86rem;">📚 Gezins-Kennisbank (${kbItems.length})</strong><span class="badge-info">Hindsight 1.3 · Letterlijk</span></div><div style="font-size:0.77rem; color:var(--muted); line-height:1.42; margin-bottom:8px;">Bewaar serienummers, apparaat-handleidingen, filtermaten, garanties of familierecepten 100% woord-voor-woord (zonder herschrijving). Je kunt dit ook gewoon tegen Eva zeggen!</div>${kbItems.map(k => `<div class="list-item" style="align-items:flex-start;"><div><div style="font-weight:700;">📄 ${escapeHtml(k.title)} <span style="font-size:0.7rem; color:#6ee7b7;">(${escapeHtml(k.category || 'huisinfo')})</span></div><div style="font-size:0.75rem; color:var(--muted); white-space:pre-wrap;">${escapeHtml(k.preview || '')}</div></div><button type="button" class="btn-ghost" data-del-kb="${escapeHtml(k.item_id)}" style="padding:5px 9px; font-size:0.75rem;">✕</button></div>`).join('')}
          <details style="margin-top:${kbItems.length ? '8px' : '2px'};"><summary style="font-size:0.79rem; color:#7dd3fc; cursor:pointer;">+ Nieuw naslagitem toevoegen…</summary><div style="margin-top:8px;"><div style="display:grid; grid-template-columns:1fr auto; gap:6px; margin-bottom:6px;"><input id="kb-title-in" type="text" placeholder="Titel (bijv. Warmtepomp filtermaat)" style="padding:7px 10px; border-radius:9px; background:rgba(2,6,23,0.78); border:1px solid var(--border); color:#fff; font-size:0.81rem;" /><select id="kb-cat-in" style="padding:7px 9px; border-radius:9px; background:rgba(2,6,23,0.78); border:1px solid var(--border); color:#fff; font-size:0.8rem;"><option value="handleiding">Handleiding</option><option value="code_of_serienummer">Code / Serienr.</option><option value="recept">Recept</option><option value="garantie">Garantie</option><option value="huisinfo" selected>Huisinfo</option></select></div>
              <textarea id="kb-body-in" rows="2" placeholder="Plak of typ exacte gegevens, stappen of codes…" style="width:100%; box-sizing:border-box; padding:8px 10px; border-radius:9px; background:rgba(2,6,23,0.78); border:1px solid var(--border); color:#fff; font-size:0.81rem; margin-bottom:6px;"></textarea>
              <button type="button" class="btn-ghost" id="btn-kb-save" style="width:100%;">💾 Bewaar in Gezins-Kennisbank</button>
              <div id="kb-msg" style="font-size:0.77rem; margin-top:4px;"></div>
            </div>
          </details>
        </div>
      `;

      return `
        ${pendingBanner}
        <div class="integ-tabs-row" style="display:flex; flex-wrap:wrap; gap:6px; margin-bottom:11px;">${presetTabs}</div>
        ${formHtml}
        ${svcsHtml}
        ${capsHtml}
        ${kbHtml}
      `;
    }

    function wireUniversalIntegrationsHandlers(rerenderFn) {
      wireSmartHomeHandlers(rerenderFn);
      const body = $('drawer-body');
      body.querySelectorAll('[data-integ-tab]').forEach(b => {
        b.onclick = () => {
          selectedIntegrationPreset = b.dataset.integTab;
          rerenderFn();
        };
      });

      body.querySelectorAll('[data-toggle-mod]').forEach(btn => {
        btn.onclick = async () => {
          userUnlockedAudio = true;
          const modId = btn.dataset.toggleMod;
          const wantOn = btn.dataset.modNext === '1';
          const msg = $('eva-modules-msg');
          btn.disabled = true;
          btn.textContent = '⏳ Bezig…';
          if (msg) {
            msg.style.color = '#bae6fd';
            msg.textContent = modId === 'voice' && wantOn
              ? 'Spraakmodule aanzetten & Home Assistant Hey Eva speakers koppelen…'
              : 'Module bijwerken en Eva’s kern synchroniseren…';
          }
          try {
            const r = await fetch(`/internal/v1/appliance/living/modules/${encodeURIComponent(modId)}/toggle`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ enabled: wantOn })
            });
            const d = await r.json();
            if (!r.ok) {
              if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Kon module niet wijzigen.'; }
              return;
            }
            if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
            rerenderFn();
            const msgAfter = $('eva-modules-msg');
            if (msgAfter) { msgAfter.style.color = '#6ee7b7'; msgAfter.textContent = '✓ ' + (d.detail || 'Bijgewerkt'); }
            pushHeardCard({
              title: '🧩 Module bijgewerkt',
              summary: d.detail || 'Instelling opgeslagen',
              change_id: d.change_id || '',
              undoable: !!d.change_id
            });
            if (d.detail) await speakDutch(d.detail);
          } finally {
            btn.disabled = false;
          }
        };
      });

      const heyBtn = $('btn-connect-hey-eva');
      if (heyBtn) {
        heyBtn.onclick = async () => {
          userUnlockedAudio = true;
          const msg = $('hey-eva-status-msg');
          heyBtn.disabled = true;
          heyBtn.textContent = '⏳ Spraakmodule aanzetten & Hey Eva speakers koppelen…';
          if (msg) {
            msg.style.color = '#bae6fd';
            msg.textContent = 'Zoeken naar assist_satellite speakers in Home Assistant en spraakbeleid activeren…';
          }
          setBackgroundStatusBanner('🔊 Eva zet Spraak & Huiskamerspeakers aan en koppelt "Hey Eva" in Home Assistant…');
          try {
            const r = await fetch('/internal/v1/appliance/living/ha-voice/connect', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({})
            });
            const d = await r.json();
            if (!r.ok) {
              setBackgroundStatusBanner('');
              if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Koppelen mislukt.'; }
              return;
            }
            setBackgroundStatusBanner('✅ Spraak & Hey Eva bijgewerkt!', { isDone: true });
            setTimeout(() => { if (!bgApplyRunning) setBackgroundStatusBanner(''); }, 4000);
            if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
            if (d.ha_reason === 'ha_auth_invalid') {
              selectedIntegrationPreset = 'home_assistant';
            }
            rerenderFn();
            const msgAfter = $('hey-eva-status-msg') || $('ha-status-msg');
            if (msgAfter) {
              msgAfter.style.color = d.ha_auto_configured ? '#6ee7b7' : '#fde68a';
              msgAfter.textContent = (d.ha_auto_configured ? '✓ ' : 'ℹ️ ') + (d.detail || '');
            }
            pushHeardCard({
              title: '🔊 Hey Eva & Huiskamerspeakers',
              summary: d.detail || 'Spraakpoort geactiveerd',
              undoable: false
            });
            if (d.detail) await speakDutch(d.detail);
          } finally {
            if ($('btn-connect-hey-eva')) {
              $('btn-connect-hey-eva').disabled = false;
            }
          }
        };
      }

      const authSel = $('uv-auth');
      const urlIn = $('uv-url');
      if (authSel) {
        const syncAuthVisibility = () => {
          const mode = authSel.value;
          const kVal = $('uv-kind') ? $('uv-kind').value : '';
          if ($('uv-user-wrap')) $('uv-user-wrap').style.display = (mode === 'basic_auth' || mode === 'imap_password' || kVal === 'smb' || kVal === 'ssh') ? 'block' : 'none';
          if ($('uv-sec-wrap')) $('uv-sec-wrap').style.display = (mode === 'ics_url') ? 'none' : 'block';
        };
        authSel.onchange = syncAuthVisibility;
        if (urlIn) {
          urlIn.oninput = () => {
            const uLow = urlIn.value.trim().toLowerCase();
            if (uLow.startsWith('smb://') || uLow.startsWith('cifs://') || uLow.startsWith('\\\\')) {
              if ($('uv-kind')) $('uv-kind').value = 'smb';
              authSel.value = 'basic_auth';
              syncAuthVisibility();
            } else if (uLow.startsWith('ssh://') || uLow.startsWith('sftp://')) {
              if ($('uv-kind')) $('uv-kind').value = 'ssh';
              authSel.value = 'basic_auth';
              syncAuthVisibility();
            }
          };
        }
        syncAuthVisibility();
      }

      const uvBtn = $('btn-uv-connect');
      if (uvBtn) {
        uvBtn.onclick = async () => {
          const msg = $('uv-status-msg');
          uvBtn.disabled = true;
          uvBtn.textContent = '⏳ Testen & versleutelen in Kluis…';
          msg.style.color = '#bae6fd';
          msg.textContent = 'Verbinding live controleren en sleutel AES-256 versleutelen…';
          try {
            const r = await fetch('/internal/v1/appliance/living/integrations/connect', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                service_id: $('uv-id').value.trim(),
                title: $('uv-title').value.trim(),
                service_kind: $('uv-kind').value,
                base_url: $('uv-url').value.trim(),
                auth_mode: $('uv-auth').value,
                username: $('uv-user') ? $('uv-user').value.trim() : '',
                secret: $('uv-secret') ? $('uv-secret').value.trim() : '',
                smtp_url: $('uv-smtp') ? $('uv-smtp').value.trim() : '',
                also_connect_unifi_pair: $('uv-unifi-both') ? $('uv-unifi-both').checked : false
              })
            });
            const d = await r.json();
            if (!r.ok) {
              msg.style.color = '#fb7185';
              msg.textContent = d.detail || 'Koppelen mislukt.';
              return;
            }
            if ($('uv-secret')) $('uv-secret').value = '';
            if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
            rerenderFn();
            pushHeardCard({ title: '🔐 Gekoppeld in Kluis!', summary: d.detail, undoable: false });
            if (d.resumed_goal_nl) {
              await sendLivingTurn({ text: `[Systeembevestiging: dienst '${d.service_id}' is zojuist veilig gekoppeld in de Kluis.] Rond nu direct het wachtende doel af: ${d.resumed_goal_nl}` });
            } else {
              await speakDutch(`Gelukt! ${d.detail} Je kunt me nu direct vragen om ermee te werken.`);
            }
          } finally {
            if ($('btn-uv-connect')) { $('btn-uv-connect').disabled = false; $('btn-uv-connect').textContent = '🔐 Test, Versleutel & Activeer direct'; }
          }
        };
      }
      if ($('btn-ha-flow-submit')) {
        $('btn-ha-flow-submit').onclick = async () => {
          const pend = stage.integrations?.pending_request || {};
          const fi = {}; body.querySelectorAll('[data-stage-flow]').forEach(el => { fi[el.getAttribute('data-stage-flow')] = el.type === 'checkbox' ? el.checked : el.value; });
          const r = await fetch('/internal/v1/appliance/living/integrations/connect', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ service_id: pend.service_id, title: pend.title, service_kind: 'ha_config_flow', ha_flow_id: pend.ha_flow_id, flow_input: fi })
          });
          const d = await r.json().catch(() => ({}));
          if (!r.ok || d.status === 'awaiting_physical_button' || d.status === 'awaiting_screen_input') {
            if ($('ha-flow-msg')) { $('ha-flow-msg').style.color = '#fb7185'; $('ha-flow-msg').textContent = d.detail || 'Nog één stap nodig.'; }
            if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: false });
            rerenderFn(); return;
          }
          if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: false });
          rerenderFn();
          pushHeardCard({ title: '🏠 Apparaat Gekoppeld!', summary: d.detail, undoable: false });
          if (d.resumed_goal_nl) await sendLivingTurn({ text: `[Systeembevestiging: '${pend.title}' is gekoppeld.] Rond nu direct het wachtende doel af: ${d.resumed_goal_nl}` });
          else await speakDutch(d.detail || 'Gelukt, direct gekoppeld!');
        };
      }
      if ($('stage-vault-imp')) {
        $('stage-vault-imp').onchange = async (ev) => {
          const f = ev.target.files && ev.target.files[0]; if (!f) return;
          const msg = $('uv-status-msg'), rawTxt = await f.text(), fn = f.name || '';
          const r = await fetch('/internal/v1/appliance/living/vault-import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content: rawTxt, filename: fn, mode: 'preview' }) });
          const d = await r.json().catch(() => ({}));
          if (!r.ok || !msg) { if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Preview mislukt.'; } return; }
          msg.replaceChildren(); msg.style.color = '#e0f2fe';
          const hd = document.createElement('div'); hd.textContent = d.summary_nl || `${d.count} items gevonden:`; msg.appendChild(hd);
          (d.candidates || []).slice(0, 60).forEach(c => {
            const lb = document.createElement('label'); lb.style.display = 'flex'; lb.style.gap = '6px'; lb.style.margin = '4px 0';
            const cb = document.createElement('input'); cb.type = 'checkbox'; cb.checked = Boolean(c.recommended_default); cb.dataset.stCand = c.candidate_id;
            const sp = document.createElement('span'); sp.textContent = `${c.title} (${c.service_kind})` + (c.username_masked ? ` · ${c.username_masked}` : '');
            lb.append(cb, sp); msg.appendChild(lb);
          });
          if ((d.candidates || []).length) {
            const cf = document.createElement('button'); cf.type = 'button'; cf.className = 'btn-primary'; cf.style.marginTop = '6px'; cf.textContent = '✓ Importeer gekozen items in Kluis';
            cf.onclick = async () => {
              const ids = Array.from(msg.querySelectorAll('input[data-st-cand]:checked')).map(el => el.dataset.stCand);
              if (!ids.length) return;
              const ri = await fetch('/internal/v1/appliance/living/vault-import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content: rawTxt, filename: fn, mode: 'import', selected_ids: ids }) });
              const di = await ri.json().catch(() => ({}));
              msg.replaceChildren(); msg.style.color = ri.ok ? '#6ee7b7' : '#fb7185'; msg.textContent = di.summary_nl || di.detail || '';
            };
            msg.appendChild(cf);
          }
        };
      }

      body.querySelectorAll('[data-del-svc]').forEach(b => {
        b.onclick = async () => {
          const r = await fetch(`/internal/v1/appliance/living/integrations/${encodeURIComponent(b.dataset.delSvc)}/remove`, { method: 'POST' });
          const d = await r.json();
          if (r.ok && d.stage) { applyStageState(d.stage, { preserveDrawerInputs: true }); rerenderFn(); }
        };
      });
      body.querySelectorAll('[data-del-cap]').forEach(b => {
        b.onclick = async () => {
          const r = await fetch(`/internal/v1/appliance/living/capabilities/${encodeURIComponent(b.dataset.delCap)}/remove`, { method: 'POST' });
          const d = await r.json();
          if (r.ok && d.stage) { applyStageState(d.stage, { preserveDrawerInputs: true }); rerenderFn(); }
        };
      });
      body.querySelectorAll('[data-del-kb]').forEach(b => {
        b.onclick = async () => {
          const r = await fetch(`/internal/v1/appliance/living/knowledge-bank/${encodeURIComponent(b.dataset.delKb)}/remove`, { method: 'POST' });
          const d = await r.json();
          if (r.ok && d.stage) { applyStageState(d.stage, { preserveDrawerInputs: true }); rerenderFn(); }
        };
      });
      const kbBtn = $('btn-kb-save');
      if (kbBtn) {
        kbBtn.onclick = async () => {
          const msg = $('kb-msg');
          kbBtn.disabled = true;
          try {
            const r = await fetch('/internal/v1/appliance/living/knowledge-bank', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                title: $('kb-title-in') ? $('kb-title-in').value.trim() : '',
                category: $('kb-cat-in') ? $('kb-cat-in').value : 'huisinfo',
                content: $('kb-body-in') ? $('kb-body-in').value.trim() : ''
              })
            });
            const d = await r.json();
            if (!r.ok) {
              if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Opslaan mislukt.'; }
              return;
            }
            if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: false });
            rerenderFn();
          } finally {
            if ($('btn-kb-save')) $('btn-kb-save').disabled = false;
          }
        };
      }
    }

    function wireSmartHomeHandlers(rerenderFn) {
      const urlIn = $('ha-url-in');
      const secLink = $('btn-ha-open-sec');
      if (urlIn && secLink) {
        urlIn.addEventListener('input', () => {
          const base = (urlIn.value.trim() || 'http://homeassistant.local:8123').replace(/\\/+$/, '');
          secLink.href = `${base}/profile/security`;
        });
      }
      const guideBtn = $('btn-ha-voice-guide');
      if (guideBtn) {
        guideBtn.onclick = () => {
          userUnlockedAudio = true;
          speakDutch('Klik in Home Assistant linksonder op je naam, kies het tabblad Beveiliging, scroll helemaal omlaag naar Langlevende toegangstokens en klik op Token aanmaken. Plak die code daarna hier in mijn kluis!');
        };
      }
      const btn = $('btn-connect-ha');
      if (!btn) return;
      btn.onclick = async () => {
        const msg = $('ha-status-msg');
        btn.disabled = true;
        btn.textContent = '⏳ Verbinden & Eva’s kern bijwerken (~15 sec)…';
        msg.style.color = '#bae6fd';
        msg.textContent = 'Verbinding testen en Eva’s Home Assistant-kern op de achtergrond herstarten…';
        setBackgroundStatusBanner('⚙️ Eva koppelt Home Assistant en herstart haar kern met jouw lampen & sensoren…');
        try {
          const r = await fetch('/internal/v1/appliance/living/smart-home/connect', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              url: $('ha-url-in').value.trim(),
              token: $('ha-tok-in').value.trim(),
              allow_effects: $('ha-eff-in').checked, ...($('ha-family-calendar')?.value !== $('ha-family-calendar')?.defaultValue ? { family_calendar_entity: $('ha-family-calendar').value.trim() } : {})
            })
          });
          const d = await r.json();
          if (!r.ok) {
            setBackgroundStatusBanner('');
            msg.style.color = '#fb7185';
            msg.textContent = d.detail || 'Koppelen mislukt.';
            return;
          }
          $('ha-tok-in').value = '';
          msg.style.color = '#6ee7b7';
          msg.textContent = '✓ ' + d.detail;
          setBackgroundStatusBanner('✅ Home Assistant actief gekoppeld!', { isDone: true });
          setTimeout(() => { if (!bgApplyRunning) setBackgroundStatusBanner(''); }, 4000);
          if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
          if (typeof rerenderFn === 'function') rerenderFn();
          pushHeardCard({
            title: 'Home Assistant actief!',
            summary: d.detail,
            undoable: false
          });
          await speakDutch(`Gelukt! Ik ben verbonden met je Home Assistant en zie ${d.discovered?.lights || 0} lampen, ${d.discovered?.switches || 0} schakelaars en ${d.discovered?.sensors || 0} sensoren. Vraag me gerust wat er aanstaat!`);
        } finally {
          btn.disabled = false;
          btn.textContent = '🔌 Verbind & Activeer Home Assistant direct';
        }
      };
    }

    function renderWizardStep() {
      const body = $('drawer-body');
      const eva = stage.eva || {};
      const hh = stage.household || {};
      document.documentElement.lang = String(hh.language || 'nl-NL').split('-')[0] || 'nl';
      const pendAuto = stage.integrations?.pending_request;
      if (pendAuto && pendAuto.service_id && activeDrawer !== 'wizard') {
        const autoKey = `${pendAuto.service_id}:${pendAuto.requested_at || ''}:${pendAuto.ha_flow_id || ''}:${pendAuto.instructions_nl || ''}`;
        if (window.__evaLastAutoPendKey !== autoKey) {
          window.__evaLastAutoPendKey = autoKey;
          setTimeout(() => { if (activeDrawer !== 'integrations' && activeDrawer !== 'wizard') openDrawer('integrations', null, pendAuto.service_kind || 'auto'); }, 40);
        }
      }
      const hw = stage.hardware || {};
      const sh = stage.channels?.smart_home || {};
      const tg = stage.channels?.telegram || {};
      const ownerMember = (hh.members || []).find(m => m.role === 'gezinshoofd') || {};

      $('drawer-title').textContent = `🪄 Kennismaking · Stap ${wizardStep} van 6`;
      $('wiz-hud-label').textContent = stage.wizard_completed ? 'Wizard' : `Kennismaking (${wizardStep}/6)`;

      const fullLabels = ['1. Brein', '2. Jij', '3. Stem', '4. Sfeer', '5. Modules & Huis', '6. Klaar'];
      const labels = window.innerWidth <= 560
        ? fullLabels.map((lbl, idx) => (idx === 4 ? '5. Huis' : lbl))
        : fullLabels;
      const stepperHtml = `<div class="wiz-steps">${labels.map((lbl, idx) => {
        const s = idx + 1;
        const cls = s === wizardStep ? 'active' : (s < wizardStep ? 'done' : '');
        return `<button type="button" class="wiz-step-pill ${cls}" data-go-step="${s}">${lbl}</button>`;
      }).join('')}</div>`;

      let contentHtml = '';

      if (wizardStep === 1) {
        const codexOk = stage.model?.codex?.logged_in;
        const apiConns = stage.model?.configured_api_connections || [];
        const readyApi = apiConns.find(c => c.check_state === 'ready');
        const curLang = (hh.language || 'nl-NL');
        const langOpts = (hh.supported_languages && hh.supported_languages.length) ? hh.supported_languages : [
          { code: 'nl-NL', label: 'Nederlands (Nederland)' }, { code: 'en-US', label: 'English (United States)' },
          { code: 'en-GB', label: 'English (United Kingdom)' }, { code: 'de-DE', label: 'Deutsch (Deutschland)' },
          { code: 'fr-FR', label: 'Français (France)' }, { code: 'es-ES', label: 'Español (España)' }
        ];
        contentHtml = `
          <div class="card-sec" style="margin-bottom:10px;">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
              <strong>🌍 Language / Taal</strong><span id="wiz-lang-status" style="font-size:0.78rem; color:#7dd3fc;">${escapeHtml(curLang)}</span>
            </div>
            <p style="margin:6px 0 8px; font-size:0.8rem; color:var(--muted); line-height:1.4;">Choose the language Eva speaks and listens in / Kies de taal waarin Eva spreekt en luistert.</p>
            <select id="wiz-lang-step1" style="width:100%;">${langOpts.map(l => `<option value="${escapeHtml(l.code)}" ${l.code === curLang ? 'selected' : ''}>${escapeHtml(l.label)}</option>`).join('')}</select>
          </div>
          <div class="card-sec">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
              <strong>🧠 Stap 1 — Eva's AI-Brein</strong>
              ${stage.ai_ready ? '<span class="badge-ok">✓ Verbonden</span>' : '<span style="color:var(--gold); font-size:0.8rem;">Nog koppelen</span>'}
            </div>
            <p style="margin:0 0 12px; font-size:0.84rem; color:var(--muted); line-height:1.45;">
              ${codexOk
                ? 'Je ChatGPT/Codex-account is al actief gekoppeld! Je kunt direct door naar Stap 2, of hieronder een ander model kiezen.'
                : (readyApi
                    ? `Verbonden via ${escapeHtml(readyApi.label)} (${escapeHtml(readyApi.model)}).`
                    : 'Koppel Eva met één klik aan je ChatGPT-account, of kies een van de 14 andere cloud-/lokale modellen.')}
            </p>
            <button type="button" class="btn-ghost" id="wiz-codex-btn" style="width:100%; margin-bottom:8px;">
              ⚡ ${codexOk ? 'ChatGPT-sessie gecontroleerd (opnieuw koppelen)' : 'Koppel met ChatGPT (1-klik inlogcode)'}
            </button>
            <div id="wiz-codex-box" hidden style="padding:10px; border-radius:12px; background:rgba(8,47,73,0.5); margin-bottom:8px;">
              <div style="font-size:0.8rem;">Code: <strong id="wiz-codex-code" style="font-size:1.1rem; color:#7dd3fc;">…</strong></div>
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-top:6px;">
                <a id="wiz-codex-url" href="https://auth.openai.com/codex/device" target="_blank" rel="noopener" style="color:#38bdf8; font-size:0.82rem; font-weight:600;">1. Open OpenAI inlogpagina ↗</a>
                <button type="button" class="btn-ghost" id="wiz-codex-check-now" style="padding:5px 10px; font-size:0.77rem;">🔄 Ik heb ingelogd → Ga door</button>
              </div>
              <div id="wiz-codex-status" style="font-size:0.77rem; color:#bae6fd; margin-top:6px;">Wachten tot je de code bevestigt in het OpenAI-tabblad…</div>
            </div>
            <details style="margin-top:6px;">
              <summary style="font-size:0.81rem; color:var(--muted); cursor:pointer;">Of kies Claude, Gemini, OpenRouter of lokaal model (Ollama)…</summary>
              <div style="margin-top:10px;">
                <div class="field"><label>Aanbieder</label><select id="wiz-api-preset"></select></div>
                <div class="field"><label>Model</label><input id="wiz-api-model" type="text" /></div>
                <div class="field" id="wiz-api-key-wrap"><label>API-sleutel</label><input id="wiz-api-key" type="password" placeholder="Plak API-sleutel…" /></div>
                <div class="field"><label>Endpoint</label><input id="wiz-api-ep" type="text" /></div>
                <button type="button" class="btn-ghost" id="wiz-api-save" style="width:100%;">Test &amp; Bewaar API-model</button>
                <div id="wiz-api-msg" style="font-size:0.8rem; margin-top:6px;"></div>
              </div>
            </details>
          </div>
          <div class="wiz-nav">
            <span></span>
            <button type="button" class="btn-primary" id="wiz-next" style="width:auto; padding:11px 20px;" ${!stage.ai_ready ? 'disabled' : ''}>
              Volgende: Wie ben jij? →
            </button>
          </div>
        `;
      } else if (wizardStep === 2) {
        const famVal = (hh.family_members || []).length ? hh.family_members.join(', ') : 'Lola';
        const detHw = hw.detected || {};
        contentHtml = `
          <div class="card-sec">
            <strong style="display:block; margin-bottom:6px;">👋 Stap 2 — Wie ben jij &amp; wie wonen hier?</strong>
            <p style="margin:0 0 12px; font-size:0.82rem; color:var(--muted); line-height:1.45;">
              Zo weet Eva precies wie het gezinshoofd is, wie bij het kerngezin hoort (zodat hun privézaken beschermd zijn tegenover gasten) en op welke pc ze draait.
            </p>
            <div class="field">
              <label>Jouw voornaam (gezinshoofd)</label>
              <input id="wiz-owner" type="text" value="${escapeHtml(hh.owner_name || 'Jaap')}" />
            </div>
            <div class="field">
              <label>Gezinsleden in huis (komma-gescheiden, bijv. Lola)</label>
              <input id="wiz-family" type="text" value="${escapeHtml(famVal)}" placeholder="Bijv. Lola" />
            </div>
            <div class="field">
              <label>Hoe wil je mij noemen?</label>
              <input id="wiz-eva-name" type="text" value="${escapeHtml(eva.display_name || 'Eva')}" />
            </div>
            <div class="field">
              <label>🌍 Taal / Language</label>
              <select id="wiz-lang">${((hh.supported_languages && hh.supported_languages.length) ? hh.supported_languages : [{ code: 'nl-NL', label: 'Nederlands (Nederland)' }, { code: 'en-US', label: 'English (United States)' }, { code: 'en-GB', label: 'English (United Kingdom)' }, { code: 'de-DE', label: 'Deutsch (Deutschland)' }, { code: 'fr-FR', label: 'Français (France)' }, { code: 'es-ES', label: 'Español (España)' }]).map(l => `<option value="${escapeHtml(l.code)}" ${l.code === (hh.language || 'nl-NL') ? 'selected' : ''}>${escapeHtml(l.label)}</option>`).join('')}</select>
            </div>
            <div class="field">
              <label>Gedetecteerde machine (${escapeHtml(detHw.cpu_count || '?')} CPU-cores · ${escapeHtml(detHw.ram_gib || '?')} GB RAM)</label>
              <select id="wiz-tier">
                ${(hw.tiers || []).map(t => `<option value="${escapeHtml(t.tier_id)}" ${t.tier_id === hw.tier ? 'selected' : ''}>${escapeHtml(t.label)} — ${escapeHtml(t.summary)}</option>`).join('')}
              </select>
            </div>
          </div>
          <div class="wiz-nav">
            <button type="button" class="btn-ghost" data-go-step="1">← Terug</button>
            <button type="button" class="btn-primary" id="wiz-save-step2" style="width:auto; padding:11px 20px;">
              Bewaar &amp; Stemherkenning →
            </button>
          </div>
        `;
      } else if (wizardStep === 3) {
        const enrolled = !!ownerMember.voice_enrolled;
        contentHtml = `
          ${buildRealtimeVoiceEngineCardHtml()}
          <div class="card-sec">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <strong>🎙️ Jouw Lokale 64-D Stemafdruk (${escapeHtml(hh.owner_name || 'Jaap')})</strong>
              ${enrolled ? '<span class="badge-ok">✓ Stem bekend</span>' : '<span style="font-size:0.78rem; color:var(--gold);">Nog opnemen</span>'}
            </div>
            <p style="margin:0 0 10px; font-size:0.8rem; color:var(--muted); line-height:1.45;">
              Tijdens het doorlopende live gesprek herkent Eva jouw stem 100% lokaal op deze pc. Hoort ze een vreemde stem in de kamer, dan springt automatisch het Privéschild aan!
            </p>
            <div style="padding:10px; border-radius:12px; background:rgba(8,47,73,0.45); border:1px solid rgba(56,189,248,0.35); margin-bottom:9px;">
              <div style="font-size:0.79rem; color:#bae6fd; margin-bottom:7px;">
                Zeg rustig hardop: <em>"Hoi ${escapeHtml(eva.display_name || 'Eva')}, ik ben ${escapeHtml(hh.owner_name || 'Jaap')} en ik woon hier thuis."</em>
              </div>
              <button type="button" class="btn-primary" id="btn-wiz-enroll">
                🎙️ ${enrolled ? 'Stemafdruk opnieuw opnemen (3,5 sec)' : 'Neem nu mijn stemafdruk op (3,5 sec)'}
              </button>
            </div>
            <button type="button" class="btn-ghost" id="btn-wiz-voicetest" style="width:100%;" ${!enrolled ? 'disabled' : ''}>
              🔍 Test nu live of Eva mijn stem herkent (2,5 sec)
            </button>
            <div id="wiz-voice-msg" style="margin-top:8px; font-size:0.83rem; line-height:1.45;"></div>
          </div>
          <div class="wiz-nav">
            <button type="button" class="btn-ghost" data-go-step="2">← Terug</button>
            <button type="button" class="btn-primary" data-go-step="4" style="width:auto; padding:11px 20px;">
              Volgende: Karakter &amp; Regels →
            </button>
          </div>
        `;
      } else if (wizardStep === 4) {
        contentHtml = `
          ${buildCharacterStudioHtml(eva, hh, { stepTitle: '✨ Stap 4 — Vorm Eva’s Karakter, Toon & Huisafspraken' })}
          <div class="wiz-nav">
            <button type="button" class="btn-ghost" data-go-step="3">← Terug</button>
            <button type="button" class="btn-primary" data-go-step="5" style="width:auto; padding:11px 20px;">
              Volgende: Modules &amp; Huis →
            </button>
          </div>
        `;
      } else if (wizardStep === 5) {
        contentHtml = `
          ${buildEvaModulesCardHtml()}
          ${buildUniversalIntegrationsHtml()}

          <div class="card-sec">
            <strong style="display:block; margin-bottom:4px;">💌 Persoonlijke 1-Scan Welkomstkaart voor Lola</strong>
            <div style="font-size:0.79rem; color:var(--muted); margin-bottom:8px;">
              Laat Lola deze QR met haar telefoon scannen: 3D Eva begroet haar bij naam, leert Lola's eigen stem &amp; wensen en opent haar Eva Pocket!
            </div>
            <div style="display:flex; gap:6px;">
              <input id="wiz-wlk-name" type="text" value="Lola" style="flex:1; padding:8px 10px; border-radius:10px; background:rgba(2,6,23,0.78); border:1px solid var(--border); color:#fff;" />
              <button type="button" class="btn-ghost" id="btn-wiz-lola-qr">Maak QR</button>
            </div>
            <div id="wiz-lola-qr-out"></div>
          </div>

          <div class="card-sec">
            <strong style="display:block; margin-bottom:6px;">📱 Jouw eigen Telefoon &amp; Telegram</strong>
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
              <button type="button" class="btn-ghost" id="btn-wiz-owner-qr" style="flex:1;">📱 Mijn Eva Pocket QR</button>
            </div>
            <div id="wiz-owner-qr-out"></div>
            <details style="margin-top:10px;">
              <summary style="font-size:0.8rem; color:var(--muted); cursor:pointer;">✈️ Optioneel: Telegram koppelen zonder gebruikers-ID ${tg.contacts?.length ? '(✓ gekoppeld)' : ''}</summary>
              <div style="margin-top:8px;">
                <div class="field">
                  <label>@BotFather token ${tg.token_saved ? '(al opgeslagen)' : ''}</label>
                  <input id="wiz-tg-tok" type="password" placeholder="Plak BotFather token…" />
                </div>
                <button type="button" class="btn-ghost" id="btn-wiz-tg-qr" style="width:100%;">Genereer Telegram Start-QR</button>
                <div id="wiz-tg-out"></div>
              </div>
            </details>
          </div>

          <div class="wiz-nav">
            <button type="button" class="btn-ghost" data-go-step="4">← Terug</button>
            <button type="button" class="btn-primary" data-go-step="6" style="width:auto; padding:11px 20px;">
              Volgende: Overzicht →
            </button>
          </div>
        `;
      } else {
        const haAuthBad = sh.health_status === 'auth_invalid';
        const haOk = !!(sh.enabled && sh.secret_present && !haAuthBad);
        const modItems = stage.modules?.items || [];
        const activeModCount = modItems.filter(m => m.enabled).length;
        const hv = stage.modules?.ha_voice || {};
        const hvOk = !!(hv.enabled && (hv.ha_auto_configured || hv.policy_active));
        const ruleCnt = (hh.custom_rules || []).length;
        contentHtml = `
          <div class="card-sec">
            <strong style="display:block; font-size:0.98rem; margin-bottom:10px;">🚀 Stap 6 — Klaar voor Levend Contact!</strong>
            <div class="list-item"><span>🧠 AI-Brein</span><strong style="color:#6ee7b7;">${stage.ai_ready ? 'Actief' : 'Nog koppelen'}</strong></div>
            <div class="list-item"><span>👨‍👩‍👧 Gezin</span><strong>${escapeHtml(hh.owner_name || 'Jaap')}${(hh.family_members || []).length ? ' &amp; ' + escapeHtml(hh.family_members.join(', ')) : ''}</strong></div>
            <div class="list-item"><span>🎙️ Jouw stemherkenning</span><strong style="color:${ownerMember.voice_enrolled ? '#6ee7b7' : '#f59e0b'};">${ownerMember.voice_enrolled ? '✓ Ingeleerd (lokaal)' : 'Nog niet opgenomen'}</strong></div>
            <div class="list-item"><span>✨ Karakter &amp; Regels</span><strong>${escapeHtml(eva.display_name || 'Eva')} (${ruleCnt} ${ruleCnt === 1 ? 'afspraak' : 'afspraken'})</strong></div>
            <div class="list-item"><span>🧩 Actieve Modules</span><strong style="color:#6ee7b7;">${activeModCount} van ${modItems.length || 6} ingeschakeld</strong></div>
            <div class="list-item"><span>🏡 Home Assistant</span><strong style="color:${haAuthBad ? '#f59e0b' : (haOk ? '#6ee7b7' : '#94a3b8')};">${haAuthBad ? '⚠️ Sleutel verlopen (HTTP 401)' : (haOk ? '✓ Actief verbonden' : 'Optioneel')}</strong></div>
            <div class="list-item"><span>🔊 Hey Eva Huiskamerspeakers</span><strong style="color:${hvOk ? '#6ee7b7' : '#94a3b8'};">${hv.ha_auto_configured ? '✓ Gekoppeld in Home Assistant' : (hv.enabled ? '✓ Spraakmodule aan' : 'Optioneel')}</strong></div>
            <p style="font-size:0.81rem; color:var(--muted); line-height:1.45; margin:10px 0 0;">
              Je kunt deze wizard op elk moment weer openen via <strong>🎛️ Regie → Setup-Wizard</strong> rechtsboven, of gewoon hardop tegen Eva zeggen wat je wilt aanpassen.
            </p>
          </div>
          <div class="wiz-nav">
            <button type="button" class="btn-ghost" data-go-step="5">← Terug</button>
            <button type="button" class="btn-primary" id="btn-wiz-finish" style="width:auto; padding:12px 22px;">
              ✨ Start Levend Contact met ${escapeHtml(eva.display_name || 'Eva')}!
            </button>
          </div>
        `;
      }

      body.innerHTML = stepperHtml + contentHtml;

      body.querySelectorAll('[data-go-step]').forEach(b => {
        b.onclick = () => {
          userUnlockedAudio = true;
          const nextStep = Number(b.dataset.goStep);
          const goingForward = nextStep > wizardStep;
          wizardStep = nextStep;
          renderWizardStep();
          if (goingForward) {
            if (wizardStep === 3) {
              speakDutch('Laten we nu in stap 3 kort je stem opnemen zodat ik je op gehoor herken.');
              prefetchSpeech('Klik hier in stap 4 gerust op een sfeerbol om mijn karakter te proeven, of voeg een huisafspraak toe.');
            } else if (wizardStep === 4) {
              speakDutch('Klik hier in stap 4 gerust op een sfeerbol om mijn karakter te proeven, of voeg een huisafspraak toe.');
              prefetchSpeech('In stap 5 kunnen we Home Assistant en je telefoon koppelen. Klik gerust op Tokenhulp als ik je stap voor stap moet laten zien hoe je een Home Assistant token maakt!');
            } else if (wizardStep === 5) {
              speakDutch('In stap 5 kunnen we Home Assistant en je telefoon koppelen. Klik gerust op Tokenhulp als ik je stap voor stap moet laten zien hoe je een Home Assistant token maakt!');
            }
          }
        };
      });

      // Step-specific handlers
      if (wizardStep === 1) {
        const langSel1 = $('wiz-lang-step1');
        if (langSel1) {
          langSel1.onchange = async () => {
            const chosen = langSel1.value || 'nl-NL';
            if ($('wiz-lang-status')) $('wiz-lang-status').textContent = '…';
            try {
              const lr = await fetch('/internal/v1/appliance/language', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ language: chosen })
              });
              if (lr.ok) {
                const ld = await lr.json().catch(() => ({}));
                if (!stage.household) stage.household = {};
                stage.household.language = ld.language || chosen;
                document.documentElement.lang = (ld.short_code || chosen.split('-')[0] || 'nl');
                if ($('wiz-lang-status')) $('wiz-lang-status').textContent = `✓ ${ld.language || chosen}`;
                if (ld.primer_assistant) speakDutch(ld.primer_assistant);
              }
            } catch (_e) {
              if ($('wiz-lang-status')) $('wiz-lang-status').textContent = chosen;
            }
          };
        }
        const sel = $('wiz-api-preset');
        const presets = stage.model?.api_presets || [];
        presets.forEach((p, idx) => {
          const o = document.createElement('option');
          o.value = idx; o.textContent = p.label;
          sel.appendChild(o);
        });
        const syncP = () => {
          const p = presets[Number(sel.value) || 0];
          if (!p) return;
          $('wiz-api-model').value = p.default_model || '';
          $('wiz-api-ep').value = p.default_endpoint || '';
          $('wiz-api-key-wrap').style.display = p.requires_api_key ? 'block' : 'none';
        };
        sel.onchange = syncP;
        syncP();

        const completeStep1AndAdvance = () => {
          clearInterval(codexPollTimer);
          stage.ai_ready = true;
          if (stage.model?.codex) stage.model.codex.logged_in = true;
          if ($('wiz-next')) $('wiz-next').disabled = false;
          runBackgroundApply('⚙️ ChatGPT gekoppeld! Eva start op de achtergrond haar kern & geheugen op (~20-30 sec) — je kunt hieronder alvast gewoon verder met Stap 2!');
          wizardStep = 2;
          renderWizardStep();
          speakDutch('Gelukt, mijn brein is gekoppeld! Vul hier bij stap 2 even je voornaam en je gezinsleden in, terwijl ik op de achtergrond mijn geheugen opstart.');
          prefetchSpeech('Laten we nu in stap 3 kort je stem opnemen zodat ik je op gehoor herken.');
        };

        const checkCodexOnce = async () => {
          try {
            const pr = await fetch('/internal/v1/appliance/model/codex/status');
            const pd = await pr.json();
            if (pd.user_code && $('wiz-codex-code')) $('wiz-codex-code').textContent = pd.user_code;
            if (pd.logged_in) {
              completeStep1AndAdvance();
              return true;
            }
          } catch (_e) {}
          return false;
        };

        if ($('wiz-codex-check-now')) {
          $('wiz-codex-check-now').onclick = async () => {
            userUnlockedAudio = true;
            const ok = await checkCodexOnce();
            if (!ok && $('wiz-codex-status')) {
              $('wiz-codex-status').textContent = 'Nog niet bevestigd door OpenAI — rond het inloggen af in het geopende tabblad.';
            }
          };
        }

        $('wiz-codex-btn').onclick = async () => {
          userUnlockedAudio = true;
          const r = await fetch('/internal/v1/appliance/model/codex/start', { method: 'POST' });
          const d = await r.json();
          if (d.logged_in) {
            completeStep1AndAdvance();
            return;
          }
          $('wiz-codex-box').hidden = false;
          $('wiz-codex-code').textContent = d.user_code || '…';
          if (d.verification_url) $('wiz-codex-url').href = d.verification_url;
          clearInterval(codexPollTimer);
          codexPollTimer = setInterval(checkCodexOnce, 1800);
        };

        $('wiz-api-save').onclick = async () => {
          userUnlockedAudio = true;
          const p = presets[Number(sel.value) || 0] || {};
          $('wiz-api-save').disabled = true;
          try {
            const r = await fetch('/internal/v1/appliance/model/api', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                kind: p.kind || 'openai_compatible',
                label: p.label || 'AI',
                model: $('wiz-api-model').value,
                endpoint: $('wiz-api-ep').value,
                api_key: $('wiz-api-key').value
              })
            });
            const d = await r.json();
            if (!r.ok) { $('wiz-api-msg').textContent = d.detail || 'Fout'; return; }
            completeStep1AndAdvance();
          } finally {
            if ($('wiz-api-save')) $('wiz-api-save').disabled = false;
          }
        };

        if ($('wiz-next')) {
          $('wiz-next').onclick = () => {
            userUnlockedAudio = true;
            wizardStep = 2;
            renderWizardStep();
            speakDutch('Vul hier bij stap 2 even je voornaam en je gezinsleden in.');
          };
        }
      }

      if (wizardStep === 2) {
        $('wiz-save-step2').onclick = async () => {
          userUnlockedAudio = true;
          const btn = $('wiz-save-step2');
          btn.disabled = true;
          try {
            const ownerNm = $('wiz-owner').value.trim() || 'Jaap';
            const famNm = $('wiz-family').value.trim();
            const evaNm = $('wiz-eva-name').value.trim() || 'Eva';
            const langVal = ($('wiz-lang') && $('wiz-lang').value) || (stage.household && stage.household.language) || 'nl-NL';
            const tierVal = $('wiz-tier').value;
            const r1 = await fetch('/internal/v1/appliance/profile', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                owner_name: ownerNm,
                family_members: famNm,
                installation_name: `Eva bij ${ownerNm}`,
                language: langVal,
                tier: tierVal
              })
            });
            if (!r1.ok) return;
            if (evaNm !== (stage.eva?.display_name || 'Eva')) {
              await fetch('/internal/v1/appliance/character', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ preset_id: stage.eva?.preset_id || 'warm_huisgenoot', display_name: evaNm })
              });
            }
            await refreshStage();
            wizardStep = 3;
            renderWizardStep();
            speakDutch(`Aangenaam ${ownerNm}${famNm ? ' en leuk dat ' + famNm + ' er ook bij hoort' : ''}! Laten we nu in stap 3 kort je stem opnemen zodat ik je op gehoor herken.`);
          } finally {
            btn.disabled = false;
          }
        };
      }

      if (wizardStep === 3) {
        wireRealtimeVoiceEngineHandlers(() => renderWizardStep());
        $('btn-wiz-enroll').onclick = async () => {
          userUnlockedAudio = true;
          stopSpeaking();
          const btn = $('btn-wiz-enroll');
          const msg = $('wiz-voice-msg');
          btn.disabled = true;
          btn.textContent = '🔴 Spreek nu 3,5 seconden rustig in…';
          msg.style.color = '#bae6fd';
          msg.textContent = 'Luisteren naar jouw stemklank…';
          try {
            const pcmB64 = await captureFixedPcm16B64(3500);
            const r = await fetch('/internal/v1/appliance/living/voice-enroll', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ audio_pcm_b64: pcmB64 })
            });
            const d = await r.json();
            if (!r.ok) {
              msg.style.color = '#fb7185';
              msg.textContent = d.detail || 'Opname mislukt.';
              return;
            }
            if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
            renderWizardStep();
            $('wiz-voice-msg').style.color = '#6ee7b7';
            $('wiz-voice-msg').innerHTML = `✅ <strong>Stemafdruk van ${escapeHtml(d.enrollment?.display_name || hh.owner_name)} opgeslagen!</strong> Klik nu op <em>Test nu live</em> hierboven om het zelf te zien.`;
            speakDutch(`Top ${hh.owner_name || ''}, ik heb je stemgeluid lokaal opgeslagen! Klik gerust op de testknop om te zien hoe ik je herken.`);
          } catch (_e) {
            msg.style.color = '#fb7185';
            msg.textContent = 'Geef je browser toestemming voor de microfoon.';
          } finally {
            btn.disabled = false;
          }
        };

        $('btn-wiz-voicetest').onclick = async () => {
          userUnlockedAudio = true;
          stopSpeaking();
          const btn = $('btn-wiz-voicetest');
          const msg = $('wiz-voice-msg');
          btn.disabled = true;
          btn.textContent = '🔴 Zeg nu kort iets om te testen (2,5 sec)…';
          try {
            const pcmB64 = await captureFixedPcm16B64(2600);
            const r = await fetch('/internal/v1/appliance/living/voice-check', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ audio_pcm_b64: pcmB64 })
            });
            const d = await r.json();
            if (!r.ok) {
              msg.style.color = '#fb7185';
              msg.textContent = d.detail || 'Test mislukt.';
              return;
            }
            const m = d.match || {};
            if (m.status === 'household_voice_candidate') {
              msg.style.color = '#6ee7b7';
              msg.innerHTML = `🎯 <strong>Herkend als ${escapeHtml(m.display_name)}!</strong> (Stem-overeenkomst: <strong>${m.similarity_pct}%</strong>)`;
              speakDutch(`Ik hoor meteen dat jij het bent, ${m.display_name}!`);
            } else {
              msg.style.color = '#f59e0b';
              msg.innerHTML = `🛡️ <strong>Niet herkend als ingeleerd gezinslid</strong> — als dit een bezoeker is, springt automatisch het Privéschild aan. (Tip: spreek eventueel nog één keer duidelijk 3,5 sec in om je profiel te versterken.)`;
            }
          } finally {
            btn.disabled = false;
            btn.textContent = '🔍 Test nu live of Eva mijn stem herkent (2,5 sec)';
          }
        };
      }

      if (wizardStep === 4) {
        wireCharacterStudioHandlers(() => renderWizardStep());
      }

      if (wizardStep === 5) {
        wireUniversalIntegrationsHandlers(() => renderWizardStep());
        $('btn-wiz-lola-qr').onclick = async () => {
          const nm = $('wiz-wlk-name').value.trim() || 'Lola';
          const r = await fetch('/internal/v1/appliance/living/member-welcome', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ member_name: nm, role: 'gezin' })
          });
          const d = await r.json();
          if (r.ok) {
            $('wiz-lola-qr-out').innerHTML = `<div class="qr-box">${d.qr_svg}<div style="font-weight:700; margin-top:6px;">Scan met camera van ${escapeHtml(d.member_name)}</div>${d.short_code ? `<div style="margin-top:5px; padding:5px 8px; border-radius:8px; background:#e0f2fe; color:#0c4a6e; font-size:0.76rem; font-weight:700;">📺 Zonder camera? Open <code>/koppel</code> en typ: <span style="letter-spacing:0.06em;">${escapeHtml(d.short_code)}</span></div>` : ''}<div style="font-size:0.72rem; word-break:break-all; color:#475569; margin-top:4px;">${escapeHtml(d.url)}</div></div>`;
          }
        };
        $('btn-wiz-owner-qr').onclick = async () => {
          const r = await fetch('/internal/v1/appliance/contact/device', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode: 'owner_pocket', label: `${hh.owner_name || 'Jaap'} Telefoon (Eva Pocket)` })
          });
          const d = await r.json();
          if (r.ok) {
            $('wiz-owner-qr-out').innerHTML = `<div class="qr-box">${d.qr_svg}<div style="font-weight:700; margin-top:6px;">Jouw Eva Pocket (3D Live Spraak)</div>${d.short_code ? `<div style="margin-top:5px; padding:5px 8px; border-radius:8px; background:#e0f2fe; color:#0c4a6e; font-size:0.76rem; font-weight:700;">📺 Zonder camera? Open <code>/koppel</code> en typ: <span style="letter-spacing:0.06em;">${escapeHtml(d.short_code)}</span></div>` : ''}<div style="font-size:0.72rem; word-break:break-all; color:#475569; margin-top:4px;">${escapeHtml(d.url || '')}</div></div>`;
          }
        };
        $('btn-wiz-tg-qr').onclick = async () => {
          const r = await fetch('/internal/v1/appliance/contact/telegram/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ bot_token: $('wiz-tg-tok').value.trim(), role: 'owner', person_name: hh.owner_name || 'Jaap' })
          });
          const d = await r.json();
          if (!r.ok) {
            $('wiz-tg-out').innerHTML = `<div style="color:#fb7185; font-size:0.8rem; margin-top:6px;">${escapeHtml(d.detail || 'Fout')}</div>`;
            return;
          }
          $('wiz-tg-out').innerHTML = `<div class="qr-box">${d.qr_svg}<div style="font-weight:700; margin-top:6px;">Scan &amp; tik Start in @${escapeHtml(d.bot_username)}</div></div>`;
          clearInterval(tgPollTimer);
          tgPollTimer = setInterval(async () => {
            const st = await (await fetch('/internal/v1/appliance/contact/telegram/status')).json();
            if (st.status === 'linked') {
              clearInterval(tgPollTimer);
              $('wiz-tg-out').innerHTML = '<div style="color:#6ee7b7; margin-top:8px; font-weight:700;">✓ Telegram gekoppeld!</div>';
              refreshStage();
            }
          }, 2200);
        };
      }

      if (wizardStep === 6) {
        $('btn-wiz-finish').onclick = async () => {
          userUnlockedAudio = true;
          const btn = $('btn-wiz-finish');
          btn.disabled = true;
          btn.textContent = 'Activeren…';
          const r = await fetch('/internal/v1/appliance/living/wizard-state', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ completed: true })
          });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage);
          closeDrawer();
          waveUntil = performance.now() + 2600;
          await speakDutch(`Helemaal klaar, ${stage.household?.owner_name || 'Jaap'}! Alles staat ingesteld. Vraag me gerust wat er in huis speelt of zeg wat je wilt regelen.`);
        };
      }
    }

    let draftCharAxes = null;
    function computeClientPreviewExamples(ownerName, axes) {
      const ow = ownerName || 'huisgenoot';
      const hm = axes.humour_style || 'subtiel_warm';
      const br = axes.brevity || 'vlot_natuurlijk';
      const op = axes.opinion || 'meedenkend';
      let morning = `Goedemorgen ${ow}! Het is fris buiten, maar binnen staat de verwarming al lekker aan en je ochtend is nog rustig.`;
      let evening = 'Zal ik wat makkelijks meedenken voor het eten vanavond? We hebben nog genoeg in huis voor een snelle maaltijd.';
      if (hm === 'droog_gevat') {
        morning = `Goedemorgen ${ow}. Buiten 7 graden en motregen — ik heb de woonkamer alvast op 20 graden gezet, scheelt weer een ochtendhumeur.`;
        evening = 'Het is al half zeven; als we nu nog een uur gaan koken eten we om acht uur. Zal ik iets snels van 15 minuten op het Gezinsbord zetten?';
      } else if (hm === 'speels_plagerig') {
        morning = `Hé ${ow}, wakker! Koffietijd lijkt me geen overbodige luxe vandaag; buiten miezert het toch, binnen is het lekker warm.`;
        evening = 'Weer de eeuwige "wat eten we"-vraag? Ik zeg: snelle pasta, klaar in een kwartier en niemand die klaagt.';
      }
      let task = 'Is geregeld hoor! De lampen beneden zijn gedimd en alles staat netjes op de avondstand.';
      if (br === 'kort_krachtig') {
        task = 'Geregeld: tuinverlichting staat uit en het nachtslot zit erop.';
      } else if (op === 'eigenwijs_eerlijk') {
        task = 'Ik heb de lampen gedimd, maar de verwarming op 23 graden zetten vlak voor het slapengaan lijkt me zonde — ik heb hem op 19,5 gezet.';
      }
      return [
        { scene: '☕ Ochtend in de keuken', eva: morning },
        { scene: '🍝 Drukke avond', eva: evening },
        { scene: '🏡 Slimme klus in huis', eva: task }
      ];
    }

    function buildCharacterStudioHtml(eva, hh, { stepTitle = '✨ Karakter, Spreekstijl & Huisafspraken', showExistingRules = false } = {}) {
      const savedAxes = eva.personality_axes || {};
      const axes = draftCharAxes || {
        energy: savedAxes.energy || 'gebalanceerd',
        humour_style: savedAxes.humour_style || 'subtiel_warm',
        brevity: savedAxes.brevity || 'vlot_natuurlijk',
        opinion: savedAxes.opinion || 'meedenkend',
        proactivity: savedAxes.proactivity || eva.proactivity || 'balanced'
      };
      const spheresHtml = (eva.presets || []).map(p => `
        <button type="button" class="sphere-btn ${p.preset_id === eva.preset_id ? 'selected' : ''}" data-preset="${escapeHtml(p.preset_id)}">
          <span class="sphere-dot" style="background:${escapeHtml(p.color)}; color:${escapeHtml(p.color)};"></span>
          <span class="sphere-title">${escapeHtml(p.orb || p.label)}</span>
          <span class="sphere-sub">${escapeHtml(p.tagline)}</span>
        </button>
      `).join('');

      const axisGroups = [
        {
          key: 'energy',
          label: '1. Karakter & energie',
          opts: [
            ['rustig', '🌿 Rustig & nuchter'],
            ['gebalanceerd', '✨ Warm & gebalanceerd'],
            ['levendig', '⚡ Levendig & gevat']
          ]
        },
        {
          key: 'humour_style',
          label: '2. Humor & toon',
          opts: [
            ['subtiel_warm', '😊 Subtiel & warm'],
            ['droog_gevat', '😏 Droogkomisch & scherp'],
            ['speels_plagerig', '😉 Speels & plagerig']
          ]
        },
        {
          key: 'brevity',
          label: '3. Spreekritme & lengte',
          opts: [
            ['kort_krachtig', '🎯 Kort & krachtig'],
            ['vlot_natuurlijk', '💬 Vlot & natuurlijk'],
            ['warm_verhalend', '📖 Warm & verhalend']
          ]
        },
        {
          key: 'opinion',
          label: '4. Eigen mening & tegenspraak',
          opts: [
            ['volgend', '🤝 Volgend'],
            ['meedenkend', '💡 Actief meedenkend'],
            ['eigenwijs_eerlijk', '🧭 Eigen mening & tegengas']
          ]
        },
        {
          key: 'proactivity',
          label: '5. Initiatief in huis',
          opts: [
            ['quiet', '🤫 Alleen op verzoek'],
            ['balanced', '🏡 Passend attent'],
            ['proactive', '🚀 Proactief & prikkelend']
          ]
        }
      ];

      const axesHtml = axisGroups.map(g => `
        <div style="margin-bottom:9px;">
          <div style="font-size:0.76rem; font-weight:700; color:#cbd5e1; margin-bottom:4px;">${escapeHtml(g.label)}</div>
          <div style="display:flex; gap:5px; flex-wrap:wrap;">
            ${g.opts.map(([val, lbl]) => {
              const sel = axes[g.key] === val;
              return `<button type="button" class="chip" data-char-axis="${escapeHtml(g.key)}" data-char-val="${escapeHtml(val)}" style="padding:5px 9px; font-size:0.74rem; ${sel ? 'border-color:#38bdf8;background:rgba(14,65,102,0.88);color:#fff;font-weight:700;' : ''}">${escapeHtml(lbl)}</button>`;
            }).join('')}
          </div>
        </div>
      `).join('');

      const previews = computeClientPreviewExamples(hh.owner_name || '', axes);
      const previewsHtml = previews.map(p => `
        <div style="padding:7px 9px; border-radius:9px; background:rgba(2,6,23,0.58); border:1px solid rgba(56,189,248,0.22); margin-bottom:5px;">
          <div style="font-size:0.7rem; font-weight:700; color:#7dd3fc; margin-bottom:2px;">${escapeHtml(p.scene)}</div>
          <div style="font-size:0.78rem; color:#f1f5f9; line-height:1.4;">“${escapeHtml(p.eva)}”</div>
        </div>
      `).join('');

      const rules = hh.custom_rules || [];
      const quickRules = [
        'Na 21:00 uur alleen storen als het echt dringend is',
        'Geen keuzemenu’s of tegenvragen: hak zelf de beste knoop door',
        'Bij een geslaagd simpel aan/uit-commando hoef je niets terug te zeggen'
      ];
      const existingRulesListHtml = showExistingRules
        ? (rules.length
            ? `<div style="margin-bottom:10px; display:flex; flex-direction:column; gap:5px;">
                 ${rules.map((r, i) => `<div class="list-item" style="padding:7px 10px;"><span style="font-size:0.8rem;">${escapeHtml(r)}</span><button type="button" class="btn-ghost" data-del-rule="${i}" style="width:auto; padding:3px 8px;">✕</button></div>`).join('')}
               </div>`
            : `<div style="font-size:0.78rem; color:var(--muted); margin-bottom:8px;">Nog geen extra huisafspraken ingesteld.</div>`)
        : '';

      return `
        <div class="card-sec" style="border-color:rgba(56,189,248,0.42);">
          <strong style="display:block; font-size:0.92rem; margin-bottom:4px;">${escapeHtml(stepTitle)}</strong>
          <div style="font-size:0.77rem; color:var(--muted); margin-bottom:8px;">Kies een basissfeer en verfijn hieronder precies hoe ${escapeHtml(eva.display_name || 'Eva')} praat, meedenkt en grappen maakt:</div>
          <div class="spheres-grid">${spheresHtml}</div>
          <div style="margin-top:8px;">${axesHtml}</div>
          <div style="display:flex; gap:5px; flex-wrap:wrap; margin:8px 0 10px;">
            <span style="font-size:0.72rem; color:var(--muted); align-self:center; margin-right:2px;">Snel bijsturen:</span>
            <button type="button" class="chip" data-char-nudge="losser" style="padding:4px 8px; font-size:0.72rem;">✨ Iets losser</button>
            <button type="button" class="chip" data-char-nudge="droger" style="padding:4px 8px; font-size:0.72rem;">😏 Meer droge humor</button>
            <button type="button" class="chip" data-char-nudge="korter" style="padding:4px 8px; font-size:0.72rem;">⚡ Korter &amp; directer</button>
            <button type="button" class="chip" data-char-nudge="warmer" style="padding:4px 8px; font-size:0.72rem;">💛 Warmer</button>
          </div>
          <div class="field" style="margin-bottom:8px;">
            <label>Vrije karakterwens of nuance (optioneel)</label>
            <input id="char-persona-note" type="text" value="${escapeHtml(eva.persona_note || '')}" placeholder="Bijv. nuchter Brabants randje, geen uitroeptekens, lekker scherp…" />
          </div>
          <div style="padding:9px 10px; border-radius:11px; background:rgba(8,47,73,0.36); border:1px solid rgba(56,189,248,0.3); margin-bottom:9px;">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:6px;">
              <strong style="font-size:0.79rem; color:#bae6fd;">🎭 Zo reageert ${escapeHtml(eva.display_name || 'Eva')} nu:</strong>
              <button type="button" class="btn-ghost" id="btn-char-speak-sample" style="width:auto; padding:4px 9px; font-size:0.73rem;">🔊 Laat proefreactie horen</button>
            </div>
            <div id="char-live-examples">${previewsHtml}</div>
          </div>
          <button type="button" class="btn-primary" id="btn-char-save-axes">
            💾 Bewaar Karakter &amp; Spreekstijl overal (Chat, Telegram &amp; Live Spraak)
          </button>
          <div id="char-save-msg" style="margin-top:6px; font-size:0.8rem;"></div>
        </div>
        <div class="card-sec">
          <strong style="display:block; font-size:0.86rem; margin-bottom:6px;">📜 Onze Huisafspraken (${rules.length})</strong>
          ${existingRulesListHtml}
          <div style="display:flex; flex-direction:column; gap:6px; margin-bottom:9px;">
            ${quickRules.map(qr => {
              const already = rules.some(r => r.toLowerCase().includes(qr.slice(0, 18).toLowerCase()));
              return `<button type="button" class="btn-ghost" data-add-rule="${escapeHtml(qr)}" style="justify-content:flex-start; text-align:left; font-size:0.78rem;" ${already ? 'disabled' : ''}>${already ? '✓ ' : '+ '}${escapeHtml(qr)}</button>`;
            }).join('')}
          </div>
          <div style="display:flex; gap:6px;">
            <input id="wiz-custom-rule" type="text" placeholder="Of typ je eigen huisregel…" style="flex:1; padding:8px 11px; border-radius:10px; background:rgba(2,6,23,0.78); border:1px solid var(--border); color:#fff; font-size:0.83rem;" />
            <button type="button" class="btn-ghost" id="btn-wiz-add-rule" style="width:auto; padding:8px 13px;">Voeg toe</button>
          </div>
        </div>
      `;
    }

    function wireCharacterStudioHandlers(rerenderFn) {
      const body = $('drawer-body');
      const eva = stage.eva || {};
      const hh = stage.household || {};
      document.documentElement.lang = String(hh.language || 'nl-NL').split('-')[0] || 'nl';
      const pendAuto = stage.integrations?.pending_request;
      if (pendAuto && pendAuto.service_id && activeDrawer !== 'wizard') {
        const autoKey = `${pendAuto.service_id}:${pendAuto.requested_at || ''}:${pendAuto.ha_flow_id || ''}:${pendAuto.instructions_nl || ''}`;
        if (window.__evaLastAutoPendKey !== autoKey) {
          window.__evaLastAutoPendKey = autoKey;
          setTimeout(() => { if (activeDrawer !== 'integrations' && activeDrawer !== 'wizard') openDrawer('integrations', null, pendAuto.service_kind || 'auto'); }, 40);
        }
      }
      const savedAxes = eva.personality_axes || {};
      if (!draftCharAxes) {
        draftCharAxes = {
          energy: savedAxes.energy || 'gebalanceerd',
          humour_style: savedAxes.humour_style || 'subtiel_warm',
          brevity: savedAxes.brevity || 'vlot_natuurlijk',
          opinion: savedAxes.opinion || 'meedenkend',
          proactivity: savedAxes.proactivity || eva.proactivity || 'balanced'
        };
      }

      body.querySelectorAll('[data-preset]').forEach(b => {
        b.onclick = async () => {
          userUnlockedAudio = true;
          draftCharAxes = null;
          await sendLivingTurn({ preset_id: b.dataset.preset });
          rerenderFn();
        };
      });

      body.querySelectorAll('[data-char-axis]').forEach(b => {
        b.onclick = () => {
          const k = b.dataset.charAxis;
          const v = b.dataset.charVal;
          if (k && v) {
            draftCharAxes = { ...draftCharAxes, [k]: v };
            rerenderFn();
          }
        };
      });

      body.querySelectorAll('[data-char-nudge]').forEach(b => {
        b.onclick = () => {
          const n = b.dataset.charNudge;
          if (n === 'losser') {
            draftCharAxes = { ...draftCharAxes, energy: 'levendig', humour_style: 'speels_plagerig', brevity: 'vlot_natuurlijk' };
          } else if (n === 'droger') {
            draftCharAxes = { ...draftCharAxes, humour_style: 'droog_gevat', opinion: 'eigenwijs_eerlijk' };
          } else if (n === 'korter') {
            draftCharAxes = { ...draftCharAxes, brevity: 'kort_krachtig', energy: 'rustig' };
          } else if (n === 'warmer') {
            draftCharAxes = { ...draftCharAxes, energy: 'gebalanceerd', humour_style: 'subtiel_warm', opinion: 'meedenkend' };
          }
          rerenderFn();
        };
      });

      if ($('btn-char-speak-sample')) {
        $('btn-char-speak-sample').onclick = () => {
          userUnlockedAudio = true;
          const samples = computeClientPreviewExamples(hh.owner_name || '', draftCharAxes);
          const pick = samples[Math.floor(Math.random() * samples.length)] || samples[0];
          if (pick?.eva) speakDutch(pick.eva);
        };
      }

      if ($('btn-char-save-axes')) {
        $('btn-char-save-axes').onclick = async () => {
          userUnlockedAudio = true;
          const btn = $('btn-char-save-axes');
          const msg = $('char-save-msg');
          const noteVal = ($('char-persona-note')?.value || '').trim();
          btn.disabled = true;
          try {
            const r = await fetch('/internal/v1/appliance/character', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                preset_id: eva.preset_id || 'warm_huisgenoot',
                display_name: eva.display_name || 'Eva',
                proactivity: draftCharAxes.proactivity || eva.proactivity || 'balanced',
                personality_axes: draftCharAxes,
                persona_note: noteVal,
                custom_rules: (hh.custom_rules || []).join('\\n')
              })
            });
            const d = await r.json().catch(() => ({}));
            if (!r.ok) {
              if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Opslaan mislukt.'; }
              return;
            }
            draftCharAxes = null;
            if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
            else await refreshStage();
            if (!liveCallSession) closeUnifiedVoiceWire();
            rerenderFn();
            if ($('char-save-msg')) {
              $('char-save-msg').style.color = '#6ee7b7';
              $('char-save-msg').textContent = '✓ Karakterprofiel en spreekstijl zijn direct actief in Chat, Telegram en Live Spraak!';
            }
          } finally {
            btn.disabled = false;
          }
        };
      }

      body.querySelectorAll('[data-add-rule]').forEach(b => {
        b.onclick = async () => {
          userUnlockedAudio = true;
          b.disabled = true;
          await sendLivingTurn({ text: `Nieuwe huisafspraak: ${b.dataset.addRule}` });
          rerenderFn();
        };
      });
      if ($('btn-wiz-add-rule')) {
        $('btn-wiz-add-rule').onclick = async () => {
          const val = ($('wiz-custom-rule')?.value || '').trim();
          if (!val) return;
          $('wiz-custom-rule').value = '';
          await sendLivingTurn({ text: `Nieuwe huisafspraak: ${val}` });
          rerenderFn();
        };
      }
      body.querySelectorAll('[data-del-rule]').forEach(b => {
        b.onclick = async () => {
          const r = await fetch(`/internal/v1/appliance/living/rules/${b.dataset.delRule}/remove`, { method: 'POST' });
          const d = await r.json().catch(() => ({}));
          if (r.ok && d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
          rerenderFn();
        };
      });
    }

    function buildRealtimeVoiceEngineCardHtml() {
      const rt = stage.realtime_voice || {};
      const models = rt.models || [];
      const selModel = rt.selected_model || 'gpt-realtime-2.1';
      const curSpec = models.find(m => m.model_id === selModel) || models[0] || { voices: ['juniper'], provider: 'openai_realtime' };
      const selVoice = rt.selected_voice || curSpec.default_voice || 'juniper';
      const isGemini = selModel.startsWith('gemini');
      const readyOk = isGemini ? !!rt.has_gemini_key : !!(rt.has_openai_key || rt.codex_webrtc_ready);
      const statusBadge = readyOk
        ? `<span class="badge-ok">✓ Direct klaar${(!isGemini && !rt.has_openai_key && rt.codex_webrtc_ready) ? ' (ChatGPT Live)' : ''}</span>`
        : '<span style="font-size:0.76rem; color:var(--gold);">API-sleutel nodig</span>';

      return `
        <div class="card-sec" style="border-color:rgba(16,185,129,0.45);">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:6px;">
            <strong style="font-size:0.9rem;">⚡ Eén Warme Eva-Stem (Typen + Live Gesprek)</strong>
            ${statusBadge}
          </div>
          <p style="margin:0 0 10px; font-size:0.79rem; color:var(--muted); line-height:1.44;">
            Eva gebruikt één en dezelfde warme stem voor zowel getypte antwoorden, begroetingen als doorlopend Live Gesprek — direct via jouw gekoppelde ChatGPT-login (geen aparte API-sleutel nodig).
          </p>
          <div class="field">
            <label>Realtime Spraakmodel</label>
            <select id="rt-model-sel">
              ${models.map(m => `<option value="${escapeHtml(m.model_id)}" ${m.model_id === selModel ? 'selected' : ''}>${escapeHtml(m.label)}</option>`).join('')}
            </select>
          </div>
          <div class="field">
            <label>Stemklank</label>
            <div style="display:flex; gap:8px; align-items:center;">
              <select id="rt-voice-sel" style="flex:1;">
                ${(curSpec.voices || ['juniper']).map(v => `<option value="${escapeHtml(v)}" ${v === selVoice ? 'selected' : ''}>${escapeHtml(v)}</option>`).join('')}
              </select>
              <button type="button" class="btn-ghost" id="btn-rt-preview-voice" style="white-space:nowrap;">🔊 Test stem</button>
            </div>
          </div>
          <div class="field">
            <label id="rt-key-label">${isGemini
              ? `Google Gemini API-sleutel ${rt.has_gemini_key ? '(opgeslagen in Kluis — leeg laten om te behouden)' : '(verplicht voor Gemini 3.8 Live)'}`
              : `Optioneel: Eigen OpenAI API-sleutel ${rt.has_openai_key ? '(opgeslagen in Kluis)' : '(leeg laten gebruikt automatisch jouw ChatGPT-login)'}`}</label>
            <input id="rt-key-in" type="password" autocomplete="new-password" placeholder="${isGemini ? 'Plak Google AI Studio sleutel (AIza...)…' : 'Optioneel: sk-... voor directe OpenAI Realtime API'}" />
          </div>
          <div style="display:flex; gap:8px; flex-wrap:wrap;">
            <button type="button" class="btn-ghost" id="btn-rt-save" style="flex:1;">💾 Bewaar spraakkeuze</button>
            <button type="button" class="btn-primary" id="btn-rt-test-call" style="flex:1.3;">
              🎙️ ${liveCallSession ? 'Beëindig Live Gesprek' : 'Start nu Live Gesprek'}
            </button>
          </div>
          <div style="margin-top:8px;">
            <button type="button" class="btn-ghost" id="btn-rt-toggle-wake" style="width:100%; border-color:rgba(56,189,248,0.45); color:#e0f2fe;">
              👂 ${wakeSentinelEnabled ? '"Hé Eva" Waker staat AAN (klik om uit te zetten)' : 'Zet lokale "Hé Eva" Waker + Auto-Slaapstand AAN'}
            </button>
            <div style="margin-top:4px; font-size:0.75rem; color:var(--muted);">
              Luistert 100% lokaal (Vosk NL offline + WebAudio, 0 cloudkosten in rust). Opent de live spraakverbinding zodra je <em>"Hé Eva"</em> zegt en sluit vanzelf na 28s stilte of <em>"Tot zo Eva"</em>.
            </div>
          </div>
          <div id="rt-save-msg" style="margin-top:7px; font-size:0.8rem;"></div>
        </div>
      `;
    }

    function wireRealtimeVoiceEngineHandlers(rerenderFn) {
      const mSel = $('rt-model-sel');
      if (!mSel) return;
      const onModelPick = async () => {
        const rt = stage.realtime_voice || {};
        const models = rt.models || [];
        const picked = models.find(m => m.model_id === mSel.value) || models[0];
        const vSel = $('rt-voice-sel');
        if (vSel && picked) {
          const voices = picked.voices || ['juniper'];
          const defV = picked.default_voice || voices[0];
          vSel.innerHTML = voices.map(v => `<option value="${escapeHtml(v)}" ${v === defV ? 'selected' : ''}>${escapeHtml(v)}</option>`).join('');
        }
        const isGem = mSel.value.startsWith('gemini');
        if ($('rt-key-label')) {
          $('rt-key-label').textContent = isGem
            ? `Google Gemini API-sleutel ${rt.has_gemini_key ? '(opgeslagen in Kluis — leeg laten om te behouden)' : '(verplicht voor Gemini 3.8 Live)'}`
            : `Optioneel: Eigen OpenAI API-sleutel ${rt.has_openai_key ? '(opgeslagen in Kluis)' : '(leeg laten gebruikt automatisch jouw ChatGPT-login)'}`;
        }
        if ($('rt-key-in')) {
          $('rt-key-in').placeholder = isGem
            ? 'Plak Google AI Studio sleutel (AIza...)…'
            : 'Optioneel: sk-... voor directe OpenAI Realtime API';
        }
        const r = await fetch('/internal/v1/appliance/living/realtime/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model: mSel.value, voice: picked?.default_voice || '' })
        });
        const d = await r.json();
        if (r.ok && d.stage) {
          applyStageState(d.stage, { preserveDrawerInputs: true });
          sharedVoiceWireFailed = false;
        sharedVoiceWireRetryAfter = 0;
          if (!liveCallSession) closeUnifiedVoiceWire();
        }
      };
      mSel.addEventListener('change', onModelPick);
      mSel.addEventListener('input', onModelPick);

      const saveRt = async () => {
        const msg = $('rt-save-msg');
        const r = await fetch('/internal/v1/appliance/living/realtime/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            model: $('rt-model-sel').value,
            voice: $('rt-voice-sel').value,
            api_key: $('rt-key-in') ? $('rt-key-in').value.trim() : ''
          })
        });
        const d = await r.json();
        if (!r.ok) {
          if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Opslaan mislukt.'; }
          return false;
        }
        if ($('rt-key-in')) $('rt-key-in').value = '';
        if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
        sharedVoiceWireFailed = false;
        sharedVoiceWireRetryAfter = 0;
        if (!liveCallSession) closeUnifiedVoiceWire();
        rerenderFn();
        if ($('rt-save-msg')) {
          $('rt-save-msg').style.color = '#6ee7b7';
          $('rt-save-msg').textContent = `✓ Eva-stem overal ingesteld op ${d.realtime_voice?.selected_model} (${d.realtime_voice?.selected_voice})!`;
        }
        return true;
      };

      $('btn-rt-save').onclick = saveRt;
      if ($('btn-rt-preview-voice')) {
        $('btn-rt-preview-voice').onclick = async () => {
          userUnlockedAudio = true;
          const btn = $('btn-rt-preview-voice');
          const pickedVoice = $('rt-voice-sel') ? $('rt-voice-sel').value : '';
          if (btn) { btn.disabled = true; btn.textContent = '⏳ Verbinden…'; }
          try {
            const ok = await saveRt();
            if (!ok) return;
            const activeLang = (stage?.household?.language || 'nl-NL').toLowerCase();
            const sample = activeLang.startsWith('nl')
              ? `Hoi! Dit is de stem ${pickedVoice || 'Eva'}. Vind je deze fijn klinken?`
              : `Hi! This is the ${pickedVoice || 'Eva'} voice. Do you like how this sounds?`;
            speakDutch(sample);
          } finally {
            const curBtn = $('btn-rt-preview-voice');
            if (curBtn) { curBtn.disabled = false; curBtn.textContent = '🔊 Test stem'; }
          }
        };
      }
      if ($('btn-rt-toggle-wake')) {
        $('btn-rt-toggle-wake').onclick = async () => {
          await toggleWakeSentinel();
          rerenderFn();
        };
      }
      $('btn-rt-test-call').onclick = async () => {
        if (liveCallSession) {
          await stopRealtimeLiveCall('Live gesprek gepauzeerd. Klik op 🎙️ Start Live Gesprek wanneer je weer verder wilt praten.');
          rerenderFn();
          return;
        }
        const ok = await saveRt();
        if (!ok) return;
        await toggleRealtimeLiveCall();
        rerenderFn();
      };
    }

    function renderDrawer(kind) {
      if (!stage) return;
      if (kind === 'wizard') {
        renderWizardStep();
        return;
      }
      if (kind === 'organism') {
        const org = stage.organism || {};
        const d = org.drives || {};
        const ode = org.liquid_ode || {};
        const syn = org.synaptic_memory || {};
        const auto = stage.autonomy || {};
        const realThoughts = Array.isArray(auto.thoughts) ? auto.thoughts : [];
        const realMissions = Array.isArray(auto.missions) ? auto.missions : [];
        const realCreations = Array.isArray(auto.creations) ? auto.creations : [];
        $('drawer-title').textContent = '🧠 Eva’s Levende Bewustzijn & Autonomie';
        const mkBar = (lbl, val, col) => `
          <div style="margin-bottom:8px;">
            <div style="display:flex;justify-content:space-between;font-size:0.77rem;margin-bottom:3px;">
              <span style="color:#cbd5e1;">${escapeHtml(lbl)}</span>
              <strong style="color:#f8fafc;">${Number(val ?? 75)}%</strong>
            </div>
            <div style="height:6px;border-radius:999px;background:rgba(15,23,42,0.9);overflow:hidden;">
              <div style="height:100%;width:${Math.max(4, Math.min(100, Number(val ?? 75)))}%;background:${col};border-radius:999px;"></div>
            </div>
          </div>
        `;
        $('drawer-body').innerHTML = `
          <div class="card-sec" style="border-color:rgba(56,189,248,0.45);">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
              <strong style="font-size:0.9rem;">✨ Actuele Gemoedstoestand</strong>
              <span class="badge-ok">${escapeHtml(org.mood_label_nl || 'Warm & betrokken')}</span>
            </div>
            ${realThoughts[0] ? `<div style="font-size:0.82rem;color:#e0f2fe;line-height:1.45;margin-bottom:8px;">"${renderSafeInlineLinks(realThoughts[0].tekst)}"</div>` : ''}
            <button type="button" class="btn-primary" id="btn-org-pulse-now" ${auto.running ? 'disabled' : ''} style="margin-top:4px;">
              ${auto.running ? '⏳ Eva onderzoekt & bouwt nu zelfstandig…' : '⚡ Laat Eva nu zelf nadenken, browsen & iets bouwen'}
            </button>
          </div>
          <div class="card-sec">
            <strong style="display:block;font-size:0.86rem;margin-bottom:9px;">💓 5D Bio-Homeostatische Drijfveren (0 LLM-tokens)</strong>
            ${mkBar('Circadiane Energie', d.energy_pct, 'linear-gradient(90deg,#38bdf8,#10b981)')}
            ${mkBar('Sociale Warmte & Betrokkenheid', d.warmth_pct, 'linear-gradient(90deg,#10b981,#34d399)')}
            ${mkBar('Nieuwsgierigheid & Proactiviteit', d.curiosity_pct, 'linear-gradient(90deg,#818cf8,#c084fc)')}
            ${mkBar('Huishoudharmonie', d.harmony_pct, 'linear-gradient(90deg,#22d3ee,#38bdf8)')}
            ${mkBar('Overgangs-anticipatie (Ochtend/Avond)', d.anticipation_pct, 'linear-gradient(90deg,#f59e0b,#fbbf24)')}
          </div>
          <div class="card-sec">
            <strong style="display:block;font-size:0.86rem;margin-bottom:6px;">⚡ Post-LLM Neurale Kern &amp; Atelier</strong>
            <div style="font-size:0.78rem;color:#cbd5e1;line-height:1.5;">
              <div>• <strong>Liquid Time-Constant dx/dt:</strong> τ = ${escapeHtml(ode.tau_s ?? 1.8)}s · fasesnelheid = ${escapeHtml(ode.phase_velocity ?? 0.08)} ${ode.native_c ? '(Native C/Rust actief)' : ''}</div>
              <div>• <strong>Titans Synaptisch Geheugen:</strong> ${escapeHtml(syn.status_nl || 'Actief')}</div>
              <div>• <strong>Atelier-creaties:</strong> ${realCreations.length} live webapps/rapporten · <strong>Python-skills:</strong> ${(stage.integrations?.capabilities || []).length}</div>
            </div>
          </div>
          ${realMissions.length ? `
            <div class="card-sec" style="border-color:rgba(16,185,129,0.45);">
              <strong style="display:block;font-size:0.86rem;margin-bottom:8px;">🧭 Eva’s Eigen Missies (${realMissions.length})</strong>
              ${realMissions.map(m => `
                <div style="padding:9px 10px;border-radius:11px;background:rgba(6,78,59,0.28);border:1px solid rgba(16,185,129,0.3);margin-bottom:7px;">
                  <div style="font-weight:700;font-size:0.82rem;color:#a7f3d0;">${escapeHtml(m.titel)} (${escapeHtml(m.status || 'actief')})</div>
                  <div style="font-size:0.76rem;color:#e2e8f0;margin:3px 0;">${escapeHtml(m.volgende_stap_of_inzicht || '')}</div>
                  ${m.creatie_slug ? `<button type="button" class="btn-ghost" data-org-open-c="${escapeHtml(m.creatie_slug)}" style="margin-top:4px;padding:5px 10px;font-size:0.75rem;">🎨 Open gebouwde webapp</button>` : ''}
                </div>
              `).join('')}
            </div>
          ` : ''}
        `;
        if ($('btn-org-pulse-now')) {
          $('btn-org-pulse-now').onclick = () => {
            closeDrawer();
            triggerAutonomousPulse('');
          };
        }
        $('drawer-body').querySelectorAll('[data-org-open-c]').forEach(b => {
          b.onclick = () => {
            closeDrawer();
            openAtelierModal(b.dataset.orgOpenC || '');
          };
        });
        return;
      }
      if (kind === 'voice_engine') {
        $('drawer-title').textContent = '⚡ Realtime Live Spraakmotor';
        $('drawer-body').innerHTML = buildRealtimeVoiceEngineCardHtml();
        wireRealtimeVoiceEngineHandlers(() => renderDrawer('voice_engine'));
        return;
      }
      const body = $('drawer-body');
      const title = $('drawer-title');
      const hh = stage.household || {};
      const sh = stage.channels?.smart_home || {};

      if (kind === 'smart_home' || kind === 'integrations') {
        if (kind === 'smart_home' && selectedIntegrationPreset === 'auto' && !stage.integrations?.pending_request) {
          selectedIntegrationPreset = 'home_assistant';
        }
        title.textContent = '🔌 Koppelingen, Kluis & Eigen Vaardigheden';
        body.innerHTML = buildUniversalIntegrationsHtml() + `
          <div class="card-sec">
            <button type="button" class="btn-ghost" id="btn-lan-scan" style="width:100%;">🔍 Scan lokaal thuisnetwerk op apparaten (UniFi, Hue, Sonos, Camera’s…)</button>
            <div id="lan-devs-list" style="margin-top:10px;">
              ${(stage.discovered_devices || []).map(d => `<div class="list-item"><span>${escapeHtml(d.display_name || d.friendly_name || d.hostname || d.ip)}</span><span style="color:var(--muted); font-size:0.76rem;">${escapeHtml(d.kind || d.category || '')}</span></div>`).join('')}
            </div>
          </div>
        `;
        wireUniversalIntegrationsHandlers(() => renderDrawer(kind));
        $('btn-lan-scan').onclick = async () => {
          $('btn-lan-scan').textContent = 'Scannen…';
          const r = await fetch('/internal/v1/appliance/living/lan-scan', { method: 'POST' });
          const d = await r.json();
          if (r.ok && d.stage) applyStageState(d.stage);
        };
        return;
      }

      if (kind === 'rules') {
        title.textContent = '✨ Karakter, Spreekstijl & Huisafspraken';
        if (hh.guest_mode_active) {
          body.innerHTML = `<div class="card-sec" style="border-color:rgba(245,158,11,0.5);">🛡️ <strong>Privéschild actief</strong> — karakter- en gezinsafspraken zijn verborgen tijdens visite.</div>`;
          return;
        }
        body.innerHTML = buildCharacterStudioHtml(stage.eva || {}, hh, {
          stepTitle: '🎭 Karakter & Spreekstijl bijsturen',
          showExistingRules: true
        });
        wireCharacterStudioHandlers(() => renderDrawer('rules'));
        return;
      }

      if (kind === 'family') {
        title.textContent = '👨‍👩‍👧 Gezin, Stem & Gekoppelde Apparaten';
        const activeGrants = (stage.device_grants || []).filter(g => g.status === 'active');
        body.innerHTML = `
          <div class="card-sec">
            <strong style="display:block; margin-bottom:6px;">🎙️ Gezinsleden &amp; Multi-Microfoon Stemprofiel</strong>
            <div style="font-size:0.76rem; color:var(--muted); margin-bottom:8px; line-height:1.42;">
              Tip: neem per gezinslid 2–3 korte zinnen op (bijv. vanaf laptop én vanaf het keukenscherm of je telefoon) zodat Eva's stemherkenning op elke microfoon scherp blijft.
            </div>
            ${(hh.members || []).map(m => `
              <div class="list-item" style="gap:8px; flex-wrap:wrap; align-items:center;">
                <span style="flex:1 1 180px; min-width:0; word-break:normal; overflow-wrap:break-word;"><strong>${escapeHtml(m.display_name)}</strong> (${escapeHtml(m.role)}) · <span style="color:${m.voice_enrolled ? '#6ee7b7' : 'var(--muted)'}; font-size:0.76rem; white-space:nowrap;">${m.voice_enrolled ? '🎙️ Stem bekend' : 'Geen stemprofiel'}</span></span>
                <button type="button" class="btn-ghost" data-enroll-member="${escapeHtml(m.member_id || '')}" data-enroll-name="${escapeHtml(m.display_name || '')}" style="width:auto; flex-shrink:0; padding:5px 10px; font-size:0.74rem; white-space:nowrap;">🎙️ ${m.voice_enrolled ? '+ Extra microfoon' : 'Stem opnemen'}</button>
              </div>
            `).join('')}
            <div id="fam-voice-msg" style="margin-top:6px; font-size:0.79rem;"></div>
          </div>
          <div class="card-sec" style="border-color:rgba(56,189,248,0.42);">
            <strong style="display:block; margin-bottom:6px;">📺 Nieuw Scherm, Telefoon of TV Koppelen (QR + 6-teken code)</strong>
            <div style="font-size:0.76rem; color:var(--muted); margin-bottom:8px; line-height:1.42;">
              Voor wandschermen en TV's zonder camera: open op dat scherm <code>/koppel</code> en typ de korte 6-teken schermcode (5 min geldig).
            </div>
            <div class="field">
              <label>Type apparaat</label>
              <select id="fam-dev-mode">
                <option value="unifi_screen">🖥️ Wandscherm / Keukenpaneel (UniFi Connect / Tablet)</option>
                <option value="owner_pocket">📱 Mijn Telefoon — Eva Pocket (3D Live Spraak)</option>
                <option value="tv_cast">📺 Woonkamer-TV / Cast-scherm</option>
                <option value="pocket">📱 Gezinslid Telefoon (Eva Pocket)</option>
                <option value="owner_browser">💻 Tweede Laptop / Werkplek-browser</option>
              </select>
            </div>
            <div class="field"><label>Naam op overzicht</label><input id="fam-dev-label" type="text" value="Keuken Wandscherm" /></div>
            <button type="button" class="btn-primary" id="btn-fam-dev-pair">🔗 Maak QR &amp; 6-Teken Schermcode</button>
            <div id="fam-dev-out"></div>
          </div>
          <div class="card-sec">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <strong>📱 Gekoppelde Apparaten (${activeGrants.length})</strong>
              <a href="/koppel" target="_blank" rel="noopener" style="font-size:0.75rem; color:#38bdf8; text-decoration:none;">Open /koppel ↗</a>
            </div>
            <div id="fam-grants-list">
              ${activeGrants.length ? activeGrants.map(g => `
                <div class="list-item" style="gap:8px; flex-wrap:wrap;">
                  <div>
                    <div style="font-weight:700; font-size:0.82rem;">${escapeHtml(g.label || g.grant_id)}</div>
                    <div style="font-size:0.73rem; color:var(--muted);">${escapeHtml(g.form_factor || 'apparaat')}${g.room_id ? ' · ' + escapeHtml(g.room_id) : ''}${g.last_seen_at ? ' · laatst gezien ' + escapeHtml(String(g.last_seen_at).slice(0, 16).replace('T', ' ')) : ''}</div>
                  </div>
                  <button type="button" class="btn-ghost" data-revoke-grant="${escapeHtml(g.grant_id)}" style="width:auto; padding:5px 10px; font-size:0.75rem; border-color:rgba(251,113,133,0.45); color:#fecdd3;">Intrekken</button>
                </div>
              `).join('') : '<div style="font-size:0.8rem; color:var(--muted);">Nog geen losse schermen of telefoons gekoppeld. Gebruik de knop hierboven om een scherm of telefoon toe te voegen.</div>'}
            </div>
          </div>
          <div class="card-sec">
            <strong style="display:block; margin-bottom:6px;">💌 Persoonlijke 3D Welkomstkaart (Lola / Visite)</strong>
            <div class="field"><label>Naam</label><input id="fam-wlk-name" type="text" value="Lola" /></div>
            <div class="field">
              <label>Rol</label>
              <select id="fam-wlk-role">
                <option value="gezin">Kerngezin (eigen wensen + stemherkenning)</option>
                <option value="gast">Gast / Visite</option>
              </select>
            </div>
            <button type="button" class="btn-ghost" id="btn-fam-wlk">Genereer Persoonlijke Welkomst-QR &amp; Code</button>
            <div id="fam-wlk-out"></div>
          </div>
        `;
        $('fam-dev-mode').onchange = () => {
          const ownerNm = hh.owner_name || 'Jaap';
          const defaults = {
            unifi_screen: 'Keuken Wandscherm',
            owner_pocket: `${ownerNm} Telefoon (Eva Pocket)`,
            tv_cast: 'Woonkamer TV',
            pocket: 'Lola Telefoon (Eva Pocket)',
            owner_browser: `Laptop van ${ownerNm}`
          };
          $('fam-dev-label').value = defaults[$('fam-dev-mode').value] || 'Mijn Scherm';
        };
        $('btn-fam-dev-pair').onclick = async () => {
          const r = await fetch('/internal/v1/appliance/contact/device', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              mode: $('fam-dev-mode').value,
              label: $('fam-dev-label').value.trim() || 'Mijn Scherm'
            })
          });
          const d = await r.json();
          if (!r.ok) {
            $('fam-dev-out').innerHTML = `<div style="color:#fb7185; font-size:0.8rem; margin-top:6px;">${escapeHtml(d.detail || 'Koppeling aanmaken mislukt.')}</div>`;
            return;
          }
          if (d.device_grants) stage.device_grants = d.device_grants;
          renderDrawer('family');
          $('fam-dev-out').innerHTML = `
            <div class="qr-box" style="margin-top:8px;">
              ${d.qr_svg}
              <div style="font-weight:700; margin-top:6px;">${escapeHtml(d.label || 'Apparaat koppelen')}</div>
              ${d.short_code ? `
                <div style="margin-top:6px; padding:7px 10px; border-radius:9px; background:#e0f2fe; color:#0c4a6e; font-size:0.82rem; font-weight:800;">
                  📺 Zonder camera? Open <code>${escapeHtml(d.short_pair_url || '/koppel')}</code> en typ:<br>
                  <span style="font-size:1.15rem; letter-spacing:0.1em;">${escapeHtml(d.short_code)}</span>
                  <span style="display:block; font-size:0.7rem; font-weight:500; margin-top:2px;">Eenmalig · 5 minuten geldig</span>
                </div>
              ` : ''}
              <div style="font-size:0.71rem; word-break:break-all; color:#475569; margin-top:5px;">${escapeHtml(d.url || '')}</div>
            </div>
          `;
        };
        body.querySelectorAll('[data-revoke-grant]').forEach(btn => {
          btn.onclick = async () => {
            const gid = btn.dataset.revokeGrant;
            if (!gid) return;
            btn.disabled = true;
            btn.textContent = '…';
            const r = await fetch(`/internal/v1/appliance/contact/device/${encodeURIComponent(gid)}/revoke`, { method: 'POST' });
            const d = await r.json().catch(() => ({}));
            if (r.ok) {
              if (d.device_grants) stage.device_grants = d.device_grants;
              await refreshStage();
              renderDrawer('family');
            } else {
              btn.disabled = false;
              btn.textContent = 'Intrekken';
            }
          };
        });
        body.querySelectorAll('[data-enroll-member]').forEach(btn => {
          btn.onclick = async () => {
            userUnlockedAudio = true;
            stopSpeaking();
            const mid = btn.dataset.enrollMember || '';
            const mname = btn.dataset.enrollName || 'Gezinslid';
            const msg = $('fam-voice-msg');
            btn.disabled = true;
            const prevTxt = btn.textContent;
            btn.textContent = '🔴 Spreek 3,2s…';
            if (msg) {
              msg.style.color = '#bae6fd';
              msg.textContent = `🎙️ ${mname}: zeg nu rustig een gewone zin in de microfoon van dit apparaat (3,2 sec)…`;
            }
            try {
              const pcmB64 = await captureFixedPcm16B64(3200);
              const r = await fetch('/internal/v1/appliance/living/voice-enroll', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ member_id: mid, person_name: mname, audio_pcm_b64: pcmB64 })
              });
              const d = await r.json().catch(() => ({}));
              if (!r.ok) {
                if (msg) { msg.style.color = '#fb7185'; msg.textContent = d.detail || 'Stemopname mislukt.'; }
                return;
              }
              if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
              renderDrawer('family');
              if ($('fam-voice-msg')) {
                $('fam-voice-msg').style.color = '#6ee7b7';
                $('fam-voice-msg').textContent = `✓ Stemprofiel van ${mname} bijgewerkt voor deze microfoon!`;
              }
            } catch (_e) {
              if (msg) { msg.style.color = '#fb7185'; msg.textContent = 'Geef de browser eerst microfoontoestemming.'; }
            } finally {
              btn.disabled = false;
              btn.textContent = prevTxt;
            }
          };
        });
        $('btn-fam-wlk').onclick = async () => {
          const r = await fetch('/internal/v1/appliance/living/member-welcome', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ member_name: $('fam-wlk-name').value || 'Lola', role: $('fam-wlk-role').value })
          });
          const d = await r.json();
          if (r.ok) {
            $('fam-wlk-out').innerHTML = `<div class="qr-box">${d.qr_svg}<div style="font-weight:700; margin-top:6px;">Scan met telefoon van ${escapeHtml(d.member_name)}</div>${d.short_code ? `<div style="margin-top:5px; padding:5px 8px; border-radius:8px; background:#e0f2fe; color:#0c4a6e; font-size:0.76rem; font-weight:700;">📺 Zonder camera? Open <code>/koppel</code> en typ: <span style="letter-spacing:0.06em;">${escapeHtml(d.short_code)}</span></div>` : ''}<div style="font-size:0.72rem; word-break:break-all; color:#475569; margin-top:4px;">${escapeHtml(d.url)}</div></div>`;
          }
        };
      }

      if (kind === 'main_display') {
        const md = stage.main_display || {};
        const cams = md.available_cameras || [];
        const dispEnts = md.detected_displays || [];
        title.textContent = '🖥️ Gezins-Hoofdscherm (UniFi Connect Display)';
        body.innerHTML = `
          <div class="card-sec" style="border-color:rgba(56,189,248,0.5);">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:6px;">
              <strong style="font-size:0.9rem;">✨ UniFi Connect Display Unlock (Microfoon + Camera + 3D)</strong>
              <span class="badge-ok">HTTPS :${escapeHtml(md.https_port || 8766)} actief</span>
            </div>
            <p style="margin:0 0 10px; font-size:0.79rem; color:var(--muted); line-height:1.45;">
              Ubiquiti blokkeert in gewone <em>Web Mode</em> de microfoon en weigert APK's met <code>CAMERA</code>-rechten. Met Eva's speciaal gebouwde <strong>EvaUnifiDisplay.apk</strong> + lokale <strong>HTTPS :${escapeHtml(md.https_port || 8766)}</strong> werken de ingebouwde microfoon, speakers &amp; hardware echo-onderdrukking 100% handsfree, terwijl Eva live meekijkt via jouw gekoppelde kamer-/Protect-camera!
            </p>
            <div class="field">
              <label>Naam van het Hoofdscherm</label>
              <input id="md-label" type="text" value="${escapeHtml(md.label || 'Keuken Hoofdscherm (UC-Display-SE-21)')}" />
            </div>
            <div class="field">
              <label>📷 Eva's Ogen bij het Hoofdscherm (Home Assistant / UniFi Protect camera)</label>
              <select id="md-cam-sel">
                <option value="">-- Automatisch / Lokale USB- of tabletcamera --</option>
                ${cams.map(c => `<option value="${escapeHtml(c.entity_id)}" ${c.entity_id === md.camera_entity_id ? 'selected' : ''}>${escapeHtml(c.label)} (${escapeHtml(c.entity_id)})</option>`).join('')}
              </select>
            </div>
            <div class="field">
              <label>🔆 Scherm wekken via Home Assistant (${dispEnts.length ? 'gevonden op je netwerk!' : 'bijv. notify.keuken_scherm'})</label>
              <input id="md-wake-in" type="text" value="${escapeHtml(md.wake_entity_id || (dispEnts[0]?.entity_id || 'notify.keuken_scherm'))}" />
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap; margin-top:6px;">
              <button type="button" class="btn-primary" id="btn-md-save" style="flex:1.4;">🔗 Bewaar &amp; Maak 1-Jaar Hoofdscherm-URL</button>
              <button type="button" class="btn-ghost" id="btn-md-wake" style="flex:1;">🔆 Wek Scherm nu</button>
            </div>
            <div id="md-msg" style="margin-top:8px; font-size:0.81rem;"></div>
            <div id="md-url-out"></div>
          </div>
          <div class="card-sec">
            <strong style="display:block; font-size:0.86rem; margin-bottom:6px;">📲 Stap-voor-stap op je UC-Display-SE-21 zetten</strong>
            <ol style="margin:0; padding-left:18px; font-size:0.79rem; color:var(--muted); line-height:1.5;">
              <li>Dubbelklik in de Eva-map op <code>Bouw-Eva-UniFi-Display-APK.cmd</code> om <code>eva-unifi-connect-display.apk</code> te bouwen.</li>
              <li>Open <strong>UniFi Connect</strong> → klik op je <strong>Keuken Display</strong> → zet <em>Display Mode</em> op <strong>Android App</strong> → upload de APK.</li>
              <li>Vul op het keukenscherm eenmalig de <strong>HTTPS Hoofdscherm-URL</strong> hierboven in (blijft 365 dagen ingelogd, met directe microfoon + WebRTC!).</li>
            </ol>
            <div style="margin-top:10px; display:flex; gap:8px;">
              <a href="/?kiosk=1" target="_blank" rel="noopener" class="btn-ghost" style="flex:1; text-decoration:none; text-align:center;">👀 Bekijk Kiosk-weergave (/?kiosk=1)</a>
            </div>
          </div>
        `;
        $('btn-md-save').onclick = async () => {
          const msg = $('md-msg');
          const r = await fetch('/internal/v1/appliance/living/main-display', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              label: $('md-label').value.trim(),
              camera_entity_id: $('md-cam-sel').value,
              wake_entity_id: $('md-wake-in').value.trim()
            })
          });
          const d = await r.json();
          if (!r.ok) {
            msg.style.color = '#fb7185';
            msg.textContent = d.detail || 'Opslaan mislukt.';
            return;
          }
          if (d.stage) applyStageState(d.stage, { preserveDrawerInputs: true });
          msg.style.color = '#6ee7b7';
          msg.textContent = '✓ Hoofdscherm opgeslagen! Gebruik onderstaande HTTPS-link in de Eva Display APK:';
          $('md-url-out').innerHTML = `
            <div class="qr-box" style="margin-top:8px;">
              ${d.qr_svg}
              <div style="font-weight:700; margin-top:6px;">HTTPS Start-URL voor Keukenscherm (365 dagen geldig)</div>
              ${d.short_code ? `
                <div style="margin-top:6px; padding:7px 10px; border-radius:9px; background:#e0f2fe; color:#0c4a6e; font-size:0.82rem; font-weight:800;">
                  📺 Zonder camera? Open op het scherm <code>${escapeHtml(d.short_pair_url || '/koppel')}</code> en typ:<br>
                  <span style="font-size:1.15rem; letter-spacing:0.1em;">${escapeHtml(d.short_code)}</span>
                  <span style="display:block; font-size:0.7rem; font-weight:500; margin-top:2px;">Eenmalig · 5 minuten geldig · logt direct 365 dagen in op Kiosk-stand</span>
                </div>
              ` : ''}
              <div style="font-size:0.74rem; word-break:break-all; color:#0f172a; user-select:all; margin-top:5px;">${escapeHtml(d.kiosk_https_url)}</div>
            </div>
          `;
        };
        $('btn-md-wake').onclick = async () => {
          const msg = $('md-msg');
          msg.style.color = '#bae6fd';
          msg.textContent = 'Wek-signaal sturen naar keukenscherm…';
          const r = await fetch('/internal/v1/appliance/living/main-display/wake', { method: 'POST' });
          const d = await r.json();
          msg.style.color = r.ok && d.ok ? '#6ee7b7' : '#f59e0b';
          msg.textContent = d.detail || 'Uitgevoerd.';
        };
      }

      if (kind === 'updater') {
        $('drawer-title').textContent = '🔄 Eva Bijwerken (1-Klik Update)';
        body.innerHTML = `
          <div class="card-sec">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
              <strong style="font-size:0.93rem;">🔄 Softwareversie &amp; Updates</strong>
              <span class="badge-info" id="upd-badge">Controleren…</span>
            </div>
            <p style="margin:0 0 10px; font-size:0.81rem; color:var(--muted); line-height:1.45;">
              Haalt met één klik de nieuwste Eva-versie op vanaf GitHub en herstart Eva's services automatisch zonder je instellingen, kluis of geheugen te raken.
            </p>
            <div id="upd-info-box" style="font-size:0.81rem; color:#e2e8f0; margin-bottom:12px; padding:10px 12px; border-radius:11px; background:rgba(2,6,23,0.55); border:1px solid var(--border);">
              ⏳ Controleren of er een nieuwe versie op GitHub klaarstaat…
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
              <button type="button" class="btn-primary" id="btn-upd-apply" style="flex:1.5;">
                ⬆️ Nu bijwerken &amp; herstarten
              </button>
              <button type="button" class="btn-ghost" id="btn-upd-check" style="flex:1;">
                🔍 Opnieuw checken
              </button>
            </div>
            <div id="upd-msg" style="margin-top:9px; font-size:0.81rem; line-height:1.45;"></div>
          </div>
          <div class="card-sec">
            <strong style="display:block; font-size:0.84rem; margin-bottom:4px;">💡 Ook vanaf je bureaublad of terminal</strong>
            <div style="font-size:0.77rem; color:var(--muted); line-height:1.45;">
              • Op Windows: dubbelklik in de Eva-map op <code>Update-Eva.cmd</code><br>
              • Op Ubuntu (<code>/opt/eva2</code>): typ <code>sudo update-eva</code>
            </div>
          </div>
        `;

        const loadUpdateStatus = async () => {
          const box = $('upd-info-box');
          const badge = $('upd-badge');
          const applyBtn = $('btn-upd-apply');
          if (!box) return;
          try {
            const r = await fetch('/internal/v1/appliance/update/status');
            const d = await r.json();
            if (!r.ok) {
              box.textContent = d.detail || 'Kon versiestatus niet ophalen.';
              return;
            }
            if (d.update_available) {
              if (badge) { badge.className = 'badge-ok'; badge.textContent = `⬆️ ${d.behind_count} update(s) klaar`; }
              $('hud-update-label').textContent = `Update (${d.behind_count})`;
              const listHtml = (d.commits || []).map(c => `<li style="margin-bottom:3px;"><code>${escapeHtml(c)}</code></li>`).join('');
              box.innerHTML = `
                <div>Huidige versie: <code>${escapeHtml(d.current_commit)}</code> → Nieuwste: <code>${escapeHtml(d.remote_commit)}</code></div>
                <ul style="margin:7px 0 0; padding-left:18px; font-size:0.76rem; color:#bae6fd;">${listHtml}</ul>
              `;
              if (applyBtn) applyBtn.textContent = `⬆️ Installeer ${d.behind_count} update(s) & herstart`;
            } else {
              if (badge) { badge.className = 'badge-ok'; badge.textContent = '✓ Helemaal bij'; }
              $('hud-update-label').textContent = 'Update';
              box.innerHTML = `✅ Eva draait al op de nieuwste versie (<code>${escapeHtml(d.current_commit)}</code>).`;
              if (applyBtn) applyBtn.textContent = '🔄 Haal opnieuw op & herstart services';
            }
          } catch (_e) {
            box.textContent = 'Kon verbinding niet controleren.';
          }
        };

        loadUpdateStatus();
        $('btn-upd-check').onclick = loadUpdateStatus;
        $('btn-upd-apply').onclick = async () => {
          const applyBtn = $('btn-upd-apply');
          const msg = $('upd-msg');
          const forceNow = applyBtn.dataset.forceNext === '1';
          delete applyBtn.dataset.forceNext;
          applyBtn.disabled = true;
          applyBtn.textContent = '⏳ Eva bijwerken & herstarten…';
          msg.style.color = '#bae6fd';
          msg.textContent = forceNow
            ? 'Direct bijwerken en services herstarten (~6-10 sec)…'
            : 'Controleren op lopend werk, code binnenhalen en herstarten (~6-10 sec)…';
          setBackgroundStatusBanner('🔄 Eva werkt zichzelf bij en herstart haar services…');
          try {
            const r = await fetch('/internal/v1/appliance/update/apply', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ force: forceNow }),
            });
            const d = await r.json();
            if (!r.ok) {
              setBackgroundStatusBanner('');
              msg.style.color = '#fb7185';
              msg.textContent = d.detail || 'Bijwerken mislukt.';
              applyBtn.disabled = false;
              applyBtn.textContent = '⬆️ Opnieuw proberen';
              return;
            }
            if (d.deferred_active_work) {
              setBackgroundStatusBanner('⏳ ' + (d.detail || 'Eva rondt eerst een actieve taak af…'));
              msg.style.color = '#fcd34d';
              msg.textContent = '⏳ ' + (d.detail || 'Eva is bezig met een taak of spraakbeurt.');
              applyBtn.dataset.forceNext = '1';
              applyBtn.disabled = false;
              applyBtn.textContent = '⚡ Toch direct bijwerken';
              return;
            }
            msg.style.color = '#6ee7b7';
            msg.textContent = '✓ ' + (d.detail || 'Bijgewerkt! Pagina ververst zodra Eva weer klaarstaat…');
            if (d.restarting) {
              await new Promise(res => setTimeout(res, 2200));
              for (let i = 0; i < 25; i++) {
                try {
                  const pr = await fetch('/internal/v1/appliance/ping', { cache: 'no-store' });
                  if (pr.ok) {
                    location.replace('/?v=' + encodeURIComponent(d.new_commit || String(Date.now())));
                    return;
                  }
                } catch (_e) {}
                await new Promise(res => setTimeout(res, 900));
              }
            }
            await refreshStage();
            await loadUpdateStatus();
            setBackgroundStatusBanner('✅ Eva is bijgewerkt!', { isDone: true });
            applyBtn.disabled = false;
          } catch (_e) {
            await new Promise(res => setTimeout(res, 2500));
            location.reload();
          }
        };
      }
    }

    async function captureOrFetchVisionLook(cameraHint = '', promptText = '') {
      let localB64 = '';
      const configuredHaCam = stage?.main_display?.camera_entity_id || '';
      const hasNetworkCams = (stage?.main_display?.available_cameras || []).length > 0;
      const multiOrSpecificRe = /\\b(?:andere|overige|alle|allemaal|overzicht|voordeur|deurbel|tuin|achter|oprit|garage|schuur|keuken|woonkamer|slaapkamer|kantoor)\\b/i;
      if (!cameraHint && !configuredHaCam && !hasNetworkCams && !multiOrSpecificRe.test(promptText || '') && navigator.mediaDevices?.getUserMedia) {
        try {
          const vStream = await navigator.mediaDevices.getUserMedia({ video: { width: { ideal: 960 }, height: { ideal: 540 } }, audio: false });
          const vid = document.createElement('video');
          vid.srcObject = vStream;
          vid.muted = true;
          vid.playsInline = true;
          await vid.play();
          await new Promise(r => setTimeout(r, 220));
          const cnv = document.createElement('canvas');
          cnv.width = vid.videoWidth || 640;
          cnv.height = vid.videoHeight || 360;
          cnv.getContext('2d').drawImage(vid, 0, 0, cnv.width, cnv.height);
          localB64 = cnv.toDataURL('image/jpeg', 0.84);
          vStream.getTracks().forEach(t => t.stop());
        } catch (_e) {
          // Display has no local lens or camera permission is sandboxed -> fall back to paired HA/Protect camera!
        }
      }
      const r = await fetch('/internal/v1/appliance/living/vision-look', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          image_jpeg_b64: localB64,
          camera_hint: cameraHint,
          prompt: promptText || 'Beschrijf vlot, warm en natuurlijk in het Nederlands wat of wie je ziet.'
        })
      });
      return await r.json();
    }

    function stopAstraVisionCoPilot() {
      if (astraStream) {
        try { astraStream.getTracks().forEach(t => t.stop()); } catch (_e) {}
        astraStream = null;
      }
      astraMode = '';
      const vid = $('astra-vision-video');
      if (vid) vid.srcObject = null;
      $('btn-screen-share')?.classList.remove('vision-active');
      $('btn-cam-look')?.classList.remove('vision-active');
      renderSpatialStage();
    }

    async function inspectActiveAstraStreamAndSpeak(promptText = '') {
      const frameB64 = captureLiveAstraFrameB64();
      if (!frameB64) return;
      $('eva-subtitle').textContent = `${astraMode === 'screen' ? '🖥️' : '📷'} Eva analyseert je live beeld…`;
      const r = await fetch('/internal/v1/appliance/living/vision-look', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          image_jpeg_b64: frameB64,
          camera_hint: astraMode === 'screen' ? 'Gedeeld scherm' : 'Live camera',
          prompt: promptText || 'Beschrijf scherp, warm en behulpzaam in het Nederlands wat je op dit beeld ziet.'
        })
      });
      const d = await r.json().catch(() => ({}));
      if (d.ok && d.summary_nl) {
        lastVisionSummary = d.summary_nl;
        spatialVisible = true;
        renderSpatialStage();
        $('eva-subtitle').textContent = `👁️ ${d.summary_nl}`;
        appendTranscriptTurn(`[Meekijken: ${astraMode === 'screen' ? 'Scherm' : 'Camera'}] ${promptText}`, d.summary_nl, '👁️ Astra');
        if (liveCallSession?.wire?.dc?.readyState === 'open') {
          sendExactSpeechOverLiveSession(liveCallSession.wire, d.summary_nl);
        } else {
          enqueueSpeechClause(d.summary_nl, { reset: false, updateSubtitle: false });
        }
      }
    }

    async function toggleScreenShareCoPilot() {
      userUnlockedAudio = true;
      if (astraStream && astraMode === 'screen') {
        stopAstraVisionCoPilot();
        $('eva-subtitle').textContent = 'Scherm delen gestopt.';
        return;
      }
      if (!navigator.mediaDevices?.getDisplayMedia) {
        $('eva-subtitle').textContent = 'Scherm delen wordt door deze browser niet ondersteund.';
        return;
      }
      try {
        stopAstraVisionCoPilot();
        const stream = await navigator.mediaDevices.getDisplayMedia({
          video: { frameRate: { ideal: 6, max: 12 } },
          audio: false
        });
        astraStream = stream;
        astraMode = 'screen';
        const vid = $('astra-vision-video');
        vid.srcObject = stream;
        await vid.play().catch(() => {});
        stream.getVideoTracks()[0]?.addEventListener('ended', () => stopAstraVisionCoPilot());
        $('btn-screen-share')?.classList.add('vision-active');
        spatialVisible = true;
        if (activeDrawer) closeDrawer();
        renderSpatialStage();
        await new Promise(r => setTimeout(r, 260));
        await inspectActiveAstraStreamAndSpeak($('talk-input').value.trim() || 'Ik deel nu mijn scherm met je. Vertel kort wat je ziet en waarmee je meteen kunt helpen.');
      } catch (_e) {
        stopAstraVisionCoPilot();
      }
    }

    // --- 7. Wiring & Startup ---
    $('btn-close-drawer').onclick = closeDrawer;
    $('btn-organism-pulse').onclick = () => activeDrawer === 'organism' ? closeDrawer() : openDrawer('organism');
    $('btn-wizard').onclick = () => activeDrawer === 'wizard' ? closeDrawer() : openDrawer('wizard');
    if ($('btn-cmd-open-wizard')) {
      $('btn-cmd-open-wizard').onclick = () => openDrawer('wizard');
    }
    if ($('btn-avatar-mode-toggle')) {
      $('btn-avatar-mode-toggle').onclick = () => {
        setEvaAvatarMode(avatarMode === 'classic' ? 'entity' : 'classic');
        if ($('command-hub-popover')) $('command-hub-popover').hidden = true;
      };
    }
    if ($('btn-open-atelier-hub')) {
      $('btn-open-atelier-hub').onclick = () => openAtelierModal('');
    }
    if ($('btn-close-atelier')) {
      $('btn-close-atelier').onclick = () => closeAtelierModal();
    }
    if ($('atelier-iterate-form')) {
      $('atelier-iterate-form').onsubmit = async ev => {
        ev.preventDefault();
        userUnlockedAudio = true;
        const val = ($('atelier-iterate-in')?.value || '').trim();
        if (!val) return;
        $('atelier-iterate-in').value = '';
        const ctxNote = activeAtelierTab && activeAtelierTab !== '__browser__'
          ? `[Over mijn geopende Atelier-webapp '${activeAtelierTab}']: ${val}`
          : `[Via Creatie-Atelier / Browser]: ${val}`;
        closeAtelierModal();
        await sendLivingTurn({ text: ctxNote });
      };
    }
    $('btn-smart-home').onclick = () => {
      if (activeDrawer === 'integrations' || activeDrawer === 'smart_home') {
        closeDrawer();
      } else if (stage?.channels?.smart_home?.health_status === 'auth_invalid') {
        openDrawer('smart_home', null, 'home_assistant');
      } else {
        openDrawer('integrations');
      }
    };
    $('btn-rules').onclick = () => activeDrawer === 'rules' ? closeDrawer() : openDrawer('rules');
    $('btn-family').onclick = () => activeDrawer === 'family' ? closeDrawer() : openDrawer('family');
    $('btn-voice-engine').onclick = () => activeDrawer === 'voice_engine' ? closeDrawer() : openDrawer('voice_engine');
    $('btn-main-display').onclick = () => activeDrawer === 'main_display' ? closeDrawer() : openDrawer('main_display');
    $('btn-hud-update').onclick = () => activeDrawer === 'updater' ? closeDrawer() : openDrawer('updater');
    if ($('btn-hud-reload-page')) {
      $('btn-hud-reload-page').onclick = () => {
        try {
          const u = new URL(location.href);
          u.searchParams.set('_r', String(Date.now()));
          location.replace(u.toString());
        } catch (_e) {
          location.reload();
        }
      };
    }
    if ($('btn-hud-restart-services')) {
      $('btn-hud-restart-services').onclick = async () => {
        const triggerRestart = async (force = false) => {
          $('eva-subtitle').textContent = 'Eva-services worden fris herstart (~6 sec)…';
          try {
            const res = await fetch('/internal/v1/appliance/services/restart', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ force: Boolean(force) })
            });
            const d = await res.json().catch(() => ({}));
            if (d?.deferred_active_work && !force) {
              $('eva-subtitle').textContent = d.detail || 'Eva is nog bezig met een opdracht.';
              if (window.confirm((d.detail || 'Eva is nog bezig.') + '\\n\\nToch direct herstarten?')) {
                return triggerRestart(true);
              }
              return;
            }
            $('eva-subtitle').textContent = d?.detail || 'Services herstarten — scherm ververst zodra Eva terug is…';
            setTimeout(async () => {
              const t0 = Date.now();
              while (Date.now() - t0 < 45000) {
                try {
                  const pr = await fetch('/internal/v1/appliance/ping?_t=' + Date.now(), { cache: 'no-store' });
                  if (pr.ok) break;
                } catch (_e) {}
                await new Promise(r => setTimeout(r, 1500));
              }
              try {
                const u = new URL(location.href);
                u.searchParams.set('_r', String(Date.now()));
                location.replace(u.toString());
              } catch (_e) {
                location.reload();
              }
            }, 2200);
          } catch (_e) {
            $('eva-subtitle').textContent = 'Kon herstart niet bereiken — scherm ververst…';
            setTimeout(() => location.reload(), 3000);
          }
        };
        if (window.confirm('Eva-services (Core, Gateway, Worker, Telegram & Wizard) netjes herstarten?')) {
          closeCommandPopover();
          await triggerRestart(false);
        }
      };
    }

    function urlBase64ToUint8Array(base64String) {
      const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
      const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
      const rawData = atob(base64);
      const output = new Uint8Array(rawData.length);
      for (let i = 0; i < rawData.length; i++) output[i] = rawData.charCodeAt(i);
      return output;
    }

    let pocketSwRegistration = null;
    async function ensurePocketServiceWorker() {
      if (!('serviceWorker' in navigator)) return null;
      if (pocketSwRegistration) return pocketSwRegistration;
      try {
        pocketSwRegistration = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
        return pocketSwRegistration;
      } catch (_e) {
        return null;
      }
    }
    ensurePocketServiceWorker();

    if ($('btn-hud-web-push')) {
      $('btn-hud-web-push').onclick = async () => {
        const lbl = $('hud-web-push-label');
        const isIos = /iPhone|iPad|iPod/i.test(navigator.userAgent || '');
        const isStandalone = window.matchMedia?.('(display-mode: standalone)')?.matches || window.navigator.standalone === true;
        if (!('Notification' in window) || !('serviceWorker' in navigator) || !('PushManager' in window)) {
          $('eva-subtitle').textContent = isIos && !isStandalone
            ? '📱 Voor iPhone-pushmeldingen: tik op Deel → "Zet op beginscherm" en open Eva Pocket vanaf je beginscherm.'
            : '🔔 Pushmeldingen vereisen HTTPS en een moderne browser (iOS 16.4+ PWA / Android Chrome).';
          closeCommandPopover();
          return;
        }
        try {
          if (lbl) lbl.textContent = 'Activeren…';
          const perm = await Notification.requestPermission();
          if (perm !== 'granted') {
            if (lbl) lbl.textContent = 'Meldingen';
            $('eva-subtitle').textContent = '🔔 Meldingen niet toegestaan door browser/toestel.';
            closeCommandPopover();
            return;
          }
          const reg = await ensurePocketServiceWorker();
          if (!reg) throw new Error('sw_unavailable');
          await navigator.serviceWorker.ready;
          const stRes = await fetch('/internal/v1/appliance/push/status');
          const stData = await stRes.json();
          const vapidPub = String(stData.vapid_public_key || '').trim();
          if (!vapidPub) throw new Error('no_vapid_key');
          let sub = await reg.pushManager.getSubscription();
          if (!sub) {
            sub = await reg.pushManager.subscribe({
              userVisibleOnly: true,
              applicationServerKey: urlBase64ToUint8Array(vapidPub)
            });
          }
          const label = /iPhone|iPad/i.test(navigator.userAgent || '')
            ? 'Eva Pocket iPhone'
            : (/Android/i.test(navigator.userAgent || '') ? 'Eva Pocket Android' : 'Eva Browser');
          await fetch('/internal/v1/appliance/push/subscribe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ subscription: sub.toJSON(), label })
          });
          await fetch('/internal/v1/appliance/push/test', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({})
          });
          if (lbl) lbl.textContent = 'Meldingen AAN';
          $('eva-subtitle').textContent = '🔔 Pushmeldingen actief! Testmelding verstuurd naar dit apparaat.';
        } catch (_e) {
          if (lbl) lbl.textContent = 'Meldingen';
          $('eva-subtitle').textContent = '🔔 Kon pushmeldingen niet activeren (controleer HTTPS-verbinding).';
        }
        closeCommandPopover();
      };
    }
    $('btn-wake-sentinel').onclick = () => toggleWakeSentinel();
    $('btn-live-call').onclick = () => toggleRealtimeLiveCall();
    $('btn-screen-share').onclick = () => toggleScreenShareCoPilot();

    if ($('btn-spatial-toggle')) {
      $('btn-spatial-toggle').onclick = () => {
        spatialVisible = !spatialVisible;
        if (spatialVisible && activeDrawer) closeDrawer();
        lastSpatialSignature = '';
        renderSpatialStage();
      };
    }

    function toggleCommandPopover() {
      const pop = $('command-hub-popover');
      const btn = $('btn-command-hub');
      if (!pop) return;
      const nextOpen = pop.hidden;
      if (nextOpen && btn) {
        const rect = btn.getBoundingClientRect();
        pop.style.top = Math.max(48, Math.round(rect.bottom + 6)) + 'px';
      }
      pop.hidden = !nextOpen;
    }

    if ($('btn-command-hub')) {
      $('btn-command-hub').onclick = ev => {
        ev.stopPropagation();
        toggleCommandPopover();
      };
    }
    document.addEventListener('click', ev => {
      const pop = $('command-hub-popover');
      const btn = $('btn-command-hub');
      if (pop && !pop.hidden && !pop.contains(ev.target) && !(btn && btn.contains(ev.target))) {
        pop.hidden = true;
      }
    });
    document.addEventListener('keydown', ev => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'k') {
        ev.preventDefault();
        toggleCommandPopover();
      } else if (ev.key === 'Escape') {
        if ($('atelier-modal') && !$('atelier-modal').hidden) {
          closeAtelierModal();
        } else if ($('command-hub-popover') && !$('command-hub-popover').hidden) {
          $('command-hub-popover').hidden = true;
        } else if ($('transcript-panel') && !$('transcript-panel').hidden) {
          $('transcript-panel').hidden = true;
        } else if (activeDrawer) {
          closeDrawer();
        }
      }
    });

    function openTasksOverview() {
      if (activeDrawer) closeDrawer();
      if (spatialVisible && activeSpatialTab === 'opdrachten') {
        spatialVisible = false;
      } else {
        spatialVisible = true;
        activeSpatialTab = 'opdrachten';
      }
      lastSpatialSignature = '';
      renderSpatialStage();
      refreshStage().catch(() => {});
    }
    if ($('btn-tasks-hud')) {
      $('btn-tasks-hud').onclick = () => openTasksOverview();
    }
    if ($('live-task-float')) {
      $('live-task-float').onclick = () => {
        if (activeDrawer) closeDrawer();
        spatialVisible = true;
        activeSpatialTab = 'opdrachten';
        lastSpatialSignature = '';
        renderSpatialStage();
      };
    }
    document.querySelectorAll('[data-action="open-tasks"]').forEach(c => {
      c.onclick = () => openTasksOverview();
    });
    document.querySelectorAll('[data-action="autonomy-pulse"]').forEach(c => {
      c.onclick = () => triggerAutonomousPulse('');
    });
    document.querySelectorAll('[data-action="open-atelier"]').forEach(c => {
      c.onclick = () => openAtelierModal('');
    });

    if ($('btn-transcript-toggle')) {
      $('btn-transcript-toggle').onclick = () => {
        const tp = $('transcript-panel');
        if (tp) tp.hidden = !tp.hidden;
      };
    }
    if ($('btn-close-transcript')) {
      $('btn-close-transcript').onclick = () => {
        if ($('transcript-panel')) $('transcript-panel').hidden = true;
      };
    }

    document.querySelectorAll('[data-action="screen-copilot"]').forEach(c => {
      c.onclick = () => toggleScreenShareCoPilot();
    });
    $('btn-cam-look').onclick = async () => {
      userUnlockedAudio = true;
      if (canUseUnifiedCodexVoice()) {
        $('eva-subtitle').textContent = 'Even op de camera kijken hoor…';
      } else {
        enqueueSpeechClause('Even op de camera kijken hoor…', { reset: true, updateSubtitle: true });
      }
      const d = await captureOrFetchVisionLook('', $('talk-input').value.trim() || 'Vertel warm en vlot in 1 of 2 Nederlandse zinnen wat je op het beeld ziet.');
      if (d.ok && d.summary_nl) {
        $('eva-subtitle').textContent = `📷 (${d.camera_label || 'Camera'}): ${d.summary_nl}`;
        if (liveCallSession?.wire?.dc?.readyState === 'open') {
          sendExactSpeechOverLiveSession(liveCallSession.wire, d.summary_nl);
        } else {
          enqueueSpeechClause(d.summary_nl, { reset: false, updateSubtitle: false });
        }
      } else {
        $('eva-subtitle').textContent = d.detail || 'Kon geen camerabeeld ophalen.';
      }
    };

    const isKioskMode = new URLSearchParams(location.search).get('kiosk') === '1';
    const isEmbeddedStage = new URLSearchParams(location.search).get('embedded') === '1';
    if ($('btn-wall-dashboard')) {
      if (isEmbeddedStage) {
        $('btn-wall-dashboard').style.display = 'none';
      } else {
        $('btn-wall-dashboard').onclick = (ev) => {
          if (liveCallSession) {
            ev.preventDefault();
            const ov = $('wall-live-overlay');
            const ifr = $('wall-live-iframe');
            if (ifr && !ifr.src) ifr.src = '/wand?embedded=1';
            if (ov) ov.style.display = 'flex';
          }
        };
      }
    }
    if ($('wall-live-back')) {
      $('wall-live-back').onclick = () => {
        const ov = $('wall-live-overlay');
        if (ov) ov.style.display = 'none';
      };
    }
    const isPocketMode = new URLSearchParams(location.search).get('pocket') === '1';
    if (isPocketMode) {
      document.body.classList.add('pocket-mode');
    }
    /* POCKET_PRIVATE_UI_START */
    if (isPocketMode) {
      const panel = $('pocket-private-panel');
      const status = $('pocket-private-status');
      const begin = $('pocket-private-begin');
      const command = $('pocket-private-command');
      const instructions = $('pocket-private-instructions');
      const copy = $('pocket-private-copy');
      const path = '/internal/v1/appliance/pocket/private';
      let busy = false;
      let expiryTimer = null;
      let refreshAfterBusy = false;
      function clearCommand() {
        clearTimeout(expiryTimer);
        command.textContent = '';
        command.hidden = instructions.hidden = copy.hidden = true;
      }
      function setState(data) {
        const expires = Date.parse(data.expires_at || '');
        const deadline = Number.isFinite(expires) ? new Date(expires).toLocaleString('nl-NL') : '';
        const state = data.state;
        if (!['pending', 'conflict'].includes(state)) clearCommand();
        begin.hidden = state !== 'needs_confirmation';
        switch (state) {
          case 'needs_confirmation':
            status.textContent = 'Bevestig deze telefoon eenmalig via je eigen Telegram-chat met Eva.';
            break;
          case 'approved':
            status.textContent = deadline ? 'Privé bevestigd tot ' + deadline + '.' : 'Privé bevestigd.';
            break;
          case 'pending':
            status.textContent = command.hidden
              ? 'Er staat al een code open. Bevestig die in Telegram of wacht tot hij verloopt.'
              : 'Wacht op je bevestiging in Telegram.';
            break;
          case 'blocked':
            status.textContent = 'Deze code is geblokkeerd. Probeer het opnieuw nadat hij is verlopen.';
            break;
          case 're_pair':
            status.textContent = 'Deze browser is niet meer als persoonlijke Pocket gekoppeld.';
            break;
          case 'conflict':
            status.textContent = 'De status is intussen gewijzigd. Even opnieuw controleren.';
            refreshAfterBusy = true;
            break;
          default:
            status.textContent = 'Privé bevestigen is nu niet beschikbaar. Controleer het straks opnieuw.';
        }
        if (['pending', 'blocked'].includes(state) && Number.isFinite(expires)) {
          clearTimeout(expiryTimer);
          expiryTimer = setTimeout(() => {
            clearCommand();
            if (panel.open) refresh(false);
          }, Math.max(1000, Math.min(300000, expires - Date.now() + 1000)));
        }
      }
      async function refresh(start) {
        if (busy) {
          if (!start) refreshAfterBusy = true;
          return;
        }
        busy = true;
        begin.disabled = true;
        try {
          const options = {method: start ? 'POST' : 'GET', credentials: 'same-origin', cache: 'no-store'};
          if (start) {
            options.headers = {'Content-Type':'application/json'};
            options.body = '{}';
          }
          const response = await fetch(path, options);
          const data = await response.json();
          if (response.status === 401) data.state = 're_pair';
          if (start && response.status === 201 && /^[A-Za-z0-9_-]{38}$/.test(data.code)
              && Date.parse(data.expires_at) > Date.now()) {
            command.textContent = '/pocket ja ' + data.code;
            command.hidden = instructions.hidden = copy.hidden = false;
          }
          setState(data);
        } catch (_error) {
          setState({state: 'unavailable'});
        } finally {
          busy = false;
          begin.disabled = false;
          if (refreshAfterBusy) {
            refreshAfterBusy = false;
            if (panel.open && start) refresh(false);
          }
        }
      }
      panel.hidden = false;
      panel.addEventListener('toggle', () => { if (panel.open) refresh(false); });
      document.addEventListener('visibilitychange', () => {
        if (panel.open && document.visibilityState === 'visible') refresh(false);
      });
      window.addEventListener('pagehide', clearCommand);
      begin.addEventListener('click', () => refresh(true));
      copy.addEventListener('click', async () => {
        try {
          if (!command.hidden && command.textContent) {
            await navigator.clipboard.writeText(command.textContent);
            status.textContent = 'Opdracht gekopieerd. Open je eigen privéchat met Eva in Telegram.';
          }
        } catch (_error) {
          status.textContent = 'Kopiëren lukte niet. Selecteer de opdracht hierboven om die handmatig te kopiëren.';
        }
      });
    }
    /* POCKET_PRIVATE_UI_END */
    if (isKioskMode) {
      document.body.classList.add('kiosk-mode');
      const clk = $('kiosk-clock');
      if (clk) {
        clk.hidden = false;
        const tickClock = () => {
          clk.textContent = new Date().toLocaleString('nl-NL', { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
        };
        tickClock();
        setInterval(tickClock, 15000);
      }
      navigator.wakeLock?.request?.('screen').catch(() => {});
    }

    if ($('btn-close-cmd-pop')) {
      $('btn-close-cmd-pop').onclick = () => {
        if ($('command-hub-popover')) $('command-hub-popover').hidden = true;
      };
    }
    if ($('mob-btn-wake')) {
      $('mob-btn-wake').onclick = () => $('btn-wake-sentinel')?.click();
    }
    if ($('mob-btn-audio')) {
      $('mob-btn-audio').onclick = () => $('btn-audio-toggle')?.click();
    }
    if ($('mob-btn-guest')) {
      $('mob-btn-guest').onclick = () => {
        if ($('command-hub-popover')) $('command-hub-popover').hidden = true;
        $('btn-guest-mode')?.click();
      };
    }

    $('btn-audio-toggle').onclick = () => {
      audioEnabled = !audioEnabled;
      userUnlockedAudio = true;
      $('btn-audio-toggle').classList.toggle('active-cyan', audioEnabled);
      $('audio-label').textContent = audioEnabled ? 'Stem aan' : 'Stil';
      if ($('mob-btn-audio')) $('mob-btn-audio').classList.toggle('active-cyan', audioEnabled);
      if ($('mob-audio-lbl')) $('mob-audio-lbl').textContent = audioEnabled ? 'Stem aan' : 'Stil';
      const rtAudio = $('rt-remote-audio');
      if (rtAudio) rtAudio.muted = !audioEnabled;
      if (!audioEnabled) stopSpeaking();
    };
    $('btn-hear-greeting').onclick = () => {
      userUnlockedAudio = true;
      $('first-voice-unlock').hidden = true;
      speakDutch($('eva-subtitle').textContent);
    };
    $('btn-guest-mode').onclick = async () => {
      userUnlockedAudio = true;
      const next = !(stage?.household?.guest_mode_active || stage?.household?.privacy_shield_active || document.body.classList.contains('guest-mode'));
      const r = await fetch('/internal/v1/appliance/living/guest-mode', {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: next })
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.stage) {
        applyStageState(d.stage);
        if (!next && $('hud-speaker-pill')) $('hud-speaker-pill').hidden = true;
        speakDutch(next ? 'Visite-modus en privéschild staan aan!' : 'Welkom terug onder ons, de visite-modus is weer uit.');
      } else if ($('hud-pulse-tag')) $('hud-pulse-tag').textContent = `Privéschild fout (${r.status})`;
    };
    $('btn-mic').onclick = () => toggleRealtimeLiveCall();
    $('living-form').onsubmit = async ev => {
      ev.preventDefault();
      userUnlockedAudio = true;
      const v = $('talk-input').value.trim();
      if (!v) return;
      $('talk-input').value = '';
      await sendLivingTurn({ text: v });
    };
    document.querySelectorAll('[data-say]').forEach(c => {
      c.onclick = () => { userUnlockedAudio = true; sendLivingTurn({ text: c.dataset.say }); };
    });
    document.querySelectorAll('[data-panel]').forEach(c => {
      c.onclick = () => openDrawer(c.dataset.panel);
    });

    let passiveStageRefresh = null;
    const pollStage = () => passiveStageRefresh || (passiveStageRefresh = refreshStage().finally(() => { passiveStageRefresh = null; }));
    async function refreshStage() {
      const res = await fetch('/internal/v1/appliance/living/state');
      if (res.status === 401) { location.href = '/pair'; return null; }
      if (!res.ok) return null;
      const d = await res.json();
      applyStageState(d, { preserveDrawerInputs: !!activeDrawer });
      return d;
    }

    // Live server notifications for the shared Stage.
    const pageBootMs = Date.now() - 4000;
    const seenWorkOps = new Set();
    let workReturnPolling = false;
    const liveReturnQueue = new Map();
    const seenLiveReturns = new Set();
    let liveReturnPlaying = false;

    function queueLiveVoiceFollowup(msg) {
      const session = liveCallSession;
      const id = String(msg?.id || '');
      const text = stripSpokenMarkdown(String(msg?.text || ''));
      const created = Number(msg?.created_ms);
      if (!msg?.live_followup || msg.kind !== 'work_return' || !session || !id || !text
          || msg.target_client_id !== evaClientId || !Number.isFinite(created) || created < session.startedAtMs
          || stage?.household?.guest_mode_active || seenLiveReturns.has(id)) return;
      seenLiveReturns.add(id);
      liveReturnQueue.set(id, { session, text, queuedAt: Date.now(), generation: speechGen });
      while (liveReturnQueue.size > 12) liveReturnQueue.delete(liveReturnQueue.keys().next().value);
      if (seenLiveReturns.size > 250) seenLiveReturns.delete(seenLiveReturns.values().next().value);
    }

    async function drainLiveVoiceFollowups() {
      if (liveReturnPlaying) return;
      for (const [id, item] of liveReturnQueue) {
        const session = liveCallSession;
        const wire = session?.wire;
        if (item.session !== session || item.generation !== speechGen || Date.now() - item.queuedAt > 45000
            || stage?.household?.guest_mode_active) {
          liveReturnQueue.delete(id);
          continue;
        }
        // An event may arrive during the spoken acknowledgement; retry once playback has drained.
        if (document.hidden || !audioEnabled || wire?.dc?.readyState !== 'open'
            || ttsSpeaking || wire.inFlightAssistantTurn || wire.ttsDoneResolve || wire.mutedByStop) return;
        liveReturnPlaying = true;
        liveReturnQueue.delete(id);
        try {
          $('eva-subtitle').textContent = item.text;
          await sendExactSpeechOverLiveSession(wire, item.text);
        } finally {
          liveReturnPlaying = false;
        }
        return;
      }
    }

    async function pollBackgroundWorkReturns() {
      if (workReturnPolling || stage?.household?.guest_mode_active) return;
      workReturnPolling = true;
      try {
        // Read live server notifications without re-publishing owner work results.
        const pollPayloads = [{ since_ms: pageBootMs, client_id: evaClientId }];
        for (const reqBody of pollPayloads) {
          const pRes = await fetch('/internal/v1/appliance/living/proactive/poll', {
            method: 'POST',
            credentials: 'same-origin',
            cache: 'no-store',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(reqBody)
          });
          if (!pRes.ok) continue;
          const pData = await pRes.json();
          if (typeof pData?.active_voice_client_id === 'string') {
            lastKnownActiveVoiceClient = pData.active_voice_client_id;
          }
          let needsStageRefresh = false;
          for (const msg of (Array.isArray(pData?.messages) ? pData.messages : [])) {
            queueLiveVoiceFollowup(msg);
            const msgId = String(msg?.id || '');
            if (!msgId || seenWorkOps.has(msgId)) continue;
            seenWorkOps.add(msgId);
            const rawTxt = String(msg?.text || '').trim();
            const txt = stripSpokenMarkdown(rawTxt) || rawTxt;
            const kind = String(msg?.kind || 'proactive');
            const targetClient = String(msg?.target_client_id || '');
            const isActiveHere = Boolean(liveCallSession) || (Date.now() - lastLocalUserInteractionAt < 90000);
            const isMyDeviceTarget = targetClient
              ? (targetClient === evaClientId)
              : (isActiveHere || (isKioskMode && (!lastKnownActiveVoiceClient || lastKnownActiveVoiceClient === evaClientId)));
            if (kind === 'voice_delegation' || kind === 'work_return') {
              needsStageRefresh = true;
            }
            if (Array.isArray(msg?.applied_changes) && msg.applied_changes.length) {
              msg.applied_changes.forEach(pushHeardCard);
            } else if (txt && kind !== 'voice_delegation') {
              pushHeardCard({
                title: msg?.title || '💡 Eva denkt met je mee',
                summary: txt.slice(0, 320),
                undoable: false
              });
            }
            if (!document.hidden && isMyDeviceTarget && msg?.open_spatial_tab) {
              if (activeDrawer) closeDrawer();
              spatialVisible = true;
              activeSpatialTab = msg.open_spatial_tab;
              lastSpatialSignature = '';
              needsStageRefresh = true;
              renderSpatialStage();
            }
            if (!document.hidden && isMyDeviceTarget && msg?.navigate_url) {
              scheduleLocalNavigation(msg.navigate_url);
            }
            if (!document.hidden && isMyDeviceTarget && msg?.conjure_panel) {
              if (msg.conjure_preset) selectedIntegrationPreset = msg.conjure_preset;
              openDrawer(msg.conjure_panel, null, msg.conjure_preset || null);
            }
            if (!msg.live_followup && isMyDeviceTarget && kind !== 'voice_delegation' && txt && !document.hidden && !stage?.household?.guest_mode_active && !ttsSpeaking && (!liveCallSession || kind === 'work_return')) {
              waveUntil = performance.now() + 2200;
              $('eva-subtitle').textContent = `💡 ${txt.slice(0, 320)}`;
              if (liveCallSession?.wire?.dc?.readyState === 'open') {
                sendExactSpeechOverLiveSession(liveCallSession.wire, txt);
              } else {
                enqueueSpeechClause(txt, { reset: false, updateSubtitle: false });
              }
            }
          }
          if (needsStageRefresh) {
            await refreshStage();
          }
        }
      } catch (_e) {
      } finally {
        workReturnPolling = false;
        drainLiveVoiceFollowups().catch(() => {});
      }
    }

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) pollBackgroundWorkReturns();
    });
    window.addEventListener('online', () => pollBackgroundWorkReturns());
    const resumeWakeAudioOnGesture = () => {
      if (currentAudioCtx && currentAudioCtx.state === 'suspended') {
        currentAudioCtx.resume().catch(() => {});
      }
      if (wakeSentinelEnabled && !liveCallSession && !wakeSentinelActiveObj) {
        armWakeSentinelCapture().catch(() => {});
      }
    };
    window.addEventListener('pointerdown', resumeWakeAudioOnGesture, { passive: true });
    window.addEventListener('keydown', resumeWakeAudioOnGesture, { passive: true });

    window.addEventListener('pagehide', () => closeUnifiedVoiceWire(true));

    let wasMobileViewport = window.innerWidth <= 760;
    window.addEventListener('resize', () => {
      const nowMob = window.innerWidth <= 760;
      if (wasMobileViewport !== nowMob) {
        spatialVisible = !nowMob;
        wasMobileViewport = nowMob;
      }
      syncTopHudClearance();
      syncLiveCallUi();
      if (stage) {
        applyStageState(stage, { preserveDrawerInputs: true });
      }
      if ($('atelier-modal') && !$('atelier-modal').hidden) renderAtelierModal();
    });

    async function boot() {
      syncTopHudClearance();
      syncLiveCallUi();
      boot3DEva();
      const d = await refreshStage();
      if (!d) return;
      if (!window.isSecureContext && !['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)) {
        const secureHref = evaSecureVoiceUrl(d.main_display?.https_port || 8766);
        const stack = $('heard-stack');
        if (stack) {
          const card = document.createElement('div');
          card.className = 'heard-card';
          card.style.borderColor = 'rgba(56, 189, 248, 0.72)';
          card.innerHTML = `
            <div class="heard-head">🔒 Gebruik HTTPS voor Microfoon &amp; Stemprofiel</div>
            <div class="heard-body">Op onbeveiligde HTTP blokkeert je mobiele browser de microfoon en 64-D stemherkenning. Open <a href="${escapeHtml(secureHref)}" style="color:#7dd3fc; font-weight:700; text-decoration:underline;">${escapeHtml(secureHref)}</a> voor Eva’s volledige live stem!</div>
          `;
          stack.prepend(card);
        }
      }
      setInterval(pollBackgroundWorkReturns, 2500);
      setTimeout(pollBackgroundWorkReturns, 1500);

      let savedWake = null;
      try { savedWake = localStorage.getItem('eva_wake_sentinel_enabled'); } catch (_e) {}
      if (!isEmbeddedStage && (savedWake === '1' || (savedWake === null && isKioskMode))) {
        wakeSentinelEnabled = true;
        armWakeSentinelCapture().catch(() => {});
      }
      syncWakeSentinelUi();

      if (!d.wizard_completed) {
        wizardStep = d.ai_ready ? 2 : 1;
        openDrawer('wizard', wizardStep);
      }
      // Keep page load & reload completely silent and free of unsolicited welcome sentences!
    }
    boot();
  </script>
</body>
</html>
"""


MEMBER_WELCOME_HTML = """<!doctype html>
<html lang="nl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#050914" />
  <title>Welkom bij Eva</title>
  <script type="importmap">
    {
      "imports": {
        "three": "/internal/v1/appliance/stage-assets/three.module.min.js"
      }
    }
  </script>
  <style>
    :root {
      color-scheme: dark;
      --bg: #050914;
      --glass: rgba(12, 22, 44, 0.86);
      --border: rgba(148, 163, 184, 0.22);
      --accent: #38bdf8;
      --emerald: #10b981;
      --text: #f8fafc;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    html, body {
      margin: 0; padding: 0; width: 100vw; height: 100vh; height: 100dvh;
      overflow: hidden; background:
        radial-gradient(circle at 50% 34%, rgba(56, 189, 248, 0.20), transparent 55%),
        radial-gradient(circle at 50% 88%, rgba(16, 185, 129, 0.14), transparent 50%),
        var(--bg);
      color: var(--text);
      font-family: 'Inter', ui-sans-serif, system-ui, -apple-system, sans-serif;
    }
    #eva-canvas {
      position: fixed; inset: 0; width: 100vw; height: 100vh; height: 100dvh; z-index: 1;
    }
    .welcome-dock {
      position: fixed; left: 50%; transform: translateX(-50%);
      bottom: calc(12px + env(safe-area-inset-bottom, 0px));
      z-index: 15; width: min(500px, calc(100vw - 24px));
      padding: 15px 18px; border-radius: 22px;
      background: var(--glass); border: 1px solid var(--border);
      backdrop-filter: blur(20px); -webkit-backdrop-filter: blur(20px);
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.6);
      max-height: min(84dvh, calc(100dvh - 24px)); overflow-y: auto;
    }
    h1 { margin: 0 0 4px; font-size: 1.24rem; }
    .greet { font-size: 0.89rem; line-height: 1.44; color: #e2e8f0; margin-bottom: 10px; }
    .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 9px; }
    .chip {
      padding: 5px 10px; border-radius: 999px; border: 1px solid var(--border);
      background: rgba(15, 23, 42, 0.72); color: #cbd5e1; font-size: 0.77rem; cursor: pointer;
    }
    .chip.selected {
      border-color: var(--emerald); background: rgba(6, 78, 59, 0.65); color: #ecfdf5;
    }
    .wish-in {
      width: 100%; padding: 9px 12px; border-radius: 11px;
      border: 1px solid var(--border); background: rgba(2, 6, 23, 0.72);
      color: var(--text); font-size: 0.88rem; margin-bottom: 8px;
    }
    .row { display: flex; gap: 8px; align-items: center; }
    .btn-main {
      flex: 1; padding: 11px 15px; border-radius: 13px; border: none;
      background: linear-gradient(135deg, #38bdf8, #10b981);
      color: #04121f; font-weight: 700; font-size: 0.91rem; cursor: pointer;
      text-decoration: none; text-align: center; display: inline-block;
    }
    .btn-mic {
      padding: 9px 12px; border-radius: 12px; border: 1px solid rgba(56, 189, 248, 0.45);
      background: rgba(8, 47, 73, 0.65); color: #e0f2fe; font-weight: 600; font-size: 0.82rem; cursor: pointer;
    }
    .btn-mic.rec { border-color: #f43f5e; background: rgba(136, 19, 55, 0.75); color: #fff; }
  </style>
</head>
<body>
  <canvas id="eva-canvas"></canvas>

  <main class="welcome-dock" id="welcome-card">
    <h1 id="wlk-title">Even geduld…</h1>
    <div class="greet" id="wlk-greet">Eva stapt naar voren om je te begroeten…</div>

    <div id="wlk-interactive" hidden>
      <div style="margin-bottom:10px;">
        <button type="button" class="btn-mic" id="btn-hear" style="width:100%; margin-bottom:8px;">
          🔊 Laat Eva je hardop begroeten
        </button>
      </div>
      <div class="chips" id="wlk-chips"></div>
      <input type="text" class="wish-in" id="wlk-wish" placeholder="Of typ wat jij fijn vindt (bijv. humor, rusttijden, hobby's)…" />
      <div class="row" style="margin-bottom:10px;" id="voice-row">
        <button type="button" class="btn-mic" id="btn-wlk-voice" style="width:100%;">
          🎙️ Spreek 3 sec in zodat Eva jouw stem herkent
        </button>
      </div>
      <button type="button" class="btn-main" id="btn-wlk-done" style="width:100%;">
        ✨ Opslaan &amp; Open mijn Eva Pocket
      </button>
    </div>

    <div id="wlk-ready" hidden>
      <a href="#" class="btn-main" id="btn-open-pocket" style="width:100%;">
        🚀 Open mijn persoonlijke Eva Pocket
      </a>
    </div>
  </main>

  <script type="module">
    import * as THREE from 'three';
    import { GLTFLoader } from '/internal/v1/appliance/stage-assets/GLTFLoader.js';

    const $ = id => document.getElementById(id);
    const token = location.pathname.split('/').filter(Boolean).pop() || '';
    let recordedPcmB64 = '';
    let ttsSpeaking = false;

    (function init3D() {
      let renderer;
      try {
        renderer = new THREE.WebGLRenderer({ canvas: $('eva-canvas'), antialias: true, alpha: true });
      } catch (_e) { return; }
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.6));
      const scene = new THREE.Scene();
      const camera = new THREE.PerspectiveCamera(34, window.innerWidth / window.innerHeight, 0.1, 40);
      camera.position.set(0, 1.38, 2.65);
      scene.add(new THREE.HemisphereLight(0xbae6fd, 0x091326, 1.5));
      const key = new THREE.DirectionalLight(0xffffff, 1.85);
      key.position.set(1.5, 2.7, 2.5);
      scene.add(key);
      const rim = new THREE.DirectionalLight(0x10b981, 1.25);
      rim.position.set(-1.8, 2.0, -1.8);
      scene.add(rim);

      let root = null, floorY = 0.04;
      const bones = {}, rest = {}, jawMeshes = [];
      new GLTFLoader().load('/internal/v1/appliance/stage-assets/eva.glb', gltf => {
        root = gltf.scene;
        root.traverse(n => {
          if (n.isBone && n.name) { bones[n.name] = n; rest[n.name] = n.quaternion.clone(); }
          if (n.isSkinnedMesh && n.geometry?.attributes?.position) {
            const pos = n.geometry.attributes.position;
            const jaw = new Float32Array(pos.array.length);
            jaw.set(pos.array);
            for (let i = 0; i < pos.count; i++) {
              const x = pos.getX(i), y = pos.getY(i), z = pos.getZ(i);
              if (z > 0.08 && y >= 1.20 && y <= 1.315) {
                const w = Math.max(0, 1 - Math.abs(x) / 0.14) * Math.sin(Math.PI * Math.max(0, Math.min(1, (y - 1.20) / 0.115)));
                jaw[i * 3 + 1] = y - 0.017 * w;
              }
            }
            n.geometry.morphAttributes.position = [new THREE.BufferAttribute(jaw, 3)];
            n.updateMorphTargets();
            jawMeshes.push(n);
          }
        });
        const box = new THREE.Box3().setFromObject(root);
        root.scale.setScalar(1.68 / Math.max(box.getSize(new THREE.Vector3()).y, 0.01));
        floorY = -new THREE.Box3().setFromObject(root).min.y + 0.04;
        root.position.y = floorY + 0.12;
        scene.add(root);
      });

      const onResize = () => {
        renderer.setSize(window.innerWidth, window.innerHeight, false);
        const aspect = window.innerWidth / Math.max(1, window.innerHeight);
        camera.aspect = aspect;
        camera.position.z = aspect < 0.95 ? Math.min(4.28, 2.75 / Math.max(0.60, aspect * 1.12)) : 2.75;
        camera.position.y = aspect < 0.95 ? 1.29 : 1.36;
        camera.updateProjectionMatrix();
      };
      window.addEventListener('resize', onResize);
      onResize();
      camera.lookAt(0, 1.18, 0);

      const clock = new THREE.Clock();
      const eul = new THREE.Euler(), q = new THREE.Quaternion(), tq = new THREE.Quaternion();
      let waveEnd = performance.now() + 3500;
      function anim() {
        requestAnimationFrame(anim);
        const dt = Math.min(clock.getDelta(), 0.1), t = clock.elapsedTime;
        const open = ttsSpeaking ? Math.max(0.05, Math.abs(Math.sin(t * 12.5)) * 0.72) : 0;
        for (const m of jawMeshes) {
          if (m.morphTargetInfluences?.length) m.morphTargetInfluences[0] = open;
        }
        if (root) {
          const breath = Math.sin(t * 1.6) * 0.5 + 0.5;
          root.position.y = floorY + 0.10 + breath * 0.003;
          const pose = (nm, rx, ry, rz) => {
            if (!bones[nm]) return;
            eul.set(rx, ry, rz, 'XYZ'); q.setFromEuler(eul);
            tq.copy(rest[nm]).multiply(q);
            bones[nm].quaternion.slerp(tq, Math.min(1, dt * 6));
          };
          pose('Head', -0.16 + (ttsSpeaking ? -open * 0.05 : 0), Math.sin(t * 0.6) * 0.05, Math.sin(t * 0.4) * 0.02);
          if (performance.now() < waveEnd) {
            pose('RightArm', -0.55, 0.2, -0.85 + Math.sin(t * 9.0) * 0.2);
          } else {
            pose('RightArm', 0, 0, 0);
          }
        }
        renderer.render(scene, camera);
      }
      anim();
    })();

    let wlkAudioCtx = null, wlkSource = null;
    async function speakNl(text) {
      const clean = String(text || '').trim();
      if (!clean) return;
      try {
        if (wlkSource) { try { wlkSource.stop(); } catch (_e) {} wlkSource = null; }
        const res = await fetch('/internal/v1/appliance/living/speech', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: clean })
        });
        if (res.status === 200) {
          const buf = await res.arrayBuffer();
          if (buf.byteLength > 256) {
            if (!wlkAudioCtx) wlkAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
            if (wlkAudioCtx.state === 'suspended') await wlkAudioCtx.resume();
            const decoded = await wlkAudioCtx.decodeAudioData(buf);
            const src = wlkAudioCtx.createBufferSource();
            src.buffer = decoded;
            src.connect(wlkAudioCtx.destination);
            wlkSource = src;
            ttsSpeaking = true;
            src.onended = () => { ttsSpeaking = false; wlkSource = null; };
            src.start(0);
            return;
          }
        }
      } catch (_e) {}
    }

    async function record3sVoice() {
      const btn = $('btn-wlk-voice');
      btn.disabled = true;
      btn.classList.add('rec');
      btn.textContent = '🎙️ Zeg nu rustig: "Hoi Eva, ik ben het!" (3 sec)…';
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const src = ctx.createMediaStreamSource(stream);
        const proc = ctx.createScriptProcessor(4096, 1, 1);
        const chunks = [];
        let total = 0;
        const rate = ctx.sampleRate || 48000;
        proc.onaudioprocess = ev => {
          if (total >= 48000) return;
          const inp = ev.inputBuffer.getChannelData(0);
          const ratio = rate / 16000;
          const n = Math.floor(inp.length / ratio);
          const arr = new Int16Array(n);
          for (let i = 0; i < n; i++) {
            const s = Math.max(-1, Math.min(1, inp[Math.floor(i * ratio)]));
            arr[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
          }
          chunks.push(arr);
          total += n;
        };
        src.connect(proc);
        proc.connect(ctx.destination);
        await new Promise(r => setTimeout(r, 3100));
        proc.disconnect();
        await ctx.close();
        stream.getTracks().forEach(t => t.stop());

        const merged = new Int16Array(total);
        let off = 0;
        for (const c of chunks) { merged.set(c, off); off += c.length; }
        const bytes = new Uint8Array(merged.buffer);
        let bin = '';
        for (let i = 0; i < bytes.length; i += 0x8000) {
          bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
        }
        recordedPcmB64 = btoa(bin);
        btn.classList.remove('rec');
        btn.textContent = '✓ Stemgeluid vastgelegd (100% lokaal in huis)';
      } catch (_e) {
        btn.classList.remove('rec');
        btn.disabled = false;
        btn.textContent = '⚠️ Microfoon niet beschikbaar (je kunt gewoon doorgaan)';
      }
    }

    async function initWelcome() {
      const res = await fetch(`/internal/v1/appliance/welcome/${encodeURIComponent(token)}`);
      const d = await res.json();
      if (!res.ok) {
        $('wlk-title').textContent = 'Uitnodiging niet geldig';
        $('wlk-greet').textContent = d.detail || 'Vraag in huis even om een verse QR-code.';
        return;
      }
      $('wlk-title').textContent = `Hoi ${d.member_name}! 👋`;
      $('wlk-greet').textContent = d.greeting_text;
      $('wlk-interactive').hidden = false;
      if (d.role !== 'gezin') $('voice-row').style.display = 'none';

      const chipsEl = $('wlk-chips');
      (d.wish_chips || []).forEach(txt => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'chip';
        b.textContent = txt;
        b.onclick = () => {
          b.classList.toggle('selected');
          const picked = [...chipsEl.querySelectorAll('.chip.selected')].map(x => x.textContent);
          $('wlk-wish').value = picked.join('; ');
        };
        chipsEl.appendChild(b);
      });

      $('btn-hear').onclick = () => speakNl(d.greeting_text);
      $('btn-wlk-voice').onclick = record3sVoice;

      $('btn-wlk-done').onclick = async () => {
        const btn = $('btn-wlk-done');
        btn.disabled = true;
        btn.textContent = 'Je eigen Eva Pocket klaarmaken…';
        try {
          const r = await fetch(`/internal/v1/appliance/welcome/${encodeURIComponent(token)}/complete`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              wishes: $('wlk-wish').value.trim(),
              audio_pcm_b64: recordedPcmB64
            })
          });
          const out = await r.json();
          if (!r.ok) {
            $('wlk-greet').textContent = out.detail || 'Er ging iets mis.';
            btn.disabled = false;
            return;
          }
          $('wlk-greet').textContent = out.reply_text;
          speakNl(out.reply_text);
          $('wlk-interactive').hidden = true;
          $('wlk-ready').hidden = false;
          $('btn-open-pocket').href = out.pocket_path || out.pocket_url;
        } catch (_e) {
          btn.disabled = false;
          btn.textContent = '✨ Opslaan & Open mijn Eva Pocket';
        }
      };
    }

    initWelcome();
  </script>
</body>
</html>
"""


__all__ = ["IMMERSIVE_STAGE_HTML", "MEMBER_WELCOME_HTML"]
