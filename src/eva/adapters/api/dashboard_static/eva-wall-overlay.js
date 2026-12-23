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
  var videoEl = null, stopLocal = null, watchImage = null;
  var packaged = (document.currentScript && document.currentScript.src || '').includes('/wall-assets/');
  function report(event, id) {
    fetch('/internal/v1/appliance/wall-dashboard/display-status', {
      method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({event:event,overlay_id:id})
    }).catch(function () {});
  }

  function openLocalCamera(video, overlayId, onPlaying, onFailure) {
    const controller = new AbortController();
    let pc, track, stream, frame, stopped = false, playing = false;
    let timer = setTimeout(fail, 5000);

    function stop() {
      if (stopped) return;
      stopped = true;
      clearTimeout(timer);
      controller.abort();
      if (frame != null && video.cancelVideoFrameCallback) video.cancelVideoFrameCallback(frame);
      video.onplaying = video.ontimeupdate = video.onerror = video.onended = null;
      if (stream) stream.oninactive = null;
      if (track) {
        track.onended = track.onmute = null;
        track.stop();
      }
      if (pc) {
        pc.ontrack = pc.onconnectionstatechange = pc.oniceconnectionstatechange = null;
        pc.close();
      }
      video.srcObject = null;
    }
    function fail() {
      if (stopped) return;
      stop();
      onFailure();
    }
    function progress() {
      if (stopped) return;
      clearTimeout(timer);
      timer = setTimeout(fail, 5000); // Detect a frozen stream too.
      if (video.requestVideoFrameCallback) frame = video.requestVideoFrameCallback(progress);
      if (!playing) {
        playing = true;
        onPlaying();
      }
    }
    function receive(event) {
      if (stopped || track || event.track.kind !== 'video') return;
      try {
        track = event.track;
        track.onended = track.onmute = fail;
        stream = (event.streams && event.streams[0]) || new MediaStream([track]);
        stream.oninactive = video.onerror = video.onended = fail;
        video.srcObject = stream;
        if (video.requestVideoFrameCallback) frame = video.requestVideoFrameCallback(progress);
        else {
          video.onplaying = () => { if (video.videoWidth > 0 && video.videoHeight > 0) progress(); };
          video.ontimeupdate = () => { if (playing) progress(); };
        }
        var start = video.play(); if (start) start.catch(fail);
      } catch { fail(); }
    }
    async function connect() {
      video.muted = video.autoplay = video.playsInline = true;
      pc = new RTCPeerConnection({ iceServers: [] });
      pc.addTransceiver('video', { direction: 'recvonly' });
      pc.ontrack = receive;
      pc.onconnectionstatechange = pc.oniceconnectionstatechange = () => {
        const lost = ['failed', 'disconnected', 'closed'];
        if (lost.includes(pc.connectionState) || lost.includes(pc.iceConnectionState)) fail();
      };
      const offer = await pc.createOffer();
      if (stopped) return;
      const body = JSON.stringify({ offer: offer.sdp, overlay_id: overlayId });
      await pc.setLocalDescription(offer);
      if (stopped) return;
      const response = await fetch('/internal/v1/appliance/wall-dashboard/camera-offer', {
        method: 'POST', credentials: 'same-origin', redirect: 'error', signal: controller.signal,
        headers: { 'Content-Type': 'application/json' }, body
      });
      if (stopped || !response.ok) return fail();
      const { answer, candidates } = await response.json();
      if (stopped || typeof answer !== 'string' || !answer.trim() || !Array.isArray(candidates)) return fail();
      await pc.setRemoteDescription({ type: 'answer', sdp: answer });
      for (const candidate of candidates) {
        if (stopped) return;
        await pc.addIceCandidate(candidate);
      }
    }
    connect().catch(fail);
    return stop;
  }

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
      '#eva-wall-overlay{position:fixed;inset:0;z-index:10001;display:none;flex-direction:column;' +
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
    videoEl = document.createElement('video');
    videoEl.className = 'evo-img';
    stage.appendChild(videoEl);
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
    if (stopLocal) stopLocal();
    stopLocal = null;
    clearInterval(watchImage);
    watchImage = null;
    if (videoEl) videoEl.classList.remove('visible');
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
    closeLocalOverlay();
    wakeScreensaverIfNeeded(ov);

    var rem = Math.max(1, Number(ov.remaining_seconds || ov.duration_seconds) || 45);
    activeOverlay = Object.assign({}, ov, { _expiresAtMs: Date.now() + rem * 1000 });

    titleEl.textContent = String(ov.title || 'Live weergave');
    subEl.textContent = String(ov.subtitle || '');

    if (ov.kind === 'media') {
      if (!window.EvaDisplayNative || !window.EvaDisplayNative.openMedia ||
          !/^youtube:[a-zA-Z0-9_-]{11}$/.test(ov.media_ref)) {
        report('media-error-0', ov.overlay_id);
        closeLocalOverlay();
        return;
      }
      var nativePlayer = window.EvaDisplayNative;
      stopLocal = function () { nativePlayer.closeMedia(ov.overlay_id); };
      nativePlayer.openMedia(ov.overlay_id, ov.media_ref.slice(8), ov.muted !== false);
      countdownTimer = setInterval(updateCountdown, 500);
      return;
    }
    if (ov.kind === 'live_camera' && ov.camera_entity_id) {
      badgeEl.style.display = 'inline-flex';
      noticeEl.classList.remove('visible');
      statusEl.textContent = 'Live videobeeld verbinden...';
      statusEl.style.display = 'block';
      var current = activeOverlay;
      videoEl.classList.add('visible');
      stopLocal = openLocalCamera(videoEl, ov.overlay_id, function () {
        if (activeOverlay !== current || document.hidden) return;
        statusEl.style.display = 'none';
        report('direct-video', ov.overlay_id);
      }, function () {
        if (activeOverlay !== current || document.hidden) return;
        videoEl.classList.remove('visible');
        imgEl.classList.add('visible');
        imgEl.src = STREAM_API + '?entity_id=' + encodeURIComponent(ov.camera_entity_id)
          + '&ovl=' + encodeURIComponent(ov.overlay_id);
        watchImage = setInterval(function () {
          if (current === activeOverlay && !document.hidden && imgEl.naturalWidth > 1) {
            clearInterval(watchImage);
            statusEl.style.display = 'none';
            report('relay-image', ov.overlay_id);
          }
        }, 200);
      });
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
    var timer = pollTimer;
    fetch(OVERLAY_API, { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : {}; })
      .then(function (data) {
        if (!data || document.hidden || timer !== pollTimer) return;
        applyOverlay(data.overlay || null);
      })
      .catch(function () {});
  }

  function startPolling() {
    if (pollTimer || evtSource || document.hidden) return;
    if (packaged && typeof EventSource === 'function') {
      var channel = evtSource = new EventSource(SSE_API);
      channel.addEventListener('overlay', function (e) {
        if (channel !== evtSource || document.hidden) return;
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
        applyOverlay(JSON.parse(e.data).overlay || null);
      });
      channel.onerror = function () {
        if (channel !== evtSource) return;
        if (channel.readyState === EventSource.CONNECTING) {
          if (!reconnectTimer) reconnectTimer = setTimeout(closeLocalOverlay, 3000);
          return;
        }
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
        closeLocalOverlay();
        channel.close();
        evtSource = null;
        pollTimer = setInterval(pollOnce, 1000);
        pollOnce();
      };
      return;
    }
    pollTimer = setInterval(pollOnce, 1000);
    pollOnce();
  }

  function stopPolling() {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    if (evtSource) evtSource.close();
    evtSource = null;
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) {
      closeLocalOverlay();
      stopPolling();
    } else {
      startPolling();
    }
  });

  function registerPlayer() {
    if (!document.hidden && window.EvaDisplayNative && window.EvaDisplayNative.openMedia) {
      report('media-ready', '');
    }
  }
  registerPlayer();
  if (window.EvaDisplayNative && window.EvaDisplayNative.openMedia) {
    setInterval(registerPlayer, 25000);
    document.addEventListener('visibilitychange', registerPlayer);
  }
  if (packaged) report('local-dashboard');
  window.addEventListener('pageshow', startPolling);
  window.addEventListener('pagehide', function () {
    closeLocalOverlay();
    stopPolling();
  });

  window.__evaWallOverlay = {
    mediaState: function (id, state) {
      if (!activeOverlay || activeOverlay.kind !== 'media' || id !== activeOverlay.overlay_id) return;
      if (state === 'closed') dismissOverlay(true);
      else report('media-' + state, id);
    },
    applyOverlay: applyOverlay,
    dismissOverlay: dismissOverlay,
    getActive: function () { return activeOverlay; },
    sseEndpoint: SSE_API,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startPolling);
  } else {
    startPolling();
  }
})();
