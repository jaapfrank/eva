'use strict';

function makePicker(render, save, onError) {
  let busy = false;
  let pending;

  async function flush() {
    busy = true;
    try {
      while (pending) {
        const { value } = pending;
        pending = undefined;
        try {
          await save(value);
        } catch (error) {
          onError?.(error, value);
        }
      }
    } finally {
      busy = false;
      if (pending) void flush();
    }
  }

  return function pick(value) {
    render(value);
    pending = { value };
    if (!busy) void flush();
  };
}

const renderedCards = new Map();
function applyPresentation(card, item, board) {
  function refresh() { styleCard(card, item, board); }
  refresh();
  if (item.presentation && typeof MutationObserver !== 'undefined') {
    new MutationObserver(refresh).observe(card, {childList:true, subtree:true});
  }
}

function styleCard(card, item, board) {
  const counts = [];
  for (const [selector, style] of Object.entries(item.presentation || {})) {
    try {
      const nodes = card.querySelectorAll(selector);
      for (const el of nodes) {
        for (const [name, value] of Object.entries(style)) el.style.setProperty(name, value);
      }
      counts.push(nodes.length);
    } catch (_) {
      counts.push(-1);
    }
  }
  if (!window.EvaDisplayNative || !item.presentation_id) return;
  const widget = item.type, revision = item.presentation_id;
  const body = JSON.stringify({board, widget, revision, counts});
  if (renderedCards.get(widget) === body) return;
  requestAnimationFrame(async () => {
    if (!card.isConnected || window.evaWallPrivate || renderedCards.get(widget) === body) return;
    try {
      const response = await fetch('/internal/v1/appliance/wall-dashboard/render', {
        method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body
      });
      if (response.ok && (await response.json()).ok) renderedCards.set(widget, body);
    } catch (_) { /* Retry on the next render. */ }
  });
}

// Keep only a temporary view preference. Events and guest state always come
// from the newest board snapshot. Never replace those with a settings response.
function calendarViews() {
  let local = null;
  let revision = 0;
  const pick = makePicker(choice => {
    local = choice;
    choice.redraw();
  }, async choice => {
    if (choice !== local) return;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch('/internal/v1/appliance/wall-dashboard/config', {
        method: 'POST', credentials: 'same-origin', signal: controller.signal,
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({board: choice.board, calendar_view: choice.view})
      });
      if (!response.ok) throw Error('view');
      const saved = (await response.json()).config;
      if (saved?.calendar_view !== choice.view) throw Error('view');
      if (choice === local) choice.savedAt = ++revision;
    } finally {
      clearTimeout(timeout);
    }
  }, (_, choice) => {
    if (choice !== local) return;
    choice.unsaved = true;
    choice.redraw();
  });
  return {
    applyPresentation,
    revision: () => revision,
    observe(board, guest, started) {
      if (local && (guest || local.board !== board || (local.savedAt !== undefined && started >= local.savedAt))) local = null;
    },
    current: board => local?.board === board ? local : null,
    choose: (board, view, redraw) => pick({board, view, redraw}),
    hint(host) {
      const note = document.createElement('span');
      note.setAttribute('role','status');
      note.textContent = 'Opslaan niet bevestigd. Tik opnieuw om op te slaan.';
      host.appendChild(note);
    }
  };
}

if (typeof window !== 'undefined') window.evaWallViews = calendarViews();
if (typeof module !== 'undefined') module.exports = {makePicker, calendarViews};
