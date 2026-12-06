const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../../../src/eva/adapters/api/immersive_stage_html.py'), 'utf8');
const start = source.indexOf('    async function runBackgroundApply(');
const end = source.indexOf('    async function drainSpeechQueue()', start);
assert.ok(start >= 0 && end > start);

for (const fixture of [
  {name: 'database rejection', ok: false, doc: {detail: 'Geen herstart bevestigd'}, expected: 'Instellen mislukt', refresh: 0},
  {name: 'restart not accepted', ok: true, doc: {ok: true, restart_requested: false}, core: true, expected: 'Eva nog niet klaar', refresh: 1},
  {name: 'Core not ready', ok: true, doc: {ok: true, restart_requested: true}, core: false, expected: 'Eva nog niet klaar', refresh: 1},
  {name: 'configured Core ready', ok: true, doc: {ok: true, restart_requested: true}, core: true, expected: '✅ Eva-kern actief', refresh: 1},
]) {
  test(fixture.name, async () => {
    const banners = [];
    let refreshed = 0;
    const context = {
      bgApplyRunning: false,
      fetch: async (path, request) => {
        assert.equal(path, '/internal/v1/appliance/apply');
        assert.equal(request.method, 'POST');
        return {ok: fixture.ok, json: async () => fixture.doc};
      },
      refreshStage: async () => {
        refreshed++;
        return {runtime: {core_ready: fixture.core}};
      },
      setBackgroundStatusBanner: (text, options) => banners.push({text, options}),
      setTimeout: () => {},
    };
    await vm.runInNewContext(source.slice(start, end) + '\nrunBackgroundApply();', context);
    assert.equal(context.bgApplyRunning, false);
    assert.equal(refreshed, fixture.refresh);
    assert.equal(banners.at(-1).options.pillText, fixture.expected);
    assert.equal(banners.some(({options}) => options.isDone === true), fixture.expected === '✅ Eva-kern actief');
  });
}
