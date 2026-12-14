import React from 'react';
const stages = { candidate: 'Kandidaat voorgesteld', evaluation: 'Vergelijking uitgevoerd', selection: 'Keuze vastgelegd', review: 'Klaargezet voor onafhankelijke beoordeling', application_request: 'Toepassing aangevraagd', application_status: 'Toepassingsstatus vastgelegd' };
const states = { reference_retained: 'Referentie behouden', tie_reference_retained: 'Gelijkspel · referentie behouden', baseline_retained: 'Referentie behouden', candidate_selected: 'Kandidaat geselecteerd', completed: 'Proces afgerond', queued: 'Ingepland', waiting: 'Wacht op vervolg', rejected: 'Afgewezen', unconfirmed: 'Niet bevestigd' };
const date = value => value ? new Date(value).toLocaleString('nl-NL') : 'Niet vastgelegd';

function validReport(report, counts) {
  return typeof report?.checked_at === 'string' && Number.isFinite(Date.parse(report.checked_at))
    && counts.every(key => Number.isSafeInteger(report[key]) && report[key] >= 0);
}

function CheckedAt({ at }) {
  return <small>Laatste controle op <time dateTime={new Date(at).toISOString()}>{date(at)}</time></small>;
}

function CoreLearning({ report }) {
  const counts = ['observations', 'rejected', 'incomplete', 'corrections', 'rules', 'before', 'after', 'cases', 'uses'];
  if (!validReport(report, counts) || report.rejected > report.observations
      || report.before > report.cases || report.after > report.cases) {
    return <p>Er zijn nog geen leerresultaten voor de kern beschikbaar.</p>;
  }
  return <>
    <CheckedAt at={report.checked_at} />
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
          <small>Eva test beide versies op dezelfde eerdere uitkomsten.</small>
        </> : <p>Nog geen eerdere uitkomsten vergeleken.</p>}
      </article>
      <article className="card">
        <strong>{report.rules} {report.rules === 1 ? 'actieve regel' : 'actieve regels'}</strong>
        <p>Advies later {report.uses} keer toegepast</p>
        <small>Of de opdracht slaagde, blijkt hier niet uit.</small>
      </article>
    </div>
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
