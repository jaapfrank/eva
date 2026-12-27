import PrivateView from './private-view.jsx';
import React from 'react';
import OwnerLearning from './owner-learning.jsx';
import OwnerHousemateState from './owner-housemate-state.jsx';
import OwnerCurrentProjects from './owner-current-projects.jsx';
import OwnerHouseholdProvisions from './owner-household-provisions.jsx';
import { initiativeCardId } from './owner-current-projects.mjs';

const endpoint = '/internal/v1/dashboard/initiatives';
const labels = { working: 'Bezig', done: 'Resultaat klaar', stopped: 'Gestopt', attention: 'Aandacht nodig' };
const reviewLabels = {
  contact_pending: 'Eigen bericht klaar voor aflevering', contact_sending: 'Eigen bericht wordt afgeleverd',
  contact_delivered: 'Aflevering door het kanaal bevestigd', contact_expired: 'Eigen bericht niet verzonden',
  scheduled: 'Beoordeling gepland', working: 'Beoordeling bezig', waiting: 'Wacht op volgende stap',
  rejected: 'Modelantwoord afgewezen', silence: 'Bewust geen actie', adopted: 'Initiatief opgepakt', not_admitted: 'Geen initiatief gestart',
  abandoned: 'Afgesloten · verbruik onbekend', attention: 'Aandacht nodig', unknown: 'Uitkomst onbekend',
};
const isDate = value => typeof value === 'string' && Number.isFinite(Date.parse(value));
function validReview(review) {
  return review == null || (typeof review === 'object' && !Array.isArray(review)
    && isDate(review.updated_at) && typeof review.phase === 'string'
    && Object.hasOwn(reviewLabels, review.state)
    && ['reason', 'blocker', 'intent_id'].every(key => review[key] === null || typeof review[key] === 'string'));
}
function validLanes(lanes) {
  return lanes === undefined || (lanes && typeof lanes === 'object' && !Array.isArray(lanes)
    && ['private', 'household'].every(key => lanes[key] === undefined || (lanes[key] && typeof lanes[key] === 'object'
      && !Array.isArray(lanes[key]) && validReview(lanes[key].latest_review)
      && validReview(lanes[key].unresolved_review))));
}
function SilentReview({ review, household }) {
  const hasSource = review.phase === 'will_decided' && isDate(review.source_at);
  const source = household ? 'Gedeelde huisbeoordeling' : 'Privébeoordeling';
  let explanation = 'Er is geen afzonderlijke reden beschikbaar voor dit overzicht.';
  if (hasSource && household && review.silence_cause === 'household_empty') {
    explanation = 'Er was geen gedeelde informatie voor een huisbijdrage.';
  } else if (hasSource && !household && review.silence_cause === 'private_unchanged') {
    explanation = 'De privébronnen waren ongewijzigd.';
  }
  return <>
    <p>{hasSource ? <>{source} van <time dateTime={review.source_at}>
      {new Date(review.source_at).toLocaleString('nl-NL')}</time></> : 'Het tijdstip van de bron ontbreekt.'}</p>
    <p>{explanation}</p>
  </>;
}

function ReviewLane({ title, lane, busy, recover, household = false }) {
  const [confirming, setConfirming] = React.useState(false);
  const review = lane?.unresolved_review || lane?.latest_review;
  const blocked = review?.state === 'attention';
  const canClose = blocked && lane.unresolved_review === review && review.phase === 'will_usage_uncertain'
    && review.blocker === 'review_needs_help' && typeof review.thread_id === 'string'
    && review.thread_id.trim() && Number.isSafeInteger(review.revision) && review.revision > 0;
  return <article aria-label={title} style={{ borderLeft: `5px solid ${blocked ? '#b33932' : '#b1842f'}`, padding: '0 14px', margin: '16px 0' }}>
    <h4>{title}</h4>
    {review ? <>
      <p><strong style={{ color: blocked ? '#a12520' : undefined }}>{blocked ? 'Technisch vastgelopen · herstel nodig' : reviewLabels[review.state]}</strong></p>
      <p>Bijgewerkt: <time dateTime={review.updated_at}>{new Date(review.updated_at).toLocaleString('nl-NL')}</time></p>
      {review.state === 'rejected' && <p>Er is geen actie uitgevoerd op basis van dit antwoord.</p>}
      {review.blocker && <p>{review.blocker === 'background_budget'
        ? 'Het beschikbare achtergrondbudget laat deze stap nu niet toe.'
        : review.blocker === 'model_admission' ? 'De modelaanvraag wacht op toelating.'
        : review.blocker === 'initiative_mandate_unavailable' ? 'De benodigde toestemming ontbreekt.'
        : blocked ? 'Deze beoordeling is niet afgerond. Dat houdt deze initiatiefroute tegen.'
        : 'Deze stap kon nog niet worden uitgevoerd.'}</p>}
      {blocked && <p>Een recente beoordeling in de andere route heft deze blokkade niet op.</p>}
      {canClose && <div>
        <p>Het modelverbruik is onbekend. Je kunt deze beoordeling afsluiten zonder de opdracht te herhalen.
          Eva mag dan nieuwe aanleidingen beoordelen binnen de bestaande toestemming.</p>
        {confirming ? <div role="group" aria-label={title + ' afsluiten'}>
          <p>Deze beoordeling definitief afsluiten?</p>
          <button disabled={busy} onClick={() => setConfirming(false)}>Annuleren</button>
          <button disabled={busy} onClick={() => recover(review)}>Ja, afsluiten zonder herhaling</button>
        </div> : <button disabled={busy} onClick={() => setConfirming(true)}>Beoordeling afsluiten</button>}
      </div>}
      {!blocked && review.state === 'silence' && <SilentReview review={review} household={household} />}
    </> : lane && lane.latest_review === null
      ? <p>Er is voor deze route nog geen beoordeling geregistreerd.</p>
      : <p>De status van deze route is onbekend.</p>}
  </article>;
}
const checkLabels = {
  checking: 'Controle bezig bij het ophalen van dit overzicht.',
  no_source: 'Geen nieuwe geldige aanleiding gevonden in de beschikbare gegevens.',
  blocked: 'Controle overgeslagen. De voorwaarden waren niet vervuld.',
  waiting: 'Geen nieuwe beslissing. De route wacht op een volgende stap.',
  silence: 'Eva koos ervoor stil te blijven.',
  decision: 'Een actie is beoordeeld. Uitvoering en aflevering zijn daarmee nog niet bevestigd.',
  cancelled: 'De beoordeling is vervallen.',
  failed: 'De controle is mislukt of een bron was niet beschikbaar.',
  stale: 'De laatste meting is verouderd. De huidige activiteit is onbekend.',
  unknown: 'De uitkomst van de controle is onbekend.',
};

function PrivateCheck({ check }) {
  const valid = isDate(check?.at) && typeof check.state === 'string' && Object.hasOwn(checkLabels, check.state);
  return <article aria-label="Controle van privémomenten">
    <h4>Laatste controle van privémomenten</h4>
    {valid ? <>
      <p><strong>{checkLabels[check.state]}</strong></p>
      <p>Gestart op <time dateTime={check.at}>{new Date(check.at).toLocaleString('nl-NL')}</time></p>
    </> : check?.state === 'queued' && check.at === null
      ? <p>Controle aangevraagd. Nog geen meting sinds de start van Eva.</p>
      : <p>Geen meting beschikbaar sinds de start van Eva.</p>}
  </article>;
}

function ReviewStatus({ page, busy, recover }) {
  const latestResult = page.cards.map(card => card.result_at).filter(isDate).sort((a, b) => Date.parse(b) - Date.parse(a))[0];
  return <div aria-label="Laatste beoordelingen">
    <h3>Zelfstandige activiteit</h3>
    <PrivateCheck check={page.private_check} />
    <ReviewLane busy={busy} recover={recover} title="Privéoriëntatie" lane={page.review_lanes === undefined ? { latest_review: page.latest_review } : page.review_lanes.private} />
    <ReviewLane household busy={busy} recover={recover} title="Gedeeld huisinitiatief" lane={page.review_lanes?.household} />
    <p><strong>Laatst opgeslagen eigen resultaat:</strong> {latestResult
      ? <time dateTime={latestResult}>{new Date(latestResult).toLocaleString('nl-NL')}</time>
      : 'Nog geen opgeslagen resultaat in dit overzicht.'}</p>
    <p>Opslag bewijst nog geen aflevering of nut. Resultaten en jouw feedback staan hieronder.</p>
    {page.checked_at && <p>Overzicht opgehaald: <time dateTime={page.checked_at}>{new Date(page.checked_at).toLocaleString('nl-NL')}</time></p>}
  </div>;
}

export default function OwnerInitiatives({ onSource }) {
  return <PrivateView title="Eigen initiatieven" blocked="Je initiatieven en leerhistorie zijn afgeschermd.">
    <PrivateInitiatives onSource={onSource} />
  </PrivateView>;
}

function PrivateInitiatives({ onSource }) {
  const [page, setPage] = React.useState(null);
  const [error, setError] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const [notice, setNotice] = React.useState('');
  const refreshSequence = React.useRef(0);
  const recovering = React.useRef(false);
  const refresh = React.useCallback(async (signal) => {
    const sequence = ++refreshSequence.current;
    setPage(null); if (document.hidden) return;
    try {
    const response = await fetch(endpoint + '/history', { credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal });
    if (!response.ok) throw new Error('Eigen initiatieven zijn tijdelijk niet beschikbaar.');
    const data = await response.json();
    if (data.contract !== 'EvaOwnerInitiativeHistory/v1' || !Array.isArray(data.cards) || data.cards.length > 64
      || !Array.isArray(data.learning?.reflections) || !Array.isArray(data.learning?.components) || !Array.isArray(data.learning?.current_styles)
      || !validReview(data.latest_review) || !validLanes(data.review_lanes) || (data.checked_at !== undefined && !isDate(data.checked_at))) {
      throw new Error('Het initiatiefsoverzicht kon niet worden gelezen.');
    }
    if (sequence !== refreshSequence.current) return;
    setPage(data);
    setError('');
    } catch (e) {
      if (sequence !== refreshSequence.current || e.name === 'AbortError') return;
      setPage(null);
      setError(e.message);
    }
  }, []);
  React.useEffect(() => {
    let controller;
    const load = () => {
      if (recovering.current) return;
      controller?.abort(); controller = new AbortController();
      refresh(controller.signal).catch(e => { if (e.name !== 'AbortError') setError(e.message); }); };
    const visibility = () => {
      if (!recovering.current) ++refreshSequence.current;
      controller?.abort(); setPage(null); setNotice('');
      if (!document.hidden) load();
    };
    load(); document.addEventListener('visibilitychange', visibility); window.addEventListener('focus', load);
    return () => { ++refreshSequence.current; controller?.abort(); document.removeEventListener('visibilitychange', visibility); window.removeEventListener('focus', load); };
  }, [refresh]);
  async function recover(review) {
    if (busy || recovering.current || document.hidden) return;
    recovering.current = true;
    const sequence = ++refreshSequence.current;
    setBusy(true);
    setPage(null);
    setNotice('');
    try {
      const response = await fetch(endpoint + '/review/abandon', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ thread_id: review.thread_id, expected_revision: review.revision }),
      });
      if (!response.ok) throw new Error();
      const result = await response.json();
      if (result.contract !== 'EvaPrivateReviewRecovery/v1' || result.disposition !== 'abandoned'
          || result.usage !== 'unknown' || result.replayed !== false) throw new Error();
      if (sequence !== refreshSequence.current || document.hidden) return;
      recovering.current = false;
      setNotice('Beoordeling afgesloten zonder herhaling. Het verbruik blijft onbekend.');
      await refresh();
    } catch {
      if (sequence === refreshSequence.current && !document.hidden)
        setError('Afsluiten is niet bevestigd. Vernieuw het overzicht om de actuele status te controleren.');
    } finally {
      recovering.current = false;
      setBusy(false);
    }
  }
  async function stop(intent_id, followupOnly) {
    setBusy(true);
    setNotice('');
    try {
      const response = await fetch(endpoint + '/stop', { method: 'POST', credentials: 'same-origin',
        redirect: 'error', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ intent_id }) });
      if (!response.ok) throw new Error('Stoppen is niet bevestigd. Vernieuw het overzicht en probeer opnieuw.');
      const result = await response.json();
      if (result.intent_id !== intent_id || !['stopped', 'already_completed'].includes(result.status)) throw new Error('Stoppen is niet bevestigd.');
      if (followupOnly && result.followup_stopped !== true) throw new Error('Het stoppen van de terugmelding is niet bevestigd.');
      setNotice(followupOnly
        ? 'Terugmelding gestopt. Het resultaat blijft beschikbaar. Een bericht dat al onderweg was, kan nog aankomen.'
        : result.status === 'stopped'
        ? 'Gestopt. Eva begint geen volgende stap voor dit initiatief. Een al lopende berekening kan nog aflopen.'
        : 'Dit initiatief was al afgerond. Het resultaat blijft beschikbaar.');
      await refresh();
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }
  return <section aria-label="Eigen initiatieven">
    <h2>Eigen initiatieven</h2>
    <p>Wat Eva zelf heeft opgepakt, waarom, en wat het oplevert.</p>
    <OwnerHouseholdProvisions />
    <button disabled={busy} onClick={() => refresh().catch(e => setError(e.message))}>Vernieuwen</button>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!page && !error && <p>Initiatieven ophalen…</p>}
    {page && !error && <ReviewStatus page={page} busy={busy} recover={recover} />}
    {page && !error && <OwnerCurrentProjects page={page} openProject={intentId => {
      const target = document.getElementById(initiativeCardId(intentId));
      target?.scrollIntoView({ behavior: 'auto', block: 'start' });
      target?.focus({ preventScroll: true });
    }} />}
    {page && !error && <OwnerHousemateState onSource={onSource} />}
    {page && !error && <h3>Volledige historie, resultaten en bediening</h3>}
    {page && !error && !page.cards.length && <p>Nog geen eigen initiatief opgepakt.</p>}
    <div className="board">{!error && page?.cards.map(card => <InitiativeCard key={card.intent_id} card={card} busy={busy} stop={stop} refresh={refresh} />)}</div>
    {!error && page?.truncated && <p>De 64 laatst bijgewerkte initiatieven worden getoond.</p>}
    {!error && page?.learning && <OwnerLearning learning={page.learning} />}
  </section>;
}

function InitiativeCard({ card, busy, stop, refresh }) {
  const [feedback, setFeedback] = React.useState(''), [notice, setNotice] = React.useState(''), [sending, setSending] = React.useState(false), [full, setFull] = React.useState(null);
  const controller = React.useRef(null);
  React.useEffect(() => () => controller.current?.abort(), []);
  async function contribution() {
    controller.current?.abort(); const request = new AbortController(); controller.current = request;
    try { const response = await fetch(endpoint + '/' + encodeURIComponent(card.intent_id) + '/artifact', { credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: request.signal });
      if (!response.ok) throw new Error(); const text = await response.text(); if (text.length > 131072) throw new Error();
      if (!request.signal.aborted) setFull(text);
    } catch { if (!request.signal.aborted) setNotice('De volledige bijdrage is nu niet beschikbaar.'); }
  }
  async function submit(event) {
    event.preventDefault(); setSending(true); setNotice('');
    try { const response = await fetch(endpoint + '/feedback', { method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ intent_id: card.intent_id, feedback: feedback.trim() }) });
      if (!response.ok) throw new Error(); const result = await response.json();
      if (result.status !== 'recorded' || result.intent_id !== card.intent_id) throw new Error();
      await refresh();
    } catch { setNotice('Je feedback is niet bevestigd. Vernieuw eerst voordat je opnieuw verstuurt.'); }
    finally { setSending(false); }
  }
  return <article id={initiativeCardId(card.intent_id)} tabIndex={-1} className="card" aria-label={'Initiatief: ' + card.title}>
    <h3>{card.title}</h3><strong>{labels[card.status] || 'Status onbekend'}</strong>
    <p><strong>Aanleiding en eigen besluit</strong><br />{card.motivation}</p><p>{card.question}</p>
    <small>Opgepakt: {new Date(card.adopted_at).toLocaleString('nl-NL')}</small>
    {card.result_preview && <p style={{ whiteSpace: 'pre-wrap' }}>{card.result_preview}{card.result_truncated ? '…' : ''}</p>}
    {card.result_at && <p>Resultaat bewaard: {new Date(card.result_at).toLocaleString('nl-NL')}</p>}
    {card.work_id && <p><a href={'#/?section=work&work_id=' + encodeURIComponent(card.work_id)}>Uitvoering en resultaat openen</a></p>}
    {card.has_artifact && <button onClick={contribution}>Volledige bijdrage tonen</button>}
    {full !== null && <><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{full}</pre><button onClick={() => setFull(null)}>Bijdrage verbergen</button></>}
    <h4>Jouw echte feedback</h4><p>{card.feedback || 'Nog geen feedback ontvangen.'}</p><small>{card.feedback_later_use}</small>
    <form onSubmit={submit}><label>Feedback op deze bijdrage<textarea aria-label={'Feedback: ' + card.title} value={feedback} maxLength={800} onChange={e => setFeedback(e.target.value)} /></label>
      <button disabled={sending || !feedback.trim()}>Feedback bewaren</button></form>
    {notice && <p role="status">{notice}</p>}
    {card.can_stop && <button disabled={busy || sending} onClick={() => stop(card.intent_id, card.status === 'done')}>
      {card.status === 'done' ? 'Stop terugmelding' : 'Stop dit initiatief'}</button>}
  </article>;
}
