import React from 'react';
import { readPrivateWork } from './project-activity';
const stages = { candidate: 'Kandidaat voorgesteld', evaluation: 'Vergelijking uitgevoerd', selection: 'Keuze vastgelegd', review: 'Klaargezet voor onafhankelijke beoordeling', application_request: 'Toepassing aangevraagd', application_status: 'Toepassingsstatus vastgelegd' };
const states = { reference_retained: 'Referentie behouden', tie_reference_retained: 'Gelijkspel · referentie behouden', baseline_retained: 'Referentie behouden', candidate_selected: 'Kandidaat geselecteerd', completed: 'Proces afgerond', queued: 'Ingepland', waiting: 'Wacht op vervolg', rejected: 'Afgewezen', unconfirmed: 'Niet bevestigd' };
const date = value => value ? new Date(value).toLocaleString('nl-NL') : 'Niet vastgelegd';

function validCounts(report, counts) {
  return counts.every(key => Number.isSafeInteger(report?.[key]) && report[key] >= 0);
}

function validReport(report, counts) {
  return typeof report?.checked_at === 'string' && Number.isFinite(Date.parse(report.checked_at))
    && validCounts(report, counts);
}

function CheckedAt({ at }) {
  return <small>Laatste controle op <time dateTime={new Date(at).toISOString()}>{date(at)}</time></small>;
}

function Holdout({ report }) {
  const { holdout_count: total, holdout_before: before, holdout_after: after } = report;
  if (!validCounts(report, ['holdout_count', 'holdout_before', 'holdout_after'])
      || before > total || after > total || total > report.cases) {
    return <small>Geen onafhankelijke meting beschikbaar.</small>;
  }
  if (!total) return <small>Nog geen aparte testgevallen.</small>;
  return <small>Op {total} apart gehouden {total === 1 ? 'geval' : 'gevallen'} had de vorige versie {before} goed en het voorstel {after}.</small>;
}

function validImpact(row) {
  return typeof row?.version === 'string' && /^[a-f0-9]{64}$/.test(row.version)
    && typeof row.started_at === 'string' && typeof row.ended_at === 'string'
    && Date.parse(row.started_at) <= Date.parse(row.ended_at)
    && validCounts(row, ['opportunities', 'advised', 'bypassed', 'changed', 'unchanged', 'verified', 'failed', 'pending'])
    && row.opportunities === row.advised + row.bypassed + row.pending
    && row.advised === row.changed + row.unchanged && row.verified + row.failed <= row.changed
    && ((row.unchanged_verified === undefined && row.unchanged_failed === undefined)
        || (validCounts(row, ['unchanged_verified', 'unchanged_failed'])
            && row.unchanged_verified + row.unchanged_failed <= row.unchanged));
}

function NextAction({ total, verified, failed, children }) {
  if (!total) return <p>0 keer {children}</p>;
  return <p>{total} keer {children}
    {verified !== undefined && <><br /><small>Eerstvolgende actie<br />
      {verified} gelukt · {failed} mislukt · {total - verified - failed} onbekend</small></>}
  </p>;
}

function DecisionWindow({ row }) {
  return <article className="card">
    <strong>Versie {row.version.slice(0, 12)}</strong><br />
    <small><time dateTime={row.started_at}>{date(row.started_at)}</time> tot <time dateTime={row.ended_at}>{date(row.ended_at)}</time></small>
    {row.opportunities === 0 ? <p>Geen passende beslismomenten in deze periode.</p> : <>
      <p>{row.opportunities} keer van toepassing<br />
        {row.advised} keer advies meegegeven<br />
        {row.bypassed} keer overgeslagen bij directe actie<br />
        {row.pending} keer nog geen terugmelding</p>
      <NextAction total={row.changed} verified={row.verified} failed={row.failed}>
        door advies van gespreksmodel naar werkmodel gewisseld
      </NextAction>
      <NextAction total={row.unchanged} verified={row.unchanged_verified} failed={row.unchanged_failed}>
        advies zonder aantoonbare modelwissel
      </NextAction>
    </>}
  </article>;
}

function DecisionImpact({ windows }) {
  if (!Array.isArray(windows) || !windows.length || windows.length > 4 || !windows.every(validImpact)) {
    return <p>Geen praktijkmeting per versie beschikbaar.</p>;
  }
  return <>
    <div className="component-health">{windows.map(row =>
      <DecisionWindow key={row.version + row.started_at} row={row} />)}</div>
    {windows.some(row => row.advised > 0) && <small>De controle geldt voor één actie. Of het advies hielp om de hele opdracht af te ronden, blijft onbekend.</small>}
  </>;
}

function Practice({ report }) {
  if (report == null) return null;
  const counts = ['incidents', 'trials', 'advised', 'verified', 'failed', 'unresolved',
    'timed', 'elapsed_ms', 'measured', 'input_tokens', 'output_tokens', 'tool_calls'];
  if (!validCounts(report, counts) || report.verified + report.failed + report.unresolved !== report.advised
      || report.timed > report.advised || report.measured > report.advised
      || (!report.timed && report.elapsed_ms)
      || (!report.measured && (report.input_tokens || report.output_tokens || report.tool_calls))) {
    return <p>Geen betrouwbare meting van de vervolgstappen beschikbaar.</p>;
  }
  return <>
    <h3>AIDE² · Wat volgde op het advies?</h3>
    <div className="component-health">
      <article className="card">
        <strong>Van ervaring naar advies</strong>
        <p>{report.incidents} {report.incidents === 1 ? 'incident' : 'incidenten'} · {report.trials} {report.trials === 1 ? 'proef' : 'proeven'}</p>
        <small>{report.advised} keer advies gegeven</small>
      </article>
      <article className="card">
        <strong>Eerste uitlezing na advies</strong>
        <p>{report.verified} bevestigd · {report.failed} mislukt · {report.unresolved} nog onbewezen</p>
        <small>Deze controle zegt alleen iets over de uitlezing. Of de hele opdracht is afgerond, blijft onbekend.</small>
      </article>
      <article className="card">
        <strong>Gemeten modelgebruik</strong>
        <p>{report.timed ? <>{report.elapsed_ms} ms in totaal bij {report.timed} van {report.advised} adviezen</> : 'Geen tijdmeting beschikbaar.'}</p>
        <small>{report.measured ? <>Bij {report.measured} van {report.advised} adviezen samen<br />
          {report.input_tokens} invoertokens · {report.output_tokens} uitvoertokens · {report.tool_calls} keer een hulpmiddel aangeroepen</>
          : 'Geen verbruiksmeting beschikbaar.'}</small>
      </article>
    </div>
  </>;
}

function CoreLearning({ report }) {
  const counts = ['observations', 'rejected', 'incomplete', 'corrections', 'rules', 'before', 'after', 'cases', 'uses'];
  if (!validReport(report, counts) || report.rejected > report.observations
      || report.before > report.cases || report.after > report.cases) {
    return <p>Er zijn nog geen leerresultaten voor de kern beschikbaar.</p>;
  }
  // The core stops using advice 30 minutes after its last valid review.
  const age = Date.now() - Date.parse(report.checked_at);
  const stale = age < 0 || age >= 30 * 60 * 1000;
  return <>
    <CheckedAt at={report.checked_at} />
    {stale && <p>Deze controle is niet meer actueel. De getoonde cijfers gelden voor de laatste meting.</p>}
    <div className="component-health">
      <article className="card">
        <strong>Resultaten van diensten</strong>
        <p>{report.observations} gecontroleerd · {report.rejected} negatief</p>
        <small>
          {report.incomplete} {report.incomplete === 1 ? 'onvoltooide privéopdracht' : 'onvoltooide privéopdrachten'}<br />
          {report.corrections} {report.corrections === 1 ? 'correctie' : 'correcties'} op bewaarde opdrachten
          {Number.isSafeInteger(report.clarifications) && report.clarifications >= 0 && <>
            <br />{report.clarifications} {report.clarifications === 1 ? 'herformulering' : 'herformuleringen'} na een antwoord
          </>}
        </small>
      </article>
      <article className="card">
        <strong>Juiste inschattingen</strong>
        {report.cases ? <>
          <p>Vóór de selectie {report.before} van {report.cases}<br />Na de selectie {report.after} van {report.cases}</p>
        </> : <p>Nog geen eerdere uitkomsten vergeleken.</p>}
        <Holdout report={report} />
      </article>
      <article className="card">
        <strong>{report.rules} {report.rules === 1 ? 'regel' : 'regels'} bij de laatste controle</strong>
        <p>In totaal {report.uses} keer advies meegegeven</p>
        <small>Deze teller zegt niet of Eva haar keuze heeft veranderd.</small>
      </article>
    </div>
    <h3>AIDE² · Beslissingen in de praktijk</h3>
    <DecisionImpact windows={report.impact} />
    <Practice report={report.practice} />
  </>;
}

function SkillCheck({ report }) {
  const counts = ['skills', 'checked', 'cases', 'passed', 'failed', 'untested', 'repaired', 'uses', 'model_calls'];
  if (!validReport(report, counts) || report.passed > report.cases || report.checked > report.skills) {
    return <p>Er is nog geen controleoverzicht beschikbaar.</p>;
  }
  return <>
    <CheckedAt at={report.checked_at} />
    <div className="component-health">
      <article className={report.failed ? 'card component-attention' : 'card'}>
        <strong>Vaardigheden</strong>
        <p>{report.skills ? report.checked + ' van ' + report.skills + ' getest' : 'Nog geen vaardigheden opgeslagen'}</p>
        <small>{report.failed} niet geslaagd · {report.untested} ongetest · {report.repaired} hersteld</small>
      </article>
      <article className="card">
        <strong>Testgevallen</strong>
        <p>{report.cases ? report.passed + ' van ' + report.cases + ' geslaagd' : 'Geen testgevallen uitgevoerd'}</p>
        <small>{report.model_calls} {report.model_calls === 1 ? 'modelaanroep' : 'modelaanroepen'} voor herstel</small>
      </article>
      <article className="card">
        <strong>Gebruik in de praktijk</strong>
        <p>{report.uses} keer succesvol uitgevoerd</p>
        <small>Alleen gebruik buiten de tests telt mee.</small>
      </article>
    </div>
  </>;
}

const channels = { telegram: 'Telegram', dashboard: 'Dashboard', voice: 'Spraak' };
const turnStates = { reply_committed: 'Antwoord vastgelegd', silent: 'Geen antwoord', stopped: 'Gestopt', failed: 'Mislukt', open: 'Nog open' };
const stepKinds = { model: 'Modelaanvraag', tool: 'Hulpmiddel', stop: 'Stopverzoek', reply: 'Antwoord', telegram: 'Telegram', work: 'Poging' };
const stepStates = {
  model: { admitted: 'Toegelaten', recorded: 'Afgerond', failed: 'Mislukt' },
  tool: { admitted: 'Toegelaten', prepared: 'Voorbereid', dispatch_admitted: 'Verzending toegestaan',
    dispatched: 'Verzonden', proof_recorded: 'Bewijs vastgelegd', conflict: 'Tegenstrijdige informatie',
    timed_out: 'Wachttijd verstreken', rejected: 'Geweigerd', failed: 'Mislukt', needs_help: 'Hulp nodig' },
  stop: { requested: 'Aangevraagd' },
  reply: { reply_committed: 'Vastgelegd', silent: 'Geen antwoord' },
  telegram: { delivery_acknowledged: 'Ontvangst bevestigd door Telegram', delivery_ambiguous: 'Bezorging onzeker' },
  work: { admitted: 'Toegelaten', call_started: 'Gestart', succeeded: 'Resultaat gemeld',
    verified: 'Werkresultaat gecontroleerd', ambiguous: 'Uitkomst onzeker', failed: 'Mislukt',
    needs_help: 'Hulp nodig', stopped: 'Gestopt', delivery_claimed: 'Bezorging opgepakt',
    delivery_ambiguous: 'Ontvangst door kanaal onzeker', delivery_acknowledged: 'Ontvangst bevestigd door kanaal' },
};
const known = (labels, key) => typeof key === 'string' && Object.hasOwn(labels, key);
const validTime = value => typeof value === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(value)
  && Number.isFinite(Date.parse(value));
const traceText = value => typeof value === 'string' && value.length <= 1000 && Array.from(value).length <= 500;

function timedStep(step) {
  return (step.kind === 'model' && ['recorded', 'failed'].includes(step.status))
    || (step.kind === 'tool' && ['proof_recorded', 'failed', 'conflict', 'timed_out', 'needs_help', 'rejected'].includes(step.status));
}

function validTrace(row) {
  if (!Array.isArray(row?.steps) || row.steps.length > 513) return false;
  const work = row.steps.filter(step => step?.kind === 'work').length;
  const telegram = row.steps.filter(step => step?.kind === 'telegram').length;
  return work <= 256 && telegram <= (row.channel === 'telegram' ? 1 : 0) && row.steps.length - work - telegram <= 256
    && typeof row?.id === 'string' && /^[a-f0-9]{64}$/.test(row.id) && validTime(row.at)
    && known(channels, row.channel) && known(turnStates, row.status)
    && [row.question, row.answer, row.next_step].every(traceText)
    && row.steps.every(step =>
      validTime(step?.at) && known(stepStates, step.kind) && known(stepStates[step.kind], step.status)
      && Number.isSafeInteger(step.index) && step.index >= 0
      && (!Object.hasOwn(step, 'elapsed_ms') || (timedStep(step) && validCounts(step, ['elapsed_ms'])))
      && (step.action === '' || (step.kind === 'tool' && typeof step.action === 'string'
          && /^[a-z][a-z0-9_]{0,63}$/.test(step.action))));
}

function Disclosure({ title, children }) {
  // A collapsed view must not keep private excerpts in the document.
  const [open, setOpen] = React.useState(false);
  return <details className="card" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary style={{ cursor: 'pointer' }}><strong>{title}</strong></summary>
    {open && children}
  </details>;
}

function OwnerTraces() {
  const [traces, setTraces] = React.useState();
  React.useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    readPrivateWork('/internal/v1/dashboard/work/traces', signal).then(data => {
      if (!signal.aborted) setTraces(Array.isArray(data?.traces) ? data.traces : null);
    }).catch(() => { if (!signal.aborted) setTraces(null); });
    return () => controller.abort();
  }, []);
  if (traces === undefined) return <p role="status">Gesprekken ophalen…</p>;
  if (traces === null) return <p role="alert">Open het lokale eigenaarsdashboard om gesprekken te bekijken.</p>;
  const unique = new Map(traces.filter(validTrace).map(row => [row.id, row]));
  const rows = [...unique.values()].sort((a, b) => Date.parse(b.at) - Date.parse(a.at)).slice(0, 30);
  if (!rows.length) return <p>Geen gesprekken beschikbaar.</p>;
  return <>
    <small>Alleen voor de eigenaar. Je ziet maximaal 30 recente gesprekken.
      Een vastgelegd antwoord of een verzonden opdracht bewijst nog geen geslaagde uitvoering.</small>
    {rows.map((row, i) => <Disclosure key={row.id}
      title={channels[row.channel] + ' · ' + date(row.at) + ' · ' + turnStates[row.status]}>
      <TraceContent row={row} history={rows.slice(i + 1)} />
    </Disclosure>)}
  </>;
}

function previousTurn(row, history) {
  // Compare only within the currently authorized page. Never group hidden,
  // truncated or unanswered requests, even when their placeholders match.
  // A voice channel can span several rooms. The private trace has no device binding.
  if (row.channel === 'voice') return;
  if (!row.question.trim() || row.question.includes('[afgeschermd]') || row.question.endsWith('…')
      || row.status !== 'reply_committed') return;
  const [previous, older] = history.filter(item => item.channel === row.channel && item.question === row.question);
  if (previous?.status !== 'reply_committed' || Date.parse(previous.at) >= Date.parse(row.at)
      || (older && Date.parse(older.at) === Date.parse(previous.at))) return;
  return previous;
}

function StepTime({ step, previous }) {
  if (!timedStep(step)) return null;
  if (step.elapsed_ms === undefined) return <small> · Duur onbekend</small>;
  const earlier = step.action && step.status === 'proof_recorded' && previous?.steps.filter(item =>
    item.kind === 'tool' && item.index === step.index && item.action === step.action
    && item.status === step.status && item.elapsed_ms !== undefined);
  return <> · <strong>{step.elapsed_ms} ms</strong>
    {earlier?.length === 1 && <small> · Bij de vorige gelijke vraag in dit kanaal {earlier[0].elapsed_ms} ms</small>}
  </>;
}

function TraceSteps({ steps, previous }) {
  return <ol>{steps.map((step, i) =>
    <li key={i}>
      <small><time dateTime={step.at}>{date(step.at)}</time></small><br />
      {stepKinds[step.kind]}{step.index > 0 && ' ' + step.index}{step.action && <> · <code>{step.action}</code></>}
      {' · '}{stepStates[step.kind][step.status]}<StepTime step={step} previous={previous} />
    </li>)}</ol>;
}

function TraceContent({ row, history }) {
  const foreground = row.steps.filter(step => step.kind !== 'work');
  const work = row.steps.filter(step => step.kind === 'work');
  const models = new Set(foreground.filter(step => step.kind === 'model').map(step => step.index)).size;
  const tools = new Set(foreground.filter(step => step.kind === 'tool').map(step => step.index)).size;
  return <>
    <p className="memory-excerpt"><strong>Vraag</strong><br />{row.question || 'Geen vraagtekst beschikbaar.'}</p>
    <p className="memory-excerpt"><strong>Antwoord van Eva</strong><br />{row.answer || 'Geen antwoordtekst beschikbaar.'}</p>
    <strong>Verloop</strong>
    {(tools > 0 || models > 0) && <p>
      {tools > 0 && <>{tools} {tools === 1 ? 'stap met een hulpmiddel' : 'stappen met hulpmiddelen'} · </>}
      {models
        ? models + (models === 1 ? ' modelaanvraag' : ' modelaanvragen')
        : 'Geen modelaanvraag geregistreerd'}<br />
      <small>Elke tijdmeting geldt voor één stap.</small></p>}
    {foreground.length ? <TraceSteps steps={foreground} previous={previousTurn(row, history)} /> : <p>Geen gespreksstappen vastgelegd.</p>}
    {work.length > 0 && <>
      <strong>Achtergrondwerk</strong>
      <TraceSteps steps={work} />
    </>}
    {row.steps.some(step => step.status === 'delivery_acknowledged') &&
      <small>De ontvangstbevestiging van het kanaal zegt niets over wie het bericht heeft gelezen.</small>}
    <p><strong>Volgende stap</strong><br />{row.next_step || 'Geen vervolgstap vastgelegd.'}</p>
  </>;
}

export default function OwnerLearning({ learning }) {
  return <section className="owner-panel" aria-label="Leerhistorie"><h2>Leren en dromen</h2>
    <p>Reflectie, voorstellen en werkelijk toepassen zijn afzonderlijke stappen. Deze pagina leest bestaande registraties en start geen verbeterproef.</p>
    <Disclosure title="Gesprekken en uitvoering"><OwnerTraces /></Disclosure>
    <h3>AIDE² · Leren in de kern van Eva</h3>
    <CoreLearning report={learning.core_learning} />
    <h3>AIDE² · Testresultaten en gebruik</h3>
    <SkillCheck report={learning.aide2} />
    <h3>Wat Eva over haar omgang met jou heeft afgeleid</h3>
    {learning.current_styles.map((style, i) => <article className="card" key={i}>
      <strong>{style.state === 'available' ? 'Bewaarde communicatiestijl' : style.state === 'absent' ? 'Nog geen bewaarde stijl voor deze ingang' : 'Deze stijl is nu niet bereikbaar'}</strong>
      {style.content && <p style={{ whiteSpace: 'pre-wrap' }}>{style.content}</p>}<small>{style.meaning}</small>
    </article>)}
    <h3>Afgeronde reflecties</h3>
    {!learning.reflections.length && <p>Nog geen eigen afgeronde reflectie geregistreerd.</p>}
    <div className="board">{learning.reflections.map(item => <article className="card" key={item.id}>
      <strong>{item.content_sha256 ? item.changed ? 'Afgeleid geheugen bijgewerkt' : 'Reflectie zonder inhoudswijziging' : 'Geen toepasbaar geheugen bevestigd'}</strong>
      <p>{date(item.at)} · {Number.isInteger(item.source_fact_count) ? item.source_fact_count + ' bronfeiten' : 'Bronaantal onbekend'}</p>
      <p>{item.later_context_at ? 'Later als gesprekscontext aangeboden: ' + date(item.later_context_at) : 'Nog geen later contextgebruik geregistreerd.'}</p>
      <small>{item.meaning}</small>
    </article>)}</div>
    {learning.reflections_truncated && <p>De twintig recentste eigen reflecties worden getoond.</p>}
    <h3>Kandidaten, beoordelingen en toepassingen</h3>
    {!learning.components.length && <p>Geen bij jouw huidige taken toegelaten verbeterregistratie gevonden. Dat bewijst geen toegepaste verbetering.</p>}
    <div className="board">{learning.components.map(item => <article className="card" key={item.id}>
      <strong>{item.applied ? 'Werkelijk geïnstalleerd volgens het ontvangstbewijs' : item.reference_retained ? 'Referentie behouden' : stages[item.stage] || 'Opgeslagen verbeterstap'}</strong>
      <p>{date(item.at)}{item.path ? ' · ' + item.path : ''}</p>
      {item.state && <p>{states[item.state] || item.state}</p>}
      {item.candidate_sha256 && <small>Kandidaat: {item.candidate_sha256.slice(0, 12)}</small>}
      <p><a href={'#/?section=work&work_id=' + encodeURIComponent(item.work_id)}>Bijbehorende opdracht openen</a></p>
      <small>{item.meaning}</small>
    </article>)}</div>
    {learning.components_truncated && <p>Dit is een begrensde selectie van recente eigen werk-/verbeterregistraties.</p>}
  </section>;
}
