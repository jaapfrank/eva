import React from 'react';

const known = row => row && typeof row.name === 'string' && row.name.trim() && row.name.length <= 60
  && typeof row.project_id === 'string' && ['git', 'outputs'].includes(row.kind)
  && ['recent', 'stale', 'unknown'].includes(row.status)
  && (row.status === 'unknown' || (row.kind === 'outputs'
    ? Number.isSafeInteger(row.output_count) && row.output_count >= 0
    : typeof row.branch === 'string' && (row.status === 'stale' || (typeof row.latest?.subject === 'string'
      && /^[a-f0-9]{12}$/.test(row.latest?.revision) && Number.isFinite(Date.parse(row.latest?.at))))));

export async function readProjects(endpoint, signal) {
  const response = await fetch(endpoint + '/projects', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
  });
  if (response.status === 401 || response.status === 403) throw new Error('Toegang tot privéwerk is verlopen.');
  if (!response.ok) return null;
  const data = await response.json().catch(() => null);
  return data?.contract === 'EvaOwnerProjects/v1' && Array.isArray(data.projects)
    && data.projects.length <= 7 && data.projects.every(known) ? data.projects : null;
}

function moment(value) {
  return new Date(value).toLocaleString('nl-NL', { dateStyle: 'medium', timeStyle: 'short' });
}

function LastChange({ project }) {
  if (project.status === 'unknown') return <p>Bron nu niet bereikbaar</p>;
  if (project.kind === 'outputs') return <>
    <p>{project.output_count} {project.output_count === 1 ? 'bestand' : 'bestanden'} in de resultaatmap</p>
    {project.last_change && <small>Laatst gewijzigd op {moment(project.last_change)}</small>}
  </>;
  if (project.status === 'stale') return <p>Geen commit in de afgelopen 14 dagen</p>;
  const { subject, revision, at } = project.latest;
  return <><p>{subject}</p><small>{moment(at)} · <code>{revision.slice(0, 8)}</code></small></>;
}

const linked = project => project.codex_session === 'linked' && project.project_id !== 'alle'
  && /^[a-z0-9][a-z0-9_-]{0,47}$/.test(project.project_id);

export default function ProjectActivity({ projects, busy, onSearch }) {
  if (projects === null) return <p>Projectbronnen tijdelijk niet beschikbaar.</p>;
  if (!projects?.length) return null;
  return <section aria-label="Mijn projecten" className="project-activity">
    <h3>Mijn projecten</h3>
    <div>{projects.map(project => <article key={project.project_id}>
      <strong>{project.name}</strong>
      <small>{project.kind === 'outputs' ? 'Resultaatmap' : 'Git · ' + project.branch}</small>
      <LastChange project={project} />
      {linked(project) && <small className="project-codex">
        <span>Codex gekoppeld</span>
        <code>/codex {project.project_id} &lt;opdracht&gt;</code>
      </small>}
      <button disabled={busy} onClick={() => onSearch(project.name)}>Zoek opdrachten met “{project.name}”</button>
    </article>)}</div>
    {projects.some(linked) && <p>
      Ik hervat een sessie alleen als jij mij privé een opdracht stuurt. Voor alle gekoppelde projecten gebruik je{' '}
      <code>/codex alle &lt;opdracht&gt;</code>.
    </p>}
  </section>;
}
