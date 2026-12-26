// Loaded only on authorized wall screens. School details live for one open dialog.
(() => {
  'use strict';
  const actions = document.querySelector('.topbar .top-actions, .top-hud .hud-group');
  if (self !== top || !actions || document.getElementById('eva-school-open')) return;

  function node(tag, name, text) {
    const element = document.createElement(tag);
    if (name) element.className = name;
    if (text != null) element.textContent = text;
    return element;
  }
  function button(text, name, handler) {
    const b = node('button', name, text);
    b.type = 'button';
    b.onclick = handler;
    return b;
  }
  function symbol(parent, path) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    const ink = document.createElementNS(ns, 'path');
    ink.setAttribute('d', path);
    svg.append(ink);
    parent.prepend(svg);
  }
  const styles = node('style');
  styles.textContent = `
    #eva-school-open {min-height:44px;display:inline-flex;align-items:center;gap:7px;cursor:pointer}
    #eva-school-open[hidden] {display:none!important}
    #eva-school-open svg,#eva-school svg {width:21px;height:21px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none}
    #eva-school-open svg {color:var(--accent)}
    .top-actions.school-link {flex-wrap:wrap}
    @media(max-width:760px){.top-hud #eva-school-open {position:absolute;left:0;top:calc(100% + 6px);padding:0 12px}}
    #eva-school {color:#f3f8ff;background:radial-gradient(ellipse at 92% -30%,#194566,transparent 58%),#0d1729;
      margin:auto;padding:0;width:min(820px,96vw);max-width:96vw;height:min(755px,92vh);height:min(755px,92dvh);
      border:1px solid #384e68;border-radius:24px;overflow:hidden;font:500 17px/1.45 system-ui,sans-serif;
      box-shadow:0 28px 88px #01061388;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
    #eva-school[open] {display:flex;flex-direction:column}
    #eva-school::backdrop {background:#020817bd;backdrop-filter:blur(7px)}
    #eva-school button {font:inherit;font-weight:650;color:inherit;background:#20354e;
      border:none;border-radius:12px;min-height:46px;cursor:pointer;padding:6px 12px;touch-action:manipulation}
    #eva-school button:hover {background:#294668}
    #eva-school :focus-visible,#eva-school-open:focus-visible {outline:3px solid #ffd782;outline-offset:-3px}
    #eva-school .school-head,#eva-school .school-row,#eva-school .school-title {display:flex;align-items:center;gap:12px}
    #eva-school .school-head {padding:22px 24px 16px}
    #eva-school .school-fill {flex:1;min-width:0}
    #eva-school h2 {margin:0;font:750 1.55em/1.2 system-ui;letter-spacing:-.03em}
    #eva-school .school-icon {width:46px;display:grid;place-items:center;flex:none}
    #eva-school .school-meta {color:#b4c6df;font-size:.86em;margin-top:4px}
    #eva-school [role=tablist] {display:grid;grid-template-columns:1fr 1.8fr 1fr;gap:5px;margin:0 22px 10px;
      border-radius:15px;background:#081222;padding:4px}
    #eva-school [role=tab] {background:transparent;font-size:.95em;line-height:1.25;color:#cad9f0;padding:5px}
    #eva-school button[aria-selected=true] {background:#84dcff;color:#092138}
    #eva-school [role=tabpanel] {min-height:0;flex:1;overflow:auto;overscroll-behavior:contain;padding:0 24px 22px}
    #eva-school .school-title {margin:17px 0 8px;justify-content:space-between;color:#97ddfc;font-size:1em}
    #eva-school .school-box {padding:0 16px;border:1px solid #2a405a;border-radius:17px;background:#14243a}
    #eva-school .school-row {padding:14px 0}
    #eva-school .school-row + .school-row {border-top:1px solid #2a405a}
    #eva-school .school-time {min-width:65px;color:#91dcff;font-weight:700;max-width:32%}
    #eva-school .school-tag {display:inline-block;background:#223d58;color:#c5e8ff;padding:4px 10px;
      font-size:.84em;border-radius:9px;font-weight:650;max-width:46%}
    #eva-school .school-highlight {background:#16433f;color:#90f4d0}
    #eva-school .school-row .school-meta {margin:0}
    #eva-school .school-result {font-size:1.25em;max-width:36%}
    #eva-school .school-description {color:#e0e8f4;margin-top:5px;white-space:pre-line}
    #eva-school .school-average {color:#b7cde3;font-size:.86em;font-weight:500;text-align:right}
    #eva-school .school-average b {color:#89edd3;font-size:1.25em}
    #eva-school .school-info {padding:32px 10px;text-align:center;color:#c4d6ef}
    @media(max-width:560px){
      #eva-school {font-size:15px;border-radius:17px}
      #eva-school .school-head {gap:6px;padding:14px 12px}
      #eva-school h2 {font-size:1.25em}
      #eva-school [role=tablist] {margin:0 9px 5px}
      #eva-school [role=tabpanel] {padding:0 12px 14px}
      #eva-school .school-box {padding:0 11px}
      #eva-school .school-row {gap:7px}
      #eva-school .school-time {min-width:45px}
    }
  `;
  document.head.append(styles);
  const openButton = button('School', actions.classList.contains('top-actions') ? 'btn' : 'pill', open);
  openButton.id = 'eva-school-open';
  openButton.setAttribute('aria-haspopup', 'dialog');
  symbol(openButton, 'M2 8l10-5 10 5-10 5z M6 10v6q6 5 12 0v-6 M22 8v8');
  if (actions.classList.contains('top-actions')) {
    actions.classList.add('school-link');
    actions.prepend(openButton);
  } else actions.append(openButton);

  const dialog = node('dialog');
  dialog.id = 'eva-school';
  dialog.setAttribute('aria-labelledby', 'eva-school-title');
  const head = node('div', 'school-head');
  const heading = node('div', 'school-fill');
  const title = node('h2', '', 'School');
  title.id = 'eva-school-title';
  const stamp = node('div', 'school-meta');
  const refresh = button('', 'school-icon', load);
  refresh.setAttribute('aria-label', 'Verversen');
  symbol(refresh, 'M20 5v6h-6 M20 11a8 8 0 1 0-2 7');
  const close = button('', 'school-icon', dismiss);
  close.setAttribute('aria-label', 'Sluiten');
  symbol(close, 'M6 6l12 12M6 18L18 6');
  heading.append(title, stamp);
  head.append(heading, refresh, close);
  const bar = node('div');
  bar.setAttribute('role', 'tablist');
  bar.setAttribute('aria-label', 'Schooloverzicht');
  const panel = node('div');
  panel.tabIndex = 0;
  panel.id = 'eva-school-panel';
  panel.setAttribute('role', 'tabpanel');
  const labels = {lessons: 'Rooster', work: 'Huiswerk & toetsen', grades: 'Cijfers'};
  let selected = 'lessons', data, controller, idle, recheck, profileLocked = false;
  for (const [name, label] of Object.entries(labels)) {
    const tab = button(label, '', () => { selected = name; render(); });
    tab.id = 'eva-school-' + name;
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-controls', panel.id);
    bar.append(tab);
  }
  bar.onkeydown = event => {
    const tabs = Array.from(bar.children);
    const i = tabs.indexOf(event.target);
    const target = {ArrowRight: (i+1)%3, ArrowLeft: (i+2)%3, Home: 0, End: 2}[event.key];
    if (typeof target !== 'number') return;
    event.preventDefault();
    tabs[target].click();
    tabs[target].focus();
  };
  dialog.append(head, bar, panel);
  document.body.append(dialog);

  const dayFormat = new Intl.DateTimeFormat('nl-NL', {weekday:'long', day:'numeric', month:'long', year:'numeric', timeZone:'Europe/Amsterdam'});
  const checkFormat = new Intl.DateTimeFormat('nl-NL', {day:'numeric', month:'short', hour:'2-digit', minute:'2-digit', timeZone:'Europe/Amsterdam'});
  function dateLabel(raw) {
    if (!/^\d{4}-\d\d-\d\d$/.test(raw)) return raw;
    const date = new Date(raw + 'T12:00Z');
    if (!Number.isFinite(date.getTime())) return raw;
    const label = dayFormat.format(date);
    return label[0].toUpperCase() + label.slice(1);
  }
  function section(text) {
    const label = node('h3', 'school-title', text);
    const box = node('div', 'school-box');
    panel.append(label, box);
    return {label, box};
  }
  function schedule(rows) {
    let group, last;
    for (const row of rows) {
      const match = /^(\d{4}-\d\d-\d\d)(?: (.+))?$/.exec(row.when);
      const day = match ? match[1] : row.when;
      if (!group || day !== last) group = section(dateLabel(day));
      last = day;
      const line = node('div', 'school-row');
      if (match?.[2]) line.append(node('span', 'school-time', match[2]));
      const body = node('div', 'school-fill');
      const heading = node('strong', '', row.subject);
      body.append(heading);
      if (row.kind) {
        const tag = node('span', 'school-tag', row.kind);
        if (/toets|proefwerk|examen|overhoring|^(so|pw)$/i.test(row.kind)) tag.classList.add('school-highlight');
        body.append(document.createTextNode('  '), tag);
      }
      if (row.detail) body.append(node('div', 'school-description', row.detail));
      line.append(body);
      if (row.room) line.append(node('span', 'school-tag', row.room));
      group.box.append(line);
    }
  }
  function grades(rows) {
    const subjects = new Map();
    for (const row of rows) {
      const key = row.subject.toLocaleLowerCase('nl');
      if (!subjects.has(key)) subjects.set(key, []);
      subjects.get(key).push(row);
    }
    for (const entries of subjects.values()) {
      const {label, box} = section(entries[0].subject);
      const shared = entries[0].average && entries.every(r => r.average === entries[0].average);
      if (shared) {
        const summary = node('span', 'school-average', 'Vakgemiddelde ');
        summary.append(node('b', '', entries[0].average));
        label.append(summary);
      }
      for (const row of entries) {
        if (!row.result && shared) continue;
        const line = node('div', 'school-row');
        if (row.result) line.append(node('strong', 'school-result', row.result));
        const meta = [row.when, row.weight && 'Weging ' + row.weight,
          !shared && row.average && 'Vakgemiddelde ' + row.average].filter(Boolean);
        line.append(node('div', 'school-meta school-fill', meta.join(' · ')));
        if (row.result && row.new === true) line.append(node('span', 'school-tag school-highlight', 'Nieuw'));
        box.append(line);
      }
      if (!box.childElementCount) box.remove();
    }
  }
  function render() {
    for (const tab of bar.children) {
      const active = tab.id === 'eva-school-' + selected;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active) panel.setAttribute('aria-labelledby', tab.id);
    }
    panel.scrollTop = 0;
    panel.replaceChildren();
    title.textContent = data ? 'School · ' + data.student : 'School';
    stamp.textContent = data ? 'Somtoday · ' + checkFormat.format(new Date(data.checked_at)) : 'Somtoday';
    const rows = data?.[selected];
    if (!data || !data.sections.includes(selected) || !rows?.length) {
      const empty = {lessons:'Geen lessen in dit rooster.', work:'Geen huiswerk of toetsen in dit overzicht.', grades:'Geen cijfers in dit overzicht.'};
      const unavailable = profileLocked
        ? 'Somtoday wacht op de aparte browser. Sluit het inlogvenster als het nog openstaat en vernieuw daarna. Blijft dit staan? Laat de browservergrendeling controleren.'
        : 'Geen actuele schoolgegevens. Probeer het later opnieuw.';
      const message = !data ? (controller ? 'Even ophalen…' : unavailable)
        : data.sections.includes(selected) ? empty[selected] : 'Dit onderdeel is niet beschikbaar in Somtoday.';
      const info = node('p', 'school-info', message);
      info.setAttribute('role', 'status');
      panel.append(info);
    } else if (selected === 'grades') grades(rows);
    else schedule(rows);
  }

  const saver = document.getElementById('screensaver');
  const guest = () => document.body.classList.contains('guest-mode');
  const blocked = () => guest() || document.hidden || !navigator.onLine || saver?.classList.contains('open');
  function dismiss() {
    clearTimeout(idle);
    clearTimeout(recheck);
    controller?.abort();
    controller = data = null;
    profileLocked = false;
    selected = 'lessons';
    title.textContent = 'School';
    stamp.textContent = '';
    panel.replaceChildren();
    if (dialog.open) dialog.close();
  }
  async function load() {
    if (!dialog.open || blocked()) return dismiss();
    clearTimeout(recheck);
    controller?.abort();
    const request = controller = new AbortController();
    const deadline = setTimeout(() => request.abort(), 3000);
    refresh.disabled = true;
    if (!data) render();
    let next = null, locked = false;
    try {
      const response = await fetch('/internal/v1/appliance/wall-dashboard/school', {
        credentials:'same-origin', cache:'no-store', redirect:'error', referrerPolicy:'no-referrer', signal:request.signal
      });
      if (controller !== request) return;
      if (response.status === 401 || response.status === 403) return dismiss();
      if (response.ok) {
        const result = await response.json();
        locked = result.available === false && result.reason === 'profile_locked';
        if (result.available === true && Array.isArray(result.sections)
            && result.student && Number.isFinite(Date.parse(result.checked_at))) next = result;
      }
    } catch (_) {
      // A stale or unreachable source clears the view, including all previous results.
    } finally { clearTimeout(deadline); }
    if (controller !== request) return;
    if (!dialog.open || blocked()) return dismiss();
    controller = null;
    refresh.disabled = false;
    profileLocked = locked;
    if (!next || JSON.stringify(data) !== JSON.stringify(next)) {
      const previous = data?.student === next?.student ? panel.scrollTop : 0;
      data = next;
      render();
      panel.scrollTop = previous;
    }
    recheck = setTimeout(load, 5000);
  }
  function active() {
    clearTimeout(idle);
    if (dialog.open) idle = setTimeout(dismiss, 90000);
  }
  function open() {
    if (dialog.open || blocked()) return;
    dialog.showModal();
    active();
    load();
    bar.firstChild.focus();
  }
  for (const type of ['pointerdown', 'keydown', 'wheel', 'touchmove']) {
    dialog.addEventListener(type, active, {passive:true});
  }
  dialog.oncancel = event => { event.preventDefault(); dismiss(); };
  dialog.onclose = () => { if (!dialog.open) dismiss(); };
  const privacy = new MutationObserver(() => {
    openButton.hidden = guest();
    if (dialog.open && blocked()) dismiss();
  });
  openButton.hidden = guest();
  for (const element of [document.body, saver]) {
    if (element) privacy.observe(element, {attributes:true, attributeFilter:['class']});
  }
  document.addEventListener('visibilitychange', () => { if (document.hidden) dismiss(); });
  for (const type of ['offline', 'pagehide', 'school:locked']) window.addEventListener(type, dismiss);
})();
