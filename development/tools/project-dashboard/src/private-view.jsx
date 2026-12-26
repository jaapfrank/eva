import React from 'react';
import { flushSync } from 'react-dom';

export default function PrivateView({ children, work = false, title, label, blocked, onConceal }) {
  // A slow request or a pending confirmation must not pause privacy checks.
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
      flushSync(() => { onConceal?.(); setAccess('checking'); });
    }
    async function check() {
      if (away || document.hidden || controller) return;
      const current = new AbortController();
      controller = current;
      const deadline = setTimeout(() => current.abort(), 2000);
      try {
        const response = await fetch(work ? '/internal/v1/dashboard/work/privacy' : '/internal/v1/dashboard/privacy', {
          credentials: 'same-origin',
          ...(work ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' } : {}),
          cache: 'no-store', redirect: 'error', signal: current.signal });
        if (!response.ok || (await response.json()).state !== 'private' || current.signal.aborted) {
          throw new Error();
        }
        if (controller !== current || away || document.hidden) return;
        setAccess('private');
        timer = setTimeout(check, 3000);
      } catch {
        if (controller === current) { onConceal?.(); setAccess('denied'); }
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
  }, [attempt, work, onConceal]);
  if (access === 'private') return children;
  return <section className={work ? 'owner-work' : 'owner-panel'} aria-label={label || title}>
    <h2>{title}</h2>
    {access === 'denied' ? <>
      <p role="alert">{blocked} De privétoegang kon niet worden bevestigd.</p>
      <button onClick={() => { setAccess('checking'); retry(); }}>Toegang opnieuw controleren</button>
    </> : <p role="status">Privétoegang controleren…</p>}
  </section>;
}
