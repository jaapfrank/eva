/* Generic `/wand` live-overlay & live camera stream slot (#324).
 * Zero external deps, safe DOM-only textContent rendering, SSE-first with
 * automatic fallback polling, clean stream teardown on dismiss or expiry.
 */
(function () {
  'use strict';
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  if (window.__evaWallOverlayInit) return;
  window.__evaWallOverlayInit = true;

  var OVERLAY_API = '/internal/v1/appliance/wall-dashboard/overlay';
  var SSE_API = '/internal/v1/appliance/wall-dashboard/overlay/events';
  var DISMISS_API = '/internal/v1/appliance/wall-dashboard/overlay/dismiss';
  var STREAM_API = '/internal/v1/appliance/wall-dashboard/camera-stream';

  var activeOverlay = null;
  var dismissedLocally = '';
  var countdownTimer = null;
  var pollTimer = null;
  var evtSource = null;
  var reconnectTimer = null;
  var rootEl = null;
  var imgEl = null;
  var titleEl = null;
  var subEl = null;
  var badgeEl = null;
  var timerEl = null;
  var barFillEl = null;
  var noticeEl = null;
  var statusEl = null;

  function ensureStyles() {
    if (document.getElementById('eva-wall-overlay-css')) return;
    var st = document.createElement('style');
    st.id = 'eva-wall-overlay-css';
    st.textContent =
      '#eva-wall-overlay{position:fixed;inset:0;z-index:95;display:none;flex-direction:column;' +
      'background:rgba(4,9,20,0.92);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);' +
      'color:#f8fafc;padding:20px;gap:14px;box-sizing:border-box;font-family:system-ui,-apple-system,sans-serif;}' +
      '#eva-wall-overlay.open{display:flex;}' +
      '.evo-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;}' +
      '.evo-head{display:flex;align-items:center;gap:12px;min-width:0;}' +
      '.evo-live{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:999px;' +
      'background:rgba(220,38,38,0.22);border:1px solid rgba(248,113,113,0.55);color:#fecaca;' +
      'font-weight:700;font-size:0.82rem;letter-spacing:0.06em;}' +
      '.evo-dot{width:8px;height:8px;border-radius:50%;background:#ef4444;box-shadow:0 0 8px #ef4444;}' +
      '.evo-title{font-size:1.35rem;font-weight:700;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}' +
      '.evo-sub{font-size:0.92rem;color:#cbd5e1;margin:2px 0 0;}' +
      '.evo-actions{display:flex;align-items:center;gap:12px;}' +
      '.evo-timer{font-variant-numeric:tabular-nums;font-size:0.95rem;color:#cbd5e1;padding:6px 12px;' +
      'border-radius:999px;background:rgba(30,41,59,0.8);border:1px solid rgba(148,163,184,0.25);}' +
      '.evo-close{min-height:46px;padding:0 20px;border-radius:14px;border:1px solid rgba(148,163,184,0.35);' +
      'background:rgba(30,41,59,0.92);color:#f8fafc;font-size:1rem;font-weight:600;cursor:pointer;}' +
      '.evo-close:active{transform:scale(0.98);}' +
      '.evo-stage{flex:1;min-height:0;position:relative;display:flex;align-items:center;justify-content:center;' +
      'border-radius:20px;overflow:hidden;background:#020617;border:1px solid rgba(148,163,184,0.22);}' +
      '.evo-img{width:100%;height:100%;object-fit:contain;display:none;}' +
      '.evo-img.visible{display:block;}' +
      '.evo-status{position:absolute;color:#cbd5e1;font-size:1rem;padding:12px 18px;border-radius:12px;' +
      'background:rgba(15,23,42,0.85);}' +
      '.evo-notice{display:none;max-width:720px;text-align:center;font-size:1.35rem;line-height:1.5;padding:28px;}' +
      '.evo-notice.visible{display:block;}' +
      '.evo-progress{height:5px;width:100%;border-radius:999px;background:rgba(148,163,184,0.22);overflow:hidden;}' +
      '.evo-progress-fill{height:100%;width:100%;background:linear-gradient(90deg,#38bdf8,#34d399);transition:width 0.35s linear;}';
    document.head.appendChild(st);
  }

  function ensureDom() {
    if (rootEl) return;
    ensureStyles();
    rootEl = document.createElement('div');
    rootEl.id = 'eva-wall-overlay';
    rootEl.setAttribute('role', 'dialog');
    rootEl.setAttribute('aria-modal', 'true');
    rootEl.setAttribute('aria-label', 'Eva live weergave');

    var bar = document.createElement('div');
    bar.className = 'evo-bar';

    var head = document.createElement('div');
    head.className = 'evo-head';

    badgeEl = document.createElement('span');
    badgeEl.className = 'evo-live';
    var dot = document.createElement('span');
    dot.className = 'evo-dot';
    badgeEl.appendChild(dot);
    badgeEl.appendChild(document.createTextNode('LIVE'));

    var titles = document.createElement('div');
    titleEl = document.createElement('div');
    titleEl.className = 'evo-title';
    subEl = document.createElement('div');
    subEl.className = 'evo-sub';
    titles.appendChild(titleEl);
    titles.appendChild(subEl);

    head.appendChild(badgeEl);
    head.appendChild(titles);

    var actions = document.createElement('div');
    actions.className = 'evo-actions';
    timerEl = document.createElement('span');
    timerEl.className = 'evo-timer';
    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'evo-close';
    closeBtn.textContent = 'Terug naar bord';
    closeBtn.addEventListener('click', function () { dismissOverlay(true); });
    actions.appendChild(timerEl);
    actions.appendChild(closeBtn);

    bar.appendChild(head);
    bar.appendChild(actions);

    var stage = document.createElement('div');
    stage.className = 'evo-stage';

    statusEl = document.createElement('div');
    statusEl.className = 'evo-status';
    statusEl.textContent = 'Live videobeeld verbinden...';

    imgEl = document.createElement('img');
    imgEl.className = 'evo-img';
    imgEl.alt = 'Live camerabeeld';
    imgEl.addEventListener('load', function () {
      if (statusEl) statusEl.style.display = 'none';
    });
    imgEl.addEventListener('error', function () {
      if (!activeOverlay || activeOverlay.kind !== 'live_camera') return;
      if (statusEl) {
        statusEl.textContent = 'Live videostream tijdelijk niet beschikbaar.';
        statusEl.style.display = 'block';
      }
    });

    noticeEl = document.createElement('div');
    noticeEl.className = 'evo-notice';

    stage.appendChild(statusEl);
    stage.appendChild(imgEl);
    stage.appendChild(noticeEl);

    var prog = document.createElement('div');
    prog.className = 'evo-progress';
    barFillEl = document.createElement('div');
    barFillEl.className = 'evo-progress-fill';
    prog.appendChild(barFillEl);

    rootEl.appendChild(bar);
    rootEl.appendChild(stage);
    rootEl.appendChild(prog);
    document.body.appendChild(rootEl);

    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && activeOverlay) dismissOverlay(true);
    });
  }

  var BLANK_GIF = 'data:image/gif;base64,R0lGODlhAQABAAAAACw=';

  function teardownStream() {
    if (imgEl) {
      imgEl.classList.remove('visible');
      imgEl.src = BLANK_GIF;
      imgEl.removeAttribute('src');
    }
    if (countdownTimer) {
      clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function closeLocalOverlay() {
    teardownStream();
    activeOverlay = null;
    if (rootEl) rootEl.classList.remove('open');
  }

  function dismissOverlay(notifyServer) {
    var oid = activeOverlay ? activeOverlay.overlay_id : '';
    if (oid) dismissedLocally = oid;
    closeLocalOverlay();
    if (notifyServer && oid) {
      try {
        fetch(DISMISS_API, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ overlay_id: oid }),
        }).catch(function () {});
      } catch (_) {}
    }
  }

  function wakeScreensaverIfNeeded(ov) {
    if (!ov || !ov.wake_screensaver) return;
    var ss = document.getElementById('screensaver');
    if (ss && ss.classList.contains('open')) {
      try { ss.click(); } catch (_) {}
      ss.classList.remove('open');
    }
  }

  function updateCountdown() {
    if (!activeOverlay) return;
    var nowMs = Date.now();
    var leftSec = Math.max(0, Math.ceil((activeOverlay._expiresAtMs - nowMs) / 1000));
    if (timerEl) timerEl.textContent = leftSec + 's';
    var total = Math.max(1, Number(activeOverlay.duration_seconds) || 45);
    var pct = Math.max(0, Math.min(100, (leftSec / total) * 100));
    if (barFillEl) barFillEl.style.width = pct.toFixed(1) + '%';
    if (leftSec <= 0) {
      closeLocalOverlay();
    }
  }

  function applyOverlay(ov) {
    if (!ov || !ov.active || !ov.overlay_id) {
      if (activeOverlay) closeLocalOverlay();
      return;
    }
    if (dismissedLocally && dismissedLocally === ov.overlay_id) return;
    if (activeOverlay && activeOverlay.overlay_id === ov.overlay_id) return;

    ensureDom();
    teardownStream();
    wakeScreensaverIfNeeded(ov);

    var rem = Math.max(1, Number(ov.remaining_seconds || ov.duration_seconds) || 45);
    activeOverlay = Object.assign({}, ov, { _expiresAtMs: Date.now() + rem * 1000 });

    titleEl.textContent = String(ov.title || 'Live weergave');
    subEl.textContent = String(ov.subtitle || '');

    if (ov.kind === 'live_camera' && ov.camera_entity_id) {
      badgeEl.style.display = 'inline-flex';
      noticeEl.classList.remove('visible');
      statusEl.textContent = 'Live videobeeld verbinden...';
      statusEl.style.display = 'block';
      imgEl.classList.add('visible');
      imgEl.src =
        STREAM_API +
        '?entity_id=' +
        encodeURIComponent(ov.camera_entity_id) +
        '&ovl=' +
        encodeURIComponent(ov.overlay_id);
    } else {
      badgeEl.style.display = 'none';
      statusEl.style.display = 'none';
      imgEl.classList.remove('visible');
      noticeEl.textContent = String(ov.subtitle || ov.title || '');
      noticeEl.classList.add('visible');
    }

    rootEl.classList.add('open');
    updateCountdown();
    countdownTimer = setInterval(updateCountdown, 300);
  }

  function pollOnce() {
    if (document.hidden) return;
    fetch(OVERLAY_API, { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return;
        applyOverlay(data.overlay || null);
      })
      .catch(function () {});
  }

  function startFallbackPolling() {
    if (pollTimer) return;
    pollOnce();
    pollTimer = setInterval(pollOnce, 3000);
  }

  function stopFallbackPolling() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function connectSse() {
    if (typeof EventSource === 'undefined') {
      startFallbackPolling();
      return;
    }
    if (evtSource) {
      try { evtSource.close(); } catch (_) {}
      evtSource = null;
    }
    try {
      evtSource = new EventSource(SSE_API, { withCredentials: true });
      evtSource.addEventListener('overlay', function (ev) {
        stopFallbackPolling();
        try {
          var payload = JSON.parse(ev.data || '{}');
          applyOverlay(payload.overlay || null);
        } catch (_) {}
      });
      evtSource.onerror = function () {
        try { evtSource.close(); } catch (_) {}
        evtSource = null;
        startFallbackPolling();
        if (!reconnectTimer) {
          reconnectTimer = setTimeout(function () {
            reconnectTimer = null;
            if (!document.hidden) connectSse();
          }, 8000);
        }
      };
    } catch (_) {
      startFallbackPolling();
    }
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) {
      closeLocalOverlay();
      if (evtSource) {
        try { evtSource.close(); } catch (_) {}
        evtSource = null;
      }
    } else {
      pollOnce();
      connectSse();
    }
  });

  window.addEventListener('pagehide', function () {
    teardownStream();
    if (evtSource) {
      try { evtSource.close(); } catch (_) {}
      evtSource = null;
    }
  });

  window.__evaWallOverlay = {
    applyOverlay: applyOverlay,
    dismissOverlay: dismissOverlay,
    getActive: function () { return activeOverlay; },
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', connectSse);
  } else {
    connectSse();
  }
})();
