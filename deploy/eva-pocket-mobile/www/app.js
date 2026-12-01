(() => {
  'use strict';

  const STORAGE_KEY = 'eva_pocket_server_origin';
  const form = document.getElementById('connect-form');
  const urlInput = document.getElementById('server-url');
  const btnConnect = document.getElementById('btn-connect');
  const btnReset = document.getElementById('btn-reset');
  const statusEl = document.getElementById('status-msg');

  function setStatus(msg, isError = false) {
    statusEl.textContent = msg || '';
    statusEl.classList.toggle('error', Boolean(isError));
  }

  function normalizeOrigin(raw) {
    let val = String(raw || '').trim();
    if (!val) return '';
    if (!/^https?:\/\//i.test(val)) {
      val = 'https://' + val;
    }
    const parsed = new URL(val);
    if (parsed.protocol !== 'https:') {
      throw new Error('Gebruik altijd een veilige HTTPS-verbinding (https://…).');
    }
    return parsed.origin;
  }

  async function verifyAndOpen(origin, { auto = false } = {}) {
    btnConnect.disabled = true;
    setStatus(auto ? `Verbinden met ${origin}…` : 'Eva-server controleren…');
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 7000);
      const res = await fetch(`${origin}/internal/v1/appliance/ping`, {
        method: 'GET',
        cache: 'no-store',
        signal: controller.signal
      });
      clearTimeout(timer);
      if (!res.ok) {
        throw new Error(`Eva gaf status ${res.status} terug.`);
      }
      const data = await res.json().catch(() => ({}));
      if (!data || data.eva_appliance !== true) {
        throw new Error('Dit adres lijkt geen Eva-server te zijn.');
      }
      localStorage.setItem(STORAGE_KEY, origin);
      setStatus(`Verbonden met ${data.installation_name || 'Eva'} — openen…`);
      window.location.replace(`${origin}/?pocket=1`);
    } catch (err) {
      btnConnect.disabled = false;
      btnReset.hidden = false;
      const reason = err && err.name === 'AbortError'
        ? 'Time-out: controleer of je op thuis-Wi-Fi of Tailscale zit.'
        : (err && err.message ? err.message : 'Kon Eva niet bereiken.');
      setStatus(reason, true);
    }
  }

  form.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    try {
      const origin = normalizeOrigin(urlInput.value);
      if (!origin) {
        setStatus('Vul eerst het HTTPS-adres van jouw Eva-server in.', true);
        return;
      }
      await verifyAndOpen(origin, { auto: false });
    } catch (err) {
      setStatus(err.message || 'Ongeldig HTTPS-adres.', true);
    }
  });

  btnReset.addEventListener('click', () => {
    localStorage.removeItem(STORAGE_KEY);
    urlInput.value = '';
    btnReset.hidden = true;
    setStatus('Opgeslagen adres gewist. Vul een nieuw Eva-adres in.');
  });

  const params = new URLSearchParams(window.location.search);
  const savedOrigin = localStorage.getItem(STORAGE_KEY) || '';
  if (savedOrigin) {
    urlInput.value = savedOrigin;
    btnReset.hidden = false;
    if (params.get('setup') !== '1') {
      verifyAndOpen(savedOrigin, { auto: true });
    }
  }
})();
