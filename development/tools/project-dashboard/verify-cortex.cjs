// Serve the checked-in static cockpit only through an isolated Playwright context.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require(process.env.EVA_DASHBOARD_PLAYWRIGHT_PACKAGE);
const base = 'http://127.0.0.1:41907/internal/v1/dashboard/cortex';
const assets = path.resolve(__dirname, '../../../src/eva/adapters/api/cortex_static');

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.EVA_DASHBOARD_CHROMIUM, headless: true });
  const errors = [];
  try {
    for (const width of [390, 1440]) {
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      page.on('pageerror', err => errors.push(err.message));
      page.setDefaultTimeout(5000);
      await page.clock.install();
      let guest = false, release, sent;
      const waiting = new Promise(resolve => { sent = resolve; });
      const reply = new Promise(resolve => { release = resolve; });
      const state = { contract: 'EvaLivingCortexState/v1', architecture: { runtime_ready: null },
        household_head: { members: [{ display_name: 'Synthetic resident', role: 'owner' }] },
        pulse: { analyzed_signals: null, last_sleep_consolidation: null } };
      await page.route('**/*', route => {
        const url = route.request().url();
        if (url === base) return route.fulfill({ path: path.join(assets, 'cortex.html') });
        if (url.startsWith(base + '/assets/')) return route.fulfill({ path: path.join(assets, path.basename(url)) });
        if (url === base + '/state') return guest ? route.fulfill({ status: 403, json: {} }) : route.fulfill({ json: state });
        if (url === base + '/sleep-consolidate') {
          state.pulse = { analyzed_signals: 0, last_sleep_consolidation: { last_consolidated_at: '2026-12-23T12:15:00Z' } };
          return route.fulfill({ json: state });
        }
        if (url === base + '/proprioception') {
          sent();
          return reply.then(() => route.fulfill({ json: { message: 'Private device identifier' } }));
        }
        errors.push('Unexpected request');
        return route.abort();
      });
      await page.goto(base);
      await page.getByText('Synthetic resident', { exact: false }).waitFor();
      assert.equal(await page.locator('#st-ready').textContent(), 'Niet gemeten');
      assert.equal(await page.locator('#st-signals').textContent(), 'Niet gemeten');
      await page.locator('#btn-sleep').click();
      await page.locator('#st-signals').filter({ hasText: /^0$/ }).waitFor();
      assert.match(await page.locator('#st-sleep').textContent(), /2026/);
      await page.locator('[data-tab="network"]').click();
      await page.locator('#vf-device').fill('Synthetic device');
      await page.locator('#vf-secret').fill('temporary fake value');
      await page.locator('#vault-form button').click();
      await waiting;
      await page.clock.fastForward(31000);
      assert.equal(await page.locator('#vf-secret').inputValue(), '');
      const received = page.waitForResponse(base + '/proprioception');
      release();
      await (await received).finished();
      await page.locator('[data-tab="overview"]').click();
      assert.equal(await page.locator('#net-msg').textContent(), '');
      assert.doesNotMatch(await page.locator('body').textContent(), /Synthetic resident/);
      await page.locator('#refresh-view').click();
      await page.getByText('Synthetic resident', { exact: false }).waitFor();
      guest = true;
      await page.locator('#refresh-view').click();
      await page.locator('#members-list').filter({ hasText: 'Niet beschikbaar' }).waitFor();
      assert.doesNotMatch(await page.locator('body').textContent(), /Synthetic resident/);
      await page.close();
    }
    assert.deepEqual(errors, []);
    console.log('Cortex 390 and 1440 passed, measurement, expiry and guest denial, offline');
  } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
