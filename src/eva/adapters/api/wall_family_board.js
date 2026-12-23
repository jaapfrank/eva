  function renderNotesWidget(card, wItem, icon) {
    const pinned = snapshot.family_board?.pinned_note || {};
    const text = pinned.text || 'Tik om een gezinsnotitie neer te zetten of vraag het aan Eva.';
    card.innerHTML = `<div class="widget-head"><div class="widget-title">${icon} ${escapeHtml(wItem.title)}</div></div>`;
    const box = document.createElement('div');
    box.className = 'note-box';
    box.textContent = text;
    card.appendChild(box);

    const form = document.createElement('form');
    form.className = 'inline-form';
    form.innerHTML = `<input class="input" placeholder="Nieuwe notitie…" /><button class="btn btn-sm" type="submit">Bewaar</button>`;
    form.onsubmit = async (e) => {
      e.preventDefault();
      const inp = form.querySelector('input');
      const val = (inp.value || '').trim();
      if (!val) return;
      inp.value = '';
      await mutateFamilyBoard({ kind: 'note', text: val, for_whom: 'Gezin' });
    };
    card.appendChild(form);
  }

    function renderGroceriesWidget(card, wItem, icon) {
    const items = snapshot.family_board?.groceries || [];
    card.innerHTML = `<div class="widget-head"><div class="widget-title">${icon} ${escapeHtml(wItem.title)} (${items.filter((x) => !x.done).length})</div></div>`;
    const list = document.createElement('div');
    list.className = 'check-list';
    const board = snapshot.family_board || {};
    const editable = Boolean(board.contract) && board.grocery_writable !== false;
    if (board.grocery_source === 'home_assistant') {
      const source = document.createElement('div');
      source.className = 'check-meta';
      source.textContent = board.grocery_error || (editable ? 'Home Assistant' : 'Home Assistant · alleen lezen');
      card.appendChild(source);
    }
    if (!items.length && !board.grocery_error) list.innerHTML = '<div class="cal-empty">Boodschappenlijst is leeg.</div>';
    items.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'check-row' + (item.done ? ' done' : '');
      row.innerHTML = `<label class="check-label"><input type="checkbox" aria-label="Afvinken: ${escapeHtml(item.label)}"> ${escapeHtml(item.label)}</label><span class="check-meta">${escapeHtml(item.detail || '')}</span><button type="button" class="btn btn-sm" aria-label="Verwijder: ${escapeHtml(item.label)}">Verwijder</button>`;
      const check = row.querySelector('input'), remove = row.querySelector('button');
      check.checked = Boolean(item.done);
      check.disabled = remove.disabled = !editable;
      check.onchange = async () => {
        check.disabled = remove.disabled = true;
        await mutateFamilyBoard({ op: 'toggle_grocery', id: item.id, done: check.checked });
        check.checked = Boolean(item.done); check.disabled = remove.disabled = false;
      };
      remove.onclick = async () => {
        check.disabled = remove.disabled = true;
        await mutateFamilyBoard({ op: 'remove_grocery', id: item.id });
        check.disabled = remove.disabled = false;
      };
      list.appendChild(row);
    });
    card.appendChild(list);
    if (!editable) return;
    const form = document.createElement('form');
    form.className = 'inline-form';
    form.innerHTML = `<input class="input" placeholder="Boodschap toevoegen…" /><button class="btn btn-primary btn-sm" type="submit">+</button>`;
    form.onsubmit = async (e) => {
      e.preventDefault();
      const inp = form.querySelector('input'), val = inp.value.trim(), submit = form.querySelector('button');
      if (!val || submit.disabled) return;
      submit.disabled = true;
      if (await mutateFamilyBoard({ kind: 'grocery', text: val, for_whom: 'Gezin' })) inp.value = '';
      submit.disabled = false;
    };
    card.appendChild(form);
  }

  async function mutateFamilyBoard(payload) {
    try {
      const res = await fetch('/internal/v1/appliance/living/family-board', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      const data = await res.json();
      if (!res.ok || !data.ok) { showEvaReply(data.message_nl || data.detail || 'Wijziging niet opgeslagen.'); return false; }
      await fetchSnapshot(true);
      return true;
    } catch (_err) { showEvaReply('Wijziging niet bevestigd. Controleer de verbinding.'); return false; }
  }

  function renderCalmProactiveCards() {
    let host = document.getElementById('eva-calm-cards');
    const alerts = Array.isArray(snapshot && snapshot.proactive_alerts)
      ? snapshot.proactive_alerts.filter((a) => a && (a.kind === 'escalation_card' || a.kind === 'safety_override' || (Array.isArray(a.actions) && a.actions.length)))
      : [];
    if (!alerts.length) {
      if (host) host.remove();
      return;
    }
    if (!host) {
      host = document.createElement('div');
      host.id = 'eva-calm-cards';
      host.setAttribute('aria-live', 'polite');
      host.style.cssText = 'position:fixed;right:18px;bottom:84px;z-index:85;display:flex;flex-direction:column;gap:10px;max-width:360px;width:calc(100vw - 36px);';
      document.body.appendChild(host);
    }
    host.innerHTML = '';
    alerts.slice(-3).forEach((a) => {
      const nid = String(a.notification_id || a.id || '');
      const card = document.createElement('div');
      const isSafety = a.tier === 4 || a.kind === 'safety_override';
      card.style.cssText = `background:${isSafety ? 'rgba(127,29,29,0.95)' : 'rgba(15,23,42,0.92)'};border:1px solid ${isSafety ? 'rgba(248,113,113,0.85)' : 'rgba(148,163,184,0.35)'};border-radius:16px;padding:12px 14px;color:#f8fafc;box-shadow:0 10px 28px rgba(0,0,0,0.45);backdrop-filter:blur(10px);`;
      const titleEl = document.createElement('div');
      titleEl.style.cssText = 'font-weight:600;font-size:14px;margin-bottom:4px;';
      titleEl.textContent = (isSafety ? '⚠️ ' : '✨ ') + String(a.title || 'Eva');
      const bodyEl = document.createElement('div');
      bodyEl.style.cssText = 'font-size:13px;line-height:1.35;color:rgba(241,245,249,0.92);margin-bottom:10px;';
      bodyEl.textContent = String(a.text || '');
      card.appendChild(titleEl);
      card.appendChild(bodyEl);
      const actions = Array.isArray(a.actions) && a.actions.length ? a.actions : [
        { action: 'execute', label: 'Uitvoeren' },
        { action: 'snooze', label: 'Niet nu' },
        { action: 'mute', label: 'Niet meer melden' },
      ];
      const row = document.createElement('div');
      row.style.cssText = 'display:flex;flex-wrap:wrap;gap:6px;';
      actions.forEach((chip) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn btn-sm' + (chip.action === 'execute' ? ' btn-primary' : '');
        btn.textContent = String(chip.label || chip.action || '');
        btn.onclick = async () => {
          btn.disabled = true;
          try {
            const res = await fetch('/internal/v1/appliance/wall-dashboard/proactive/action', {
              method: 'POST',
              credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ notification_id: nid, action: chip.action }),
            });
            const data = await res.json();
            if (data && data.message_nl) showEvaReply(data.message_nl);
            if (res.ok && data && data.ok) {
              card.remove();
              await fetchSnapshot(true);
            } else {
              btn.disabled = false;
            }
          } catch (_err) {
            btn.disabled = false;
            showEvaReply('Actie niet bevestigd.');
          }
        };
        row.appendChild(btn);
      });
      card.appendChild(row);
      host.appendChild(card);
    });
  }
