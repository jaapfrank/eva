import React from 'react';

const base = '/internal/v1/dashboard/cortex';

// Never download family, network or provider details to render this summary.
export default function OwnerLivingCortex() {
  const [message, setMessage] = React.useState('Meting ophalen…');
  const current = React.useRef(null);
  const expiry = React.useRef(null);

  const clear = React.useCallback(() => {
    current.current?.abort();
    clearTimeout(expiry.current);
    setMessage('Geen actuele meting beschikbaar.');
  }, []);

  const load = React.useCallback(async () => {
    clear();
    if (document.hidden) return;
    const controller = new AbortController();
    current.current = controller;
    expiry.current = setTimeout(clear, 30000);
    try {
      const response = await fetch(base + '/analysis', {
        credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal,
      });
      if (!response.ok) return;
      const result = await response.json();
      if (controller.signal.aborted || document.hidden) return;
      const count = result.analyzed_signals;
      const stamp = result.analyzed_at;
      if (stamp === null && count === null) {
        setMessage('Sinds de laatste start is er nog geen analyse uitgevoerd.');
      } else if (Number.isSafeInteger(count) && count >= 0 && typeof stamp === 'string' && Number.isFinite(Date.parse(stamp))) {
        setMessage('Onderzochte signalen uit de gesprekskern · ' + count + ' · ' + new Date(stamp).toLocaleString('nl-NL'));
      }
    } catch {
      // The old measurement was already cleared before the request.
    }
  }, [clear]);

  React.useEffect(() => {
    const changed = () => document.hidden ? clear() : void load();
    changed();
    document.addEventListener('visibilitychange', changed);
    return () => {
      current.current?.abort();
      clearTimeout(expiry.current);
      document.removeEventListener('visibilitychange', changed);
    };
  }, [clear, load]);

  return <section className="owner-panel" aria-label="Signalen uit de gesprekskern">
    <h2>Laatste analyse</h2>
    <p role="status">{message}</p>
    <div className="memory-actions">
      <button type="button" onClick={load}>Meting vernieuwen</button>
      <a className="owner-primary" href={base}>Open het 3D-dashboard</a>
    </div>
  </section>;
}
