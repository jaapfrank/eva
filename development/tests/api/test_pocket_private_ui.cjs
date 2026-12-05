const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.resolve(__dirname, '../../../src/eva/adapters/api/immersive_stage_html.py'), 'utf8');
const code = source.split('/* POCKET_PRIVATE_UI_START */')[1].split('/* POCKET_PRIVATE_UI_END */')[0];
const command = 'a'.repeat(38);

async function fixture(isPocketMode, responses) {
  function node() {
    return {hidden: true, textContent: '', open: false, handlers: {},
      addEventListener(name, callback) { this.handlers[name] = callback; }};
  }
  const ids = ['panel', 'status', 'begin', 'command', 'instructions', 'copy'];
  const els = Object.fromEntries(ids.map(id => [id, node()]));
  const calls = [];
  const document = {...node(), visibilityState: 'visible'};
  const window = node();
  const navigator = {clipboard: {writeText: async (value) => { calls.push(['copy', value]); }}};
  vm.runInNewContext(code, {
    isPocketMode, document, window, navigator, $: (id) => els[id.slice('pocket-private-'.length)],
    setTimeout: () => 1,
    clearTimeout: () => {},
    async fetch(url, options) {
      calls.push([options.method, url, options.body, options.cache]);
      const next = responses.shift();
      if (!next) throw Error('unplanned request');
      return {status: next[0], json: async () => ({...next[1]})};
    }
  });
  const flush = async (callback) => {
    await callback();
    await new Promise(resolve => setImmediate(resolve));
  };
  return {els, document, window, calls, flush};
}

(async () => {
  {
    const {els, calls} = await fixture(false, []);
    assert.equal(els.panel.hidden, true);
    assert.deepEqual(calls, []);
  }
  {
    const {els, calls, flush} = await fixture(true, [[503, {state:'unavailable'}]]);
    els.panel.open = true;
    await flush(els.panel.handlers.toggle);
    assert.equal(els.begin.hidden, true);
    assert.equal(els.command.textContent, '');
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], 'GET');
  }
  {
    const expiry = new Date(Date.now() + 120000).toISOString();
    const {els, document, calls, flush} = await fixture(true, [
      [200, {state:'needs_confirmation'}],
      [201, {state:'pending', expires_at: expiry, code: command}],
      [200, {state:'approved', expires_at: expiry}],
    ]);
    els.panel.open = true;
    await flush(els.panel.handlers.toggle);
    assert.equal(els.begin.hidden, false);
    await flush(els.begin.handlers.click);
    assert.equal(els.command.textContent, '/pocket ja ' + command);
    assert.deepEqual(calls[1].slice(0, 4), ['POST', '/internal/v1/appliance/pocket/private', '{}', 'no-store']);
    await flush(els.copy.handlers.click);
    assert.deepEqual(calls[2], ['copy', '/pocket ja ' + command]);
    await flush(document.handlers.visibilitychange);
    assert.equal(els.command.textContent, '');
    assert.equal(els.begin.hidden, true);
    assert.match(els.status.textContent, /bevestigd tot/);
  }
  {
    const helpers = 'function admitPocketVoiceUi' + source.split('function admitPocketVoiceUi')[1]
      .split('async function toggleRealtimeLiveCall')[0];
    const pill = {hidden: true, textContent: ''};
    const active = {};
    let clears = 0;
    const context = {liveCallSession: active, isPocketMode: true, $: () => pill, clearTimeout: () => clears++};
    vm.runInNewContext(helpers, context);
    assert.equal(context.admitPocketVoiceUi({}, {data:{private_pocket:true}}), false);
    assert.equal(context.admitPocketVoiceUi(active, {data:{private_pocket:'true'}}), false);
    active.bioDiagnosticTimer = 1;
    assert.equal(context.admitPocketVoiceUi(active, {data:{private_pocket:true}}), true);
    assert.equal(clears, 1);
    assert.match(pill.textContent, /dit toestel/);
    context.showPocketSpeakerDiagnostic(active, 'no_sample');
    assert.match(pill.textContent, /dit toestel/);
    assert.equal(context.admitPocketVoiceUi(active, {data:{}}), false);
  }
  console.log('Pocket approval UI: 4 tests passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
