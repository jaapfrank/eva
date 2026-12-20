"""Inline room controls for the existing paired family wall page."""

WALL_LIGHT_ROOMS_JS = r"""
  const openWallRooms = new Set();
  let wallLightBusy = false;
  let wallLightNotice = { board: '', text: '', until: 0 };

  async function setWallLight(board, target, label) {
    if (wallLightBusy) return;
    wallLightBusy = true;
    const note = (text) => { wallLightNotice = {board, text, until: Date.now() + 15000}; };
    note(label + ' controleren…');
    renderAll();
    try {
      const res = await fetch('/internal/v1/appliance/wall-dashboard/ha-toggle', {
        method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({board, ...target})
      });
      const data = await res.json();
      if (snapshot.active_board !== board) return;
      if (data.snapshot && data.snapshot.active_board === board) snapshot = data.snapshot;
      note(label + ' · ' + (data.notice || data.detail || 'Geen bevestiging ontvangen.'));
    } catch (_) {
      note(label + ' · Geen bevestiging ontvangen. Controleer de stand.');
    } finally {
      wallLightBusy = false;
      renderAll();
    }
  }

  function renderHomeStatusWidget(card, wItem, icon) {
    const ha = snapshot.home_assistant || {};
    const board = snapshot.active_board || activeBoardQuery || 'gezin';
    function add(parent, tag, klass, text) {
      const node = document.createElement(tag);
      node.className = klass;
      if (text) node.textContent = text;
      parent.appendChild(node);
      return node;
    }
    const header = add(card, 'div', 'widget-head');
    add(header, 'div', 'widget-title', icon + ' ' + wItem.title);
    if (!ha.connected) {
      add(card, 'div', 'cal-empty', 'Home Assistant is niet verbonden.');
      return;
    }
    // Filter the presentation only. Offline lights still belong to a room.
    const rooms = (ha.rooms || []).filter(room => Array.isArray(room.lights) && room.lights.length);
    const count = rooms.filter((room) => room.room_key).length;
    if (count) add(header, 'span', 'check-meta', count === 1 ? '1 kamer' : count + ' kamers');
    const status = add(card, 'div', 'check-meta');
    status.setAttribute('role', 'status');
    if (wallLightNotice.board === board && wallLightNotice.until > Date.now()) {
      status.textContent = wallLightNotice.text;
    } else if (ha.registry_available === false) {
      status.textContent = 'Kamerindeling niet beschikbaar. Alleen de lampstatus is zichtbaar.';
    } else if (!ha.allow_effects) {
      status.textContent = 'Bediening staat uit.';
    }
    const grid = add(card, 'div', 'ha-grid');
    grid.style.alignItems = 'start';
    function button(parent, text, label, params, disabled) {
      const b = add(parent, 'button', 'btn btn-sm', text);
      b.type = 'button';
      b.style.flex = '1';
      b.style.minHeight = '40px';
      b.disabled = disabled || wallLightBusy || !ha.allow_effects;
      b.setAttribute('aria-label', label + ' ' + text.toLowerCase());
      b.onclick = () => setWallLight(board, params, label);
    }
    for (const room of rooms) {
      const group = add(grid, 'section', 'ha-tile' + (room.on ? ' is-on' : ''));
      group.style.cursor = 'default';
      const total = room.lights.length;
      const title = add(group, 'strong', 'ha-tile-name', room.label);
      title.style.whiteSpace = 'normal';
      title.style.overflowWrap = 'anywhere';
      const live = total - room.offline;
      add(group, 'span', 'ha-tile-state',
        room.on + ' van ' + total + ' aan' + (room.offline ? ' · ' + room.offline + ' offline' : ''));
      if (room.room_key) {
        const actions = add(group, 'div', 'pill-row');
        button(actions, 'Aan', room.label, {room_key: room.room_key, desired: 'on'}, room.on === live);
        button(actions, 'Uit', room.label, {room_key: room.room_key, desired: 'off'}, !room.on);
      }
      const details = add(group, 'details', '');
      const key = board + '/' + room.room_key;
      details.open = openWallRooms.has(key);
      const summary = add(details, 'summary', 'check-meta', 'Losse lampen');
      summary.style.cursor = 'pointer';
      summary.style.padding = '8px 0';
      details.ontoggle = () => {
        if (details.open) openWallRooms.add(key); else openWallRooms.delete(key);
      };
      for (const lamp of room.lights) {
        const row = add(details, 'div', 'pill-row');
        row.style.paddingTop = '6px';
        const text = add(row, 'span', 'check-meta', lamp.label);
        text.style.overflowWrap = 'anywhere';
        if (lamp.state === 'unavailable') add(row, 'span', 'check-meta', 'Offline');
        else button(row, lamp.state === 'on' ? 'Zet uit' : 'Zet aan', lamp.label,
          {entity_id: lamp.entity_id, desired: lamp.state === 'on' ? 'off' : 'on'}, !ha.registry_available);
      }
    }
    for (const c of ha.controls || []) {
      if (c.domain === 'light' && ha.rooms) continue;
      const row = add(grid, 'div', 'ha-tile' + (c.state === 'on' ? ' is-on' : ''));
      add(row, 'strong', 'ha-tile-name', c.label);
      const scene = c.domain === 'scene';
      button(row, scene ? 'Activeer scène' : c.state === 'on' ? 'Zet uit' : 'Zet aan', c.label,
        {entity_id: c.entity_id, desired: !scene && c.state === 'on' ? 'off' : 'on'},
        !scene && !['on', 'off'].includes(c.state));
    }
    if (!grid.children.length) add(card, 'div', 'cal-empty', 'Geen kamers of lampen gevonden.');
  }
"""
