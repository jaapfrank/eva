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
