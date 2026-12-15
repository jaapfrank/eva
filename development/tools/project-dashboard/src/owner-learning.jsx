import React from 'react';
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

export default function OwnerLearning({ learning }) {
  return <section className="owner-panel" aria-label="Leerhistorie"><h2>Leren en dromen</h2>
    <p>Reflectie, voorstellen en werkelijk toepassen zijn afzonderlijke stappen. Deze pagina leest bestaande registraties en start geen verbeterproef.</p>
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
