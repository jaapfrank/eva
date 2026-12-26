"""Small separate content-safe preview on the existing local owner conversation."""

AGENTMAIL_REVIEW_CLIENT = r"""
(() => {
  const chat = document.getElementById('chat');
  if (!chat) return;
  const panel = document.createElement('details');
  const summary = document.createElement('summary'); summary.textContent = 'Eva’s e-mailconcept';
  const display = document.createElement('section');
  panel.append(summary, display); chat.before(panel);
  const message = (text) => {
    const row = document.createElement('p'); row.textContent = text; display.append(row); return row;
  };
  const button = (text, run) => {
    const element = document.createElement('button'); element.type = 'button'; element.textContent = text;
    element.addEventListener('click', run); display.append(element); return element;
  };
  let busy = false, generation = 0, timer;
  // Retain only the opaque reference in this page until the outcome is known.
  let pending = null;
  function clear() {
    generation++;
    clearTimeout(timer);
    display.replaceChildren();
  }
  function conceal() {
    clear();
    panel.open = false;
  }
  async function checkPrivacy(epoch, id) {
    if (epoch !== generation || !panel.open) return;
    try {
      const probe = await fetch('/internal/v1/dashboard/work/mail_review', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        signal: AbortSignal.timeout(3000), headers: {'Content-Type':'application/json'},
        body: JSON.stringify({operation: 'privacy', draft_id: id}),
      });
      if (!probe.ok || (await probe.json()).state !== 'private') throw new Error();
      return epoch === generation && panel.open && !document.hidden;
    } catch { if (epoch === generation) conceal(); }
  }
  function monitor(epoch, id) {
    timer = setTimeout(async () => {
      if (await checkPrivacy(epoch, id)) monitor(epoch, id);
    }, 3000);
  }
  async function call(operation, data = {}) {
    if (busy || !panel.open || document.hidden) return;
    if (operation === 'approve') pending = data.draft_id;
    if (operation === 'approve' || operation === 'cancel') clear();
    const epoch = generation;
    // A newer draft may have arrived while this response was in flight.
    const recheck = data.draft_id ? () => call('status', {draft_id: data.draft_id}) : open;
    busy = true;
    [...display.querySelectorAll('button')].forEach(element => { element.disabled = true; });
    try {
      const result = await fetch('/internal/v1/dashboard/work/mail_review', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({operation, ...data}),
      });
      if (!result.ok) throw new Error();
      const responseData = await result.json();
      if (data.draft_id && responseData.draft_id !== data.draft_id && responseData.state !== 'unavailable') throw new Error();
      if (responseData.state === 'accepted' && !responseData.message_id?.trim()) throw new Error();
      if (epoch !== generation || !panel.open || document.hidden) return;
      clear();
      const current = generation;
      if (pending && responseData.draft_id === pending
          && ['accepted', 'rejected', 'recipient_suppressed', 'cancelled', 'expired', 'source_unverified'].includes(responseData.state)) pending = null;
      if (responseData.state === 'draft') {
        if (!await checkPrivacy(current, responseData.draft_id)) return;
        if (pending === responseData.draft_id) pending = null;
        if (operation === 'approve' || operation === 'cancel') {
          message('Het concept of adres is gewijzigd. Deze bevestiging is vervallen.');
          button('Actueel concept bekijken', recheck);
          return;
        }
        monitor(current, responseData.draft_id);
      }
      render(responseData, recheck);
    } catch {
      if (epoch !== generation || !panel.open || document.hidden) return;
      clear();
      message('Geen bevestigde status. Vraag de status op voordat je iets anders doet. Verstuur het bericht niet opnieuw.');
      button('Status opvragen', recheck);
    } finally {
      busy = false;
      if (epoch !== generation && panel.open && !document.hidden && !display.childElementCount) open();
    }
  }
  function render(draft, recheck) {
    display.replaceChildren();
    if (draft.state === 'accepted') { message('AgentMail heeft het bericht geaccepteerd. Bezorging is nog niet bevestigd.'); return; }
    if (draft.state === 'submitting' || draft.state === 'uncertain') {
      message('Nog geen bevestigde ontvangst door AgentMail. Eva verstuurt het bericht niet opnieuw.');
      button('Status opvragen', () => call('status', {draft_id: draft.draft_id})); return;
    }
    if (draft.state === 'recipient_suppressed') {
      message('AgentMail blokkeert dit adres. Je kunt AgentMail vragen de blokkade te beoordelen.'); return;
    }
    if (draft.state === 'rejected') {
      message('AgentMail heeft dit bericht geweigerd. De verzending is gestopt.'); return;
    }
    if (draft.state === 'source_unverified') {
      message('Het oorspronkelijke bericht kon niet opnieuw worden bevestigd. Er is niets verstuurd.');
      button('Concept bekijken', () => call('status', {draft_id: draft.draft_id})); return;
    }
    if (draft.state !== 'draft') {
      if (draft.state === 'expired') { message('De tijd voor bevestiging is verstreken. Dit concept is verlopen.'); return; }
      if (draft.state === 'cancelled') { message('Dit concept is gesloten na annulering of weigering. Er is geen bevestigde verzending.'); return; }
      message('Geen beschikbaar e-mailconcept. Controleer je toegang en de mailkoppeling.');
      button('Opnieuw kijken', recheck); return;
    }
    message(draft.review_id ? 'Eva wacht op je bevestiging. Controleer het adres en de inhoud.'
                            : 'Concept klaar. Controleer eerst het adres. Er is nog niets verstuurd.');
    message('Van: ' + draft.sender);
    if (draft.reply) {
      message('Antwoord aan alleen ' + draft.reply.sender + ' op het bericht van ' + draft.reply.timestamp);
      message('Oorspronkelijk onderwerp: ' + draft.subject);
      message('Bericht-ID: ' + draft.reply.message_id);
    } else {
      message('Onderwerp: ' + draft.subject);
    }
    const body = document.createElement('pre'); body.textContent = draft.text;
    body.style.whiteSpace = 'pre-wrap'; display.append(body);
    for (const file of draft.attachments || []) {
      message('Bijlage: ' + file.filename + ' (' + file.content_type + ', ' + file.size + ' bytes)');
      const preview = document.createElement('pre'); preview.textContent = file.text;
      preview.style.whiteSpace = 'pre-wrap'; preview.style.overflowWrap = 'anywhere'; display.append(preview);
    }
    if (!draft.review_id) {
      const label = document.createElement('label');
      label.textContent = 'Aan (typ je exacte e-mailadres): ';
      const email = document.createElement('input'); email.type = 'email'; email.required = true;
      if (draft.reply) {
        label.textContent = 'Aan (alleen de oorspronkelijke afzender): ';
        email.value = draft.reply.sender;
        email.readOnly = true;
      }
      label.append(email); display.append(label);
      button('Adres controleren', () => {
        if (email.reportValidity()) call('select', {draft_id: draft.draft_id, recipient: email.value});
      });
    } else {
      message('Aan: ' + draft.recipient);
      button('Bevestigen en versturen', () => call('approve', {draft_id: draft.draft_id, review_id: draft.review_id}));
    }
    button('Annuleren', () => call('cancel', {draft_id: draft.draft_id, review_id: draft.review_id}));
  }
  function open() {
    const match = location.hash.match(/^#eva-email-review-([a-f0-9-]{36})$/);
    if (match) call('status', {draft_id: match[1]});
    else if (pending) call('status', {draft_id: pending});
    else call('latest');
  }
  panel.addEventListener('toggle', () => { if (panel.open) open(); else clear(); });
  document.addEventListener('visibilitychange', () => { if (document.hidden) conceal(); });
  addEventListener('pagehide', conceal);
  addEventListener('hashchange', () => {
    clear();
    if (location.hash.startsWith('#eva-email-review-')) { panel.open = true; open(); } else panel.open = false;
  });
  if (location.hash.startsWith('#eva-email-review-')) panel.open = true;
})();
"""
