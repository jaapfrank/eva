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
  let busy = false;
  async function call(operation, data = {}) {
    if (busy) return;
    busy = true;
    [...display.querySelectorAll('button')].forEach(element => { element.disabled = true; });
    try {
      const result = await fetch('/internal/v1/dashboard/work/mail_review', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({operation, ...data}),
      });
      if (!result.ok) throw new Error();
      render(await result.json());
    } catch {
      display.replaceChildren();
      message('Geen bevestigde status. Controleer het concept opnieuw; verstuur het niet opnieuw als het resultaat onzeker is.');
      button('Status opvragen', () => open());
    } finally { busy = false; }
  }
  function render(draft) {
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
      message(draft.state === 'cancelled' ? 'Concept geannuleerd.' : 'Geen beschikbaar e-mailconcept.');
      button('Opnieuw kijken', () => call('latest')); return;
    }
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
    else call('latest');
  }
  panel.addEventListener('toggle', () => { if (panel.open) open(); else display.replaceChildren(); });
  addEventListener('hashchange', () => {
    if (location.hash.startsWith('#eva-email-review-')) { panel.open = true; open(); }
  });
  if (location.hash.startsWith('#eva-email-review-')) panel.open = true;
})();
"""
