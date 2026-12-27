const {test} = require('node:test');
const assert = require('node:assert/strict');
const {makePicker, calendarViews} = require('../../../src/eva/adapters/api/dashboard_static/eva-wall-view.js');
const tick = () => new Promise(resolve => setImmediate(resolve));

test('local display updates immediately while only the last pending choice is persisted', async () => {
  async function check(fail) {
    const shown = [], started = [], saved = [], errors = [];
    const failure = new Error('Bewaren mislukt');
    let active = 0, peak = 0;
    const pick = makePicker(value => shown.push(value), async value => {
      started.push(value);
      peak = Math.max(peak, ++active);
      try {
        await tick();
        if (fail && started.length === 1) throw failure;
        saved.push(value);
      } finally {
        --active;
      }
    }, fail ? (err, value) => errors.push([err, value]) : undefined);

    const choices = ['Dag', 'Week', 'Dag', 'Maand'];
    for (const value of choices) {
      pick(value);
      assert.equal(shown[shown.length - 1], value);
    }
    assert.deepEqual(shown, choices);
    assert.deepEqual(started, ['Dag']);
    assert.deepEqual(errors, []);
    await tick();
    await tick();
    assert.deepEqual(errors, fail ? [[failure, 'Dag']] : []);
    assert.deepEqual(started, ['Dag', 'Maand']);
    assert.deepEqual(saved, fail ? ['Maand'] : ['Dag', 'Maand']);
    assert.equal(peak, 1);
    assert.equal(active, 0);
  }

  await check(false);
  await check(true);
});

test('stale snapshots and writes cannot undo a choice or expose it on a different board', async t => {
  const calls = [];
  t.mock.method(global, 'fetch', (url, opts) => new Promise(resolve => {
    const body = JSON.parse(opts.body);
    assert.deepEqual(Object.keys(body), ['board','calendar_view']);
    calls.push(ok => resolve({ok, json: async () => ({config:body})}));
  }));
  const views = calendarViews();
  const draw = () => {};
  const initial = views.revision();
  views.choose('one','day',draw);
  views.choose('one','agenda',draw);
  views.observe('one',false,initial);
  assert.equal(views.current('one').view,'agenda');
  calls[0](true);
  await tick();
  assert.equal(calls.length,2);
  calls[1](true);
  await tick();
  views.observe('one',false,initial);
  assert.equal(views.current('one').view,'agenda');
  views.observe('one',false,views.revision());
  assert.equal(views.current('one'),null);
  views.choose('one','week',draw);
  calls[2](false);
  await tick();
  assert.equal(views.current('one').unsaved,true);
  views.observe('two',false,views.revision());
  assert.equal(views.current('one'),null);
  views.choose('two','day',draw);
  views.choose('two','agenda',draw);
  views.observe('two',true,views.revision());
  calls[3](true);
  await tick();
  assert.equal(calls.length,4);
  assert.equal(views.current('two'),null);
});

test('late board data cannot undo guest mode or restore the pre-save view', async () => {
  const fs = require('node:fs'), vm = require('node:vm');
  const src = fs.readFileSync(require.resolve('../../../src/eva/adapters/api/wall_dashboard_html.py'), 'utf8');
  const queue = [], shown = [];
  const ctx = {
    URLSearchParams, window:{evaWallViews:calendarViews()}, activeBoardQuery:'', calendarFrom:'',
    wakeNodes:null, proactivePrimed:true, snapshot:null, renderLiveWorkPanel(){},
    renderAll(){shown.push(ctx.snapshot.config.calendar_view);},
    fetch:()=>new Promise(resolve=>queue.push(data=>resolve({ok:true,json:async()=>data})))
  };
  vm.runInNewContext(src.slice(src.indexOf('let passiveSnapshotPending'),src.indexOf('function renderPendingVaultModal')),ctx);
  const old=ctx.fetchSnapshot(true,true), fresh=ctx.fetchSnapshot(true);
  queue[1]({guest_mode:true,config:{calendar_view:'day'}});
  await fresh;
  queue[0]({guest_mode:false,config:{calendar_view:'week'}});
  await old;
  assert.equal(ctx.window.evaWallPrivate,true);
  assert.deepEqual(shown,['day']);
  const drawer = src.slice(src.indexOf('function openDrawer()'),src.indexOf("$('cfg-title').value = draftConfig.title"));
  vm.runInNewContext('let draftConfig; '+drawer+' return draftConfig; }',ctx);
  assert.equal('calendar_view' in ctx.openDrawer(),false);
  assert.equal(ctx.snapshot.config.calendar_view,'day');
});
