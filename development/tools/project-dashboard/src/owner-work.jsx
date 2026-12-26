import React from 'react';
import { flushSync } from 'react-dom';
import ProjectActivity, { readProjects } from './project-activity';

const endpoint = '/internal/v1/dashboard/work';
const labels = { admitted: 'Ingepland', call_started: 'Bezig', stopped: 'Gestopt',
  succeeded: 'Afgesloten · resultaat ontvangen', verified: 'Afgesloten · resultaat gecontroleerd', failed: 'Afgesloten · mislukt',
  needs_help: 'Afgesloten · hulp nodig', ambiguous: 'Afgesloten · uitkomst onzeker', expired: 'Afgesloten · verlopen' };
const lanes = [
  ['active', 'Open opdrachten', ['admitted', 'call_started']],
  ['attention', 'Afgesloten met fout of onzekerheid', ['failed', 'needs_help', 'ambiguous', 'expired']],
  ['done', 'Resultaten', ['succeeded', 'verified']],
  ['stopped', 'Gestopt', ['stopped']],
];
const progressLabels = { pending: 'Nog te doen', working: 'Bezig', done: 'Gedaan volgens Eva', blocked: 'Geblokkeerd', skipped: 'Overgeslagen' };
function validProgress(progress) {
  return progress && progress.contract === 'EvaWorkProgress/v1' && Array.isArray(progress.steps)
    && progress.steps.length <= 12 && typeof progress.handoff === 'string'
    && progress.steps.every(step => typeof step.id === 'string' && typeof step.title === 'string'
      && typeof step.evidence === 'string' && Object.hasOwn(progressLabels, step.state));
}
const resumable = new Set(['stopped', 'failed', 'needs_help', 'ambiguous', 'expired']);
function validWork(work, detail = false) {
  return work && typeof work.work_id === 'string' && Object.hasOwn(labels, work.state)
    && Number.isInteger(work.generation) && typeof work.stop_requested === 'boolean'
    && typeof work.result_available === 'boolean'
    && typeof work[detail ? 'task' : 'task_preview'] === 'string'
    && (!detail || work.result === null || typeof work.result?.output === 'string');
}
function measured(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString('nl-NL') : 'Niet gemeten';
}
function validOverview(value) {
  const count = n => Number.isSafeInteger(n) && n >= 0;
  return value?.contract === 'EvaOwnerWorkOverview/v1'
    && count(value.open_count) && count(value.closed_count) && count(value.total_count)
    && value.open_count + value.closed_count === value.total_count
    && value.state_counts && typeof value.state_counts === 'object' && !Array.isArray(value.state_counts)
    && Object.entries(value.state_counts).every(([state, n]) => Object.hasOwn(labels, state) && count(n))
    && Object.values(value.state_counts).reduce((sum, n) => sum + n, 0) === value.total_count;
}
function WorkPlanning({ planning, busy, act }) {
  if (!Array.isArray(planning?.schedules) || !planning.schedules.length) return null;
  const current = planning.schedules.filter(item => ['scheduled', 'launching', 'stop_pending'].includes(item.state));
  const history = planning.schedules.filter(item => !['scheduled', 'launching', 'stop_pending'].includes(item.state));
  const card = item => <article className="card" key={item.schedule_id}>
    <h4>{item.task || 'Eerdere opdracht hervatten'}</h4>
    <p>{timestamp(item.run_at)} · {({ scheduled: 'Wacht op startmoment', launching: 'Wordt ingepland',
      dispatched: 'Start overgedragen', cancelled: 'Start geannuleerd', blocked: 'Start geblokkeerd',
      stop_pending: 'Reeksstop wordt verwerkt', chain_stopped: 'Reeksstop vastgelegd' })[item.state] || 'Onbekend'}</p>
    {item.linked_work && <p>Opdracht: {labels[item.linked_work.state] || 'Toestand niet beschikbaar'}.</p>}
    {item.block_reason && <p role="status">{item.block_reason}</p>}
    {item.dependency?.state === 'waiting' && <p>Wacht ook op het resultaat van de vorige stap.</p>}
    {item.dependency?.state === 'ready' && <p>Het vorige resultaat is beschikbaar voor deze vervolgstap.</p>}
    {item.dependency?.state === 'blocked' && <p role="status">{item.dependency.reason}</p>}
    {item.after_work_id && <button disabled={busy} onClick={() => act('get', item.after_work_id)}>Vorige opdracht openen</button>}
    {item.can_cancel && <button disabled={busy} onClick={() => act('schedule_cancel', item.schedule_id)}>Annuleren</button>}
    {(['scheduled', 'launching', 'stop_pending'].includes(item.state) || item.linked_work?.closed === false)
      && <button disabled={busy} onClick={() => act('schedule_cancel_chain', item.schedule_id)}>Stop deze stap en vervolg</button>}
    {item.work_id && <button disabled={busy} onClick={() => act('get', item.work_id)}>Opdracht openen</button>}
  </article>;
  return <section aria-label="Geplande startmomenten">
    <h3>Startafspraken</h3>
    <p>Een start overdragen is iets anders dan een opdracht uitvoeren. De gekoppelde opdracht toont haar eigen actuele uitkomst.</p>
    {current.length ? current.map(card) : <p>Geen wachtende startafspraak in deze selectie.</p>}
    {history.length > 0 && <details><summary>Historische startafspraken ({history.length})</summary>{history.map(card)}</details>}
    {planning.current_truncated && <p>Er zijn meer dan twintig wachtende startafspraken. Open de bijbehorende opdracht om gericht verder te kijken.</p>}
    {planning.truncated && <p>Deze selectie bevat maximaal twintig recente historische startafspraken; oudere afspraken blijven bij hun opdrachten opvraagbaar.</p>}
  </section>;
}
function timestamp(value) {
  const time = typeof value === 'string' ? Date.parse(value) : NaN;
  return Number.isFinite(time) ? new Date(time).toLocaleString('nl-NL') : 'Onbekend';
}
function readable(output) {
  try {
    const value = JSON.parse(output);
    if (Object.keys(value).sort().join(',') === 'findings,summary'
      && typeof value.summary === 'string' && Array.isArray(value.findings)
      && value.findings.every(item => typeof item === 'string')) {
      return value.summary + '\n\n' + value.findings.map(item => '- ' + item).join('\n');
    }
  } catch { /* Unknown output remains visible verbatim as text. */ }
  return output;
}
async function request(operation, workId, signal, search) {
  const response = await fetch(operation === 'list' ? endpoint : `${endpoint}/${operation}`, {
    method: operation === 'list' ? 'GET' : 'POST', credentials: 'same-origin',
    cache: 'no-store', redirect: 'error', signal,
    ...(operation === 'list' ? {} : { headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(['search', 'revise_digital'].includes(operation) ? search : ['schedule_cancel', 'schedule_cancel_chain'].includes(operation) ? { schedule_id: workId } : { work_id: workId }) }),
  });
  if (!response.ok) throw new Error('Werkoverzicht niet beschikbaar. Vernieuw om de opgeslagen toestand op te halen.');
  const data = await response.json();
  if (data.overview !== undefined && (!validOverview(data.overview)
    || !Array.isArray(data.open_jobs) || data.open_jobs.length > 20
    || !data.open_jobs.every(job => validWork(job) && ['admitted', 'call_started'].includes(job.state))
    || typeof data.open_truncated !== 'boolean')) throw new Error('De actuele werktelling kon niet worden gelezen.');
  if (data.contract !== 'EvaDelegatedWorkOwnerResult/v1' || data.operation !== operation
    || (operation === 'stop_related' && !['stop_recorded', 'partial_stop'].includes(data.status))
    || (operation === 'search' && (typeof data.query !== 'string'
      || (data.truncated && typeof data.next_before_work_id !== 'string')))
    || (['list', 'search', 'related', 'stop_related'].includes(operation) ? !Array.isArray(data.jobs) || data.jobs.length > (['related', 'stop_related'].includes(operation) ? 64 : 20)
      || !data.jobs.every(work => validWork(work)) || typeof data.truncated !== 'boolean'
      : ['schedule_cancel', 'schedule_cancel_chain', 'revise_digital'].includes(operation) ? typeof data.status !== 'string' : !validWork(data.work, true) || (operation !== 'resume' && data.work.work_id !== workId))) {
    throw new Error('Het werkantwoord kon niet worden gelezen. Vernieuw het overzicht.');
  }
  if (['get', 'result', 'stop', 'resume'].includes(operation)) {
    const response = await fetch(`${endpoint}/context`, { method: 'POST', credentials: 'same-origin',
      cache: 'no-store', redirect: 'error', signal, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ work_id: data.work.work_id }) });
    if (!response.ok) throw new Error('Gespreksbron niet beschikbaar. Vernieuw de opgeslagen toestand.');
    const value = await response.json();
    if (value.contract !== 'EvaOwnerWorkContext/v1' || value.work_id !== data.work.work_id
      || !['available', 'unavailable'].includes(value.origin?.state)
      || (value.origin.state === 'available' && (typeof value.origin.input !== 'string'
        || typeof value.origin.message_id !== 'string' || typeof value.origin.channel !== 'string'
        || (value.origin.reply !== null && typeof value.origin.reply !== 'string')))) throw new Error('Ongeldige gespreksbron.');
    data.work.origin = value.origin;
  }
  return data;
}

export default function OwnerWork({ initialWorkId = null }) {
  // A slow work request or a paused correction receipt must not pause privacy checks.
  const [access, setAccess] = React.useState('checking');
  const [attempt, retry] = React.useReducer(n => n + 1, 0);
  React.useLayoutEffect(() => {
    let timer, controller, away = false;
    function cancel() {
      clearTimeout(timer);
      controller?.abort();
      controller = null;
    }
    function conceal() {
      cancel();
      flushSync(() => setAccess('checking'));
    }
    async function check() {
      if (away || document.hidden || controller) return;
      const current = new AbortController();
      controller = current;
      const deadline = setTimeout(() => current.abort(), 2000);
      try {
        const response = await fetch(endpoint + '/privacy', { method: 'POST', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' }, body: '{}',
          cache: 'no-store', redirect: 'error', signal: current.signal });
        if (!response.ok || (await response.json()).state !== 'private' || current.signal.aborted) {
          throw new Error();
        }
        if (controller !== current || away || document.hidden) return;
        setAccess('private');
        timer = setTimeout(check, 3000);
      } catch {
        if (controller === current) setAccess('denied');
      } finally {
        clearTimeout(deadline);
        if (controller === current) controller = null;
      }
    }
    function hide() { away = true; conceal(); }
    function show() { if (away) { away = false; void check(); } }
    function visibility() { if (document.hidden) conceal(); else void check(); }
    window.addEventListener('pagehide', hide);
    window.addEventListener('pageshow', show);
    document.addEventListener('visibilitychange', visibility);
    void check();
    return () => {
      cancel();
      window.removeEventListener('pagehide', hide);
      window.removeEventListener('pageshow', show);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [attempt]);
  if (access === 'private') return <PrivateWork initialWorkId={initialWorkId} />;
  return <section className="owner-work" aria-label="Mijn hulpopdrachten">
    <h2>Mijn opdrachten</h2>
    {access === 'denied' ? <>
      <p role="alert">Je opdrachten zijn afgeschermd. De privétoegang kon niet worden bevestigd.</p>
      <button onClick={() => { setAccess('checking'); retry(); }}>Toegang opnieuw controleren</button>
    </> : <p role="status">Privétoegang controleren…</p>}
  </section>;
}

function PrivateWork({ initialWorkId }) {
  const [showFullResult, setShowFullResult] = React.useState(false);
  const [showHistory, setShowHistory] = React.useState(false);
  const [filter, setFilter] = React.useState('');
  const [correction, setCorrection] = React.useState('');
  const detailRef = React.useRef(null);
  const [projects, setProjects] = React.useState();
  const [page, setPage] = React.useState(null);
  const [detail, setDetail] = React.useState(null);
  const [related, setRelated] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState('');
  const [notice, setNotice] = React.useState('');
  const commands = React.useRef(() => {});
  React.useEffect(() => {
    if (detail) detailRef.current?.focus({ preventScroll: false });
    setCorrection(''); setShowFullResult(false);
  }, [detail?.work_id]);
  React.useEffect(() => {
    let mounted = true, running = false, halted = false, pending = null;
    let selected = null, currentDetail = null, revision = 0, timer, relatedRoot = null;
    let searchQuery = '', searchBefore, projectsDue = 0;
    const controller = new AbortController();
    const fingerprint = work => JSON.stringify([work.work_id, work.state,
      work.generation, work.stop_requested, work.result_available,
      work.delivery?.state, work.delivery?.description, work.usage]);
    function clearPrivate() {
      selected = null; currentDetail = null; pending = null;
      searchQuery = ''; searchBefore = undefined; projectsDue = 0;
      setFilter(''); setCorrection(''); setShowFullResult(false); setProjects(undefined);
      setPage(null); setDetail(null); setNotice(''); setRelated(null); setShowHistory(false); relatedRoot = null;
    }
    function schedule() {
      clearTimeout(timer);
      if (mounted && !halted && !document.hidden) {
        timer = setTimeout(() => enqueue('list'), 5000);
      }
    }
    async function drain() {
      if (running || !pending || !mounted) return;
      running = true;
      clearTimeout(timer);
      while (pending && mounted) {
        const { operation, workId, version, foreground, search } = pending;
        pending = null;
        if (foreground) setBusy(true);
        setError('');
        try {
          const data = await request(operation, workId, controller.signal, search);
          if (!mounted) return;
          // Even superseded requests must enforce access failures in catch.
          if (version !== revision) continue;
          if (['list', 'search'].includes(operation)) {
            setPage(data);
            if (data.overview && (Date.now() >= projectsDue || (foreground && operation === 'list'))) {
              const snapshot = await readProjects(endpoint, controller.signal);
              if (!mounted) return;
              if (version !== revision) continue;
              setProjects(snapshot);
              projectsDue = Date.now() + 60000;
            }
            if (relatedRoot) {
              const family = await request('related', relatedRoot, controller.signal);
              if (!mounted) return;
              if (version !== revision) continue;
              setRelated(family);
            }
            const job = data.jobs.find(item => item.work_id === selected);
            if (selected && (!currentDetail || ['admitted', 'call_started'].includes(currentDetail.state) || (job
              ? fingerprint(job) !== fingerprint(currentDetail)
              : ['admitted', 'call_started'].includes(currentDetail.state)))) {
              const result = await request('get', selected, controller.signal);
              if (!mounted) return;
              if (version !== revision) continue;
              currentDetail = result.work;
              setDetail(currentDetail);
            }
          } else if (operation === 'stop_related') {
            relatedRoot = workId;
            setRelated(data);
            setNotice(data.status === 'partial_stop'
              ? 'Stopverzoeken verwerkt, maar niet de hele reeks is bevestigd. Bekijk de overgebleven taken en planning hieronder.'
              : 'Stopverzoeken voor het gekoppelde werk zijn vastgelegd. Begonnen acties kunnen nog afronden; resultaten blijven bewaard.');
            currentDetail = null;
            pending = { operation: 'list', version: revision, foreground: true };
          } else if (operation === 'related') {
            relatedRoot = workId;
            setRelated(data);
          } else if (operation === 'revise_digital') {
            setNotice(data.status === 'correction_saved'
              ? 'Bijsturing bewaard. Eva stopt de oude poging en hervat daarna met je wijziging.'
              : data.status === 'newer_attempt_exists'
              ? 'Er bestaat al een vervolgpoging. Open die om haar bij te sturen; er is niets gewijzigd.'
              : data.status === 'already_finished' ? 'Deze opdracht is al klaar. Geef Eva een nieuwe vervolgopdracht.'
              : data.status === 'stop_recorded_correction_unconfirmed'
              ? 'Het stopverzoek is opgeslagen, maar de bijsturing is niet bevestigd. Bekijk de bewaarde bijsturing en de taakstatus voordat je opnieuw probeert. Een begonnen actie kan nog afronden. Automatisch verversen is gepauzeerd; klik op Recente opdrachten om de toestand opnieuw op te halen.'
              : data.status === 'correction_saved_resume_unconfirmed'
              ? 'Je bijsturing en het stopverzoek zijn opgeslagen, maar de hervatting is niet bevestigd. Bekijk de planning en vervolgpogingen voordat je opnieuw hervat; er kan al een start zijn ingepland. Automatisch verversen is gepauzeerd; klik op Recente opdrachten om de toestand opnieuw op te halen.'
              : 'Geen bijsturing opgeslagen. Open de actuele opdracht of bespreek het vervolg met Eva.');
            if (['correction_saved', 'correction_saved_resume_unconfirmed'].includes(data.status)) setCorrection('');
            selected = data.work_id || workId; currentDetail = null;
            if (['stop_recorded_correction_unconfirmed', 'correction_saved_resume_unconfirmed'].includes(data.status)) {
              // Preserve the partial-operation receipt until an explicit read;
              // an automatic failed read must not replace it with a generic error.
              halted = true;
            } else {
              pending = { operation: 'get', workId: selected, version: revision, foreground: true };
            }
          } else if (['schedule_cancel', 'schedule_cancel_chain'].includes(operation)) {
            selected = null; currentDetail = null; setDetail(null);
            setNotice(data.status === 'chain_stop_recorded' ? 'Stoppen van deze reeks is vastgelegd. Begonnen effecten kunnen nog afronden.'
              : data.status === 'stop_pending' ? 'De reeks is geannuleerd; stopverzoeken voor gestarte taken worden nog verwerkt.'
              : data.status === 'cancelled' ? 'Geplande start geannuleerd.'
              : data.status === 'stop_requested' ? 'De opdracht was al gestart; stopverzoek opgeslagen.'
              : 'Actuele planning opgehaald.');
            pending = { operation: 'list', version: revision, foreground: true };
          } else {
            currentDetail = data.work;
            selected = data.work.work_id;
            setDetail(currentDetail);
            if (operation === 'stop') setNotice(data.work.stop_requested
              ? 'Stopverzoek opgeslagen. Een lopende berekening kan nog aflopen; het resultaat wordt niet geleverd.'
              : data.work.state === 'stopped' ? 'Gestopt voordat een modelcall begon.' : 'Deze taak was al afgerond.');
            if (operation === 'resume') setNotice(data.status === 'not_resumable'
              ? 'Geen nieuwe poging ingepland: de taak is nog actief of al geslaagd.'
              : `${data.created ? 'Nieuwe poging ingepland.' : 'Bestaande vervolgpoging geopend.'} De vorige poging blijft bewaard.`);
            // Read back mutations without optimistic list changes.
            if (operation === 'stop' || operation === 'resume') {
              pending = { operation: 'list', version: revision, foreground: true };
            }
          }
        } catch (e) {
          if (!mounted) return;
          // Fail closed for all failures, including malformed or out-of-scope data.
          halted = true;
          ++revision;
          clearPrivate();
          setError(e.message);
        }
      }
      running = false;
      if (mounted) { setBusy(false); schedule(); }
    }
    function enqueue(operation, workId, foreground = false, correction) {
      if (!mounted || (!foreground && (halted || running))) return;
      if (operation === 'search') { searchQuery = workId.trim(); searchBefore = undefined; }
      if (operation === 'search_next') { operation = 'search'; searchBefore = workId; }
      if (operation === 'list' && foreground) { searchQuery = ''; searchBefore = undefined; }
      if (operation === 'list' && searchQuery) operation = 'search';
      if (foreground) {
        halted = false;
        ++revision;
        if (!['list', 'search', 'related'].includes(operation)) {
          selected = workId; currentDetail = null;
          setDetail(null); setNotice('');
        }
      }
      pending = { operation, workId, version: revision, foreground,
        search: operation === 'revise_digital' ? { work_id: workId, instruction: correction } : operation === 'search' ? { query: searchQuery,
          ...(searchBefore ? { before_work_id: searchBefore } : {}) } : undefined };
      void drain();
    }
    commands.current = enqueue;
    if (!document.hidden) enqueue(initialWorkId ? 'get' : 'list', initialWorkId || undefined, true);
    return () => {
      mounted = false;
      clearTimeout(timer);
      controller.abort();
    };
  }, [initialWorkId]);
  const refresh = () => { setFilter(''); commands.current('list', undefined, true); };
  const act = (operation, workId) => commands.current(operation, workId, true);
  const searching = page?.operation === 'search';
  const openJobs = page?.open_jobs || (page?.jobs || []).filter(job => ['admitted', 'call_started'].includes(job.state));
  const closedJobs = (page?.jobs || []).filter(job => !['admitted', 'call_started'].includes(job.state));
  const candidates = searching ? page.jobs : [...openJobs, ...(showHistory ? closedJobs : [])];
  const visible = candidates.filter(job => searching || job.task_preview.toLocaleLowerCase('nl-NL').includes(filter.toLocaleLowerCase('nl-NL')));
  function downloadResult() {
    if (!detail?.result_available || !detail.result) return;
    const url = URL.createObjectURL(new Blob([readable(detail.result.output)], { type: 'text/plain;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = url; link.download = 'eva-resultaat.txt'; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return <section className="owner-work" aria-label="Mijn hulpopdrachten">
    <h2>Mijn opdrachten</h2>
    <p>Onderzoek, digitale taken en hulpwerk van Eva. De opgeslagen toestand wordt elke vijf seconden bijgewerkt.</p>
    {page && <ProjectActivity projects={projects} busy={busy} onSearch={name => {
      setFilter(name); act('search', name);
    }} />}
    <div className="work-toolbar"><a href="/internal/v1/dashboard/conversation">Nieuwe opdracht aan Eva →</a><label>Zoek opdracht <input value={filter} onChange={event => setFilter(event.target.value)} type="search" maxLength={200} /></label>
      <button disabled={busy || !filter.trim()} onClick={() => act('search', filter)}>Zoek ook in oudere opdrachten</button></div>
    <button disabled={busy} onClick={() => refresh()}>Recente opdrachten</button>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {busy && <p role="status">Werk ophalen…</p>}
    {page?.overview && <div role="status" aria-label="Actuele werktelling">
      <p><strong>{page.overview.open_count} open opdrachten</strong> · {page.overview.closed_count} afgesloten pogingen.</p>
      <p>Afgesloten betekent dat een poging niet meer loopt: er kan een resultaat, fout, stop of onzekere uitkomst zijn.</p>
    </div>}
    <WorkPlanning planning={page?.planning} busy={busy} act={act} />
    {page && !searching && <>
      {openJobs.length === 0 && <p>Er staat nu geen opdracht open{page.overview ? '.' : ' in deze zichtbare selectie.'} Eerdere uitkomsten blijven opvraagbaar en doorzoekbaar.</p>}
      {closedJobs.length > 0 && <button aria-expanded={showHistory} onClick={() => setShowHistory(value => !value)}>
        {showHistory ? 'Recente afgesloten opdrachten verbergen' : 'Recente afgesloten opdrachten tonen'}
      </button>}
      {page.open_truncated && <p>Er staan meer dan twintig opdrachten open; zoek op onderwerp om gericht verder te kijken.</p>}
    </>}
    {page?.operation === 'search' && <p>Zoeken naar “{page.query}” in bewaarde titels, opdrachten en resultaten. Dit is zoeken op tekst, niet alleen in de zichtbare kaarten.</p>}
    {searching && !page.jobs.length && <p>Geen bewaarde opdracht gevonden met deze tekst.</p>}
    {page && <div className="work-kanban">{(searching || showHistory ? lanes : lanes.filter(([id]) => id === 'active')).map(([id, title, states]) => {
      const jobs = visible.filter(job => states.includes(job.state));
      return <section className={`work-lane ${id}`} key={id} aria-label={title}>
        <h3>{title} <span>{jobs.length}</span></h3>
        {!jobs.length && <p className="work-empty">{filter ? 'Geen match' : 'Geen opdrachten'}</p>}
        {jobs.map(job => <article className="card" key={job.work_id}>
          <h4>{job.task_preview}</h4><p>{labels[job.state]} · poging {job.generation}</p>
          {typeof job.delivery?.description === 'string' && <p>{job.delivery.description}</p>}
          {job.stop_requested && <p>Stopverzoek opgeslagen</p>}
          <button disabled={busy} onClick={() => act('get', job.work_id)}>{job.result_available ? 'Resultaat bekijken' : 'Opdracht openen'}</button>
          {id === 'active' && !job.stop_requested && <button disabled={busy} onClick={() => act('stop', job.work_id)}>Stoppen</button>}
        </article>)}
      </section>;
    })}</div>}
    {page?.truncated && (page.operation === 'search'
      ? <button disabled={busy} onClick={() => act('search_next', page.next_before_work_id)}>Volgende zoekresultaten</button>
      : <p>Er worden maximaal twintig recente historische opdrachten getoond. Zoek op onderwerp om eerdere taken en resultaten te vinden.</p>)}
    {related && <section className="card" aria-label="Samenhangende opdrachten">
      <h3>Samenhangende opdrachten</h3>
      <p>{related.jobs.length} opgeslagen taken en pogingen · wordt elke vijf seconden bijgewerkt.</p>
      <p>{Object.entries(related.counts || {}).map(([state, count]) => `${labels[state] || state}: ${count}`).join(' · ')}</p>
      <p>Dit toont oorspronkelijke opdrachten, hervattingen, vervolgonderzoek en gekoppelde planning. Losstaande afspraken staan hierboven; dit is geen voltooiingspercentage van een project.</p>
      {related.truncated && <p role="status">Dit overzicht is onvolledig: een grens is bereikt of een eerdere opdracht is niet meer beschikbaar.</p>}
      <WorkPlanning planning={related.planning} busy={busy} act={act} />
      <p>Deze bediening stopt de oorspronkelijke opdracht met haar gekoppelde hervattingen en planning. Resultaten blijven bewaard; begonnen acties kunnen nog afronden.</p>
      <button disabled={busy} onClick={() => act('stop_related', related.selected_work_id)}>
        Stop deze hele gekoppelde reeks
      </button>
      <ol style={{ maxHeight: 380, overflowY: 'auto' }}>
        {related.jobs.map(job => <li key={job.work_id}>
          <strong>{job.title || job.task_preview}</strong> · {labels[job.state]}
          {job.result_available && ' · resultaat beschikbaar'}
          <button disabled={busy} onClick={() => act('get', job.work_id)}>Open opdracht</button>
        </li>)}
      </ol>
    </section>}
    {detail && <article ref={detailRef} tabIndex={-1} aria-label="Geopende hulpopdracht" className="card work-detail">
      <button disabled={busy} onClick={() => act('related', detail.work_id)}>Bekijk samenhangende opdrachten</button>
      <h3>Opdracht</h3><p style={{ whiteSpace: 'pre-wrap' }}>{detail.task}</p>
      <section className="work-conversation" aria-label="Oorspronkelijk gesprek">
        <h4>Oorspronkelijk gesprek</h4>
        {detail.origin?.state === 'available' ? <>
          <p>{detail.origin.channel} · {timestamp(detail.origin.occurred_at)}</p>
          <p className="message user" style={{ whiteSpace: 'pre-wrap' }}>Jij: {detail.origin.input}</p>
          {detail.origin.input_truncated && <small>Fragment van de oorspronkelijke vraag.</small>}
          {detail.origin.reply && <p className="message eva" style={{ whiteSpace: 'pre-wrap' }}>Eva: {detail.origin.reply}</p>}
          {detail.origin.reply_truncated && <small>Fragment van het oorspronkelijke antwoord.</small>}
          {!detail.origin.reply && <p>Geen opgeslagen eerste antwoord beschikbaar.</p>}
        </> : <p>{detail.origin?.reason || 'Geen toegankelijke exacte gespreksbron beschikbaar.'}</p>}
        <a href="/internal/v1/dashboard/conversation">Verder praten met Eva</a>
      </section>
      {Array.isArray(detail.corrections) && detail.corrections.length > 0 && <section aria-label="Bewaarde bijsturing">
        <h4>Bewaarde bijsturing</h4>
        <p>Deze aanwijzingen gaan mee bij hervatting. Het oorspronkelijke werk en eerdere resultaten blijven bewaard.</p>
        {detail.corrections.map((item, index) => <p key={index} style={{ whiteSpace: 'pre-wrap' }}>
          <strong>{timestamp(item.recorded_at)}</strong><br />{item.instruction}
        </p>)}
      </section>}

      <p>{labels[detail.state]} · poging {detail.generation}</p>
      <p>Aangemaakt: {timestamp(detail.created_at)}{detail.result?.completed_at && <> · Afgerond: {timestamp(detail.result.completed_at)}</>}</p>
      {typeof detail.parent_work_id === 'string' && detail.parent_work_id !== detail.work_id && <p>
        {detail.generation === 1 ? "Deze opdracht bouwt voort op eerder onderzoek." : "Deze poging vervolgt een eerdere opdracht."} <button disabled={busy} onClick={() => act('get', detail.parent_work_id)}>Vorige poging bekijken</button>
      </p>}
      {(page?.jobs || []).filter(job => job.parent_work_id === detail.work_id).map(job => <p key={job.work_id}>
        {job.generation === 1 ? "Vervolgonderzoek" : "Vervolgpoging " + job.generation}: {labels[job.state]} <button disabled={busy} onClick={() => act('get', job.work_id)}>Vervolgpoging openen</button>
      </p>)}
      <details><summary>Gemeten verbruik van deze poging</summary>
        <dl className="work-usage"><dt>Modelantwoorden</dt><dd>{measured(detail.usage?.completed_model_responses)}</dd>
          <dt>Toolaanroepen</dt><dd>{measured(detail.usage?.tool_calls)}</dd>
          <dt>Inputtokens</dt><dd>{measured(detail.usage?.input_tokens)}</dd>
          <dt>Outputtokens</dt><dd>{measured(detail.usage?.output_tokens)}</dd>
          <dt>Kosten</dt><dd>{Number.isSafeInteger(detail.usage?.cost_usd_micros) && detail.usage.cost_usd_micros >= 0
            ? new Intl.NumberFormat('nl-NL', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 }).format(detail.usage.cost_usd_micros / 1000000)
            : 'Onbekend'}</dd></dl>
        <p>Dit betreft alleen deze poging, niet eerdere pogingen of het abonnementstegoed. Ontbrekende metingen zijn geen nulverbruik.</p>
      </details>
      {typeof detail.failure_description === 'string' && <p role="status">{detail.failure_description}</p>}
      {typeof detail.delivery?.description === 'string' && <p>{detail.delivery.description}</p>}
      {['admitted', 'call_started'].includes(detail.state) && !detail.stop_requested
        && <button disabled={busy} onClick={() => act('stop', detail.work_id)}>Stop deze hulpopdracht</button>}
      {resumable.has(detail.state) && <>
        <p>Hervatten start een nieuwe begrensde poging en kan opnieuw modelverbruik opleveren. De eerdere poging blijft bewaard.</p>
        <button disabled={busy} onClick={() => act('resume', detail.work_id)}>Hervatten met nieuwe poging</button>
      </>}
      {detail.scope === 'private_digital_worker' && !['succeeded', 'verified'].includes(detail.state) && <form onSubmit={event => {
        event.preventDefault();
        if (!busy && correction.trim()) commands.current('revise_digital', detail.work_id, true, correction.trim());
      }}>
        <h3>Opdracht bijsturen</h3>
        <label>Wat moet Eva anders doen?<br /><textarea value={correction} maxLength={2000} rows={3}
          disabled={busy} onChange={event => setCorrection(event.target.value)} style={{ width: '100%' }} /></label>
        <p>De oude poging stopt; daarna volgt één hervatting met je wijziging. Eerdere acties blijven bewaard. Een begonnen actie kan nog afronden.</p>
        <button disabled={busy || !correction.trim()} type="submit">Bewaar bijsturing en hervat</button>
      </form>}
      {validProgress(detail.progress) && <section aria-label="Uitvoerplan en voortgang" className="work-progress">
        <h3>Uitvoerplan</h3>
        <p>Bijgewerkt: {timestamp(detail.progress.updated_at)}. Eva’s werknotities; de stappen zijn niet onafhankelijk gecontroleerd.</p>
        <ol>{detail.progress.steps.map(step => <li key={step.id} className={`work-step ${step.state}`}>
          <strong>{step.title}</strong> <span>{progressLabels[step.state]}</span>
          {step.evidence && <p>{step.evidence}</p>}
        </li>)}</ol>
        {detail.progress.handoff && <><h4>Stand en volgende actie</h4><p style={{ whiteSpace: 'pre-wrap' }}>{detail.progress.handoff}</p></>}
        <p>Bij hervatten blijft dit plan beschikbaar. Het plan zelf start geen nieuwe poging.</p>
      </section>}
      <h3>Opgeslagen resultaat</h3>
      {detail.result_available && detail.result ? <>
        <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{readable(detail.result.output).slice(0, 600)}{readable(detail.result.output).length > 600 ? '…' : ''}</p>
        <button onClick={() => setShowFullResult(value => !value)}>{showFullResult ? 'Volledig resultaat verbergen' : 'Volledig resultaat tonen'}</button>
        {showFullResult && <><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{readable(detail.result.output)}</pre>
          <button onClick={downloadResult}>Resultaat downloaden</button></>}
      </> : <p>Geen afgerond resultaat beschikbaar.</p>}
    </article>}
  </section>;
}
