const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http'),path=require('node:path');
const {chromium}=require(process.env.EVA_DASHBOARD_PLAYWRIGHT_PACKAGE);
const base='/internal/v1/dashboard',dist=process.env.EVA_DASHBOARD_DIST||path.join(__dirname,'dist');
const at='2026-10-16T12:00:00Z',meaning='Opgeslagen registratie; geen bewezen gedragsverbetering.';
const card={intent_id:'personal-interest:'+'a'.repeat(64),title:'Synthetic contribution',status:'done',motivation:'Een echte aanleiding',question:'Eigen besluit',adopted_at:at,result_at:at,result_preview:'Korte bijdrage',has_artifact:true,can_stop:true,feedback:null,feedback_later_use:'Later gedrag nog niet afzonderlijk bewezen.'};
const history={contract:'EvaOwnerInitiativeHistory/v1',cards:[card],latest_review:null,checked_at:at,learning:{current_styles:[{state:'available',content:'Synthetic derived style',meaning}],reflections:[{id:'reflection',at,changed:true,content_sha256:'a'.repeat(64),source_fact_count:2,later_context_at:at,meaning}],components:[{id:'kept',at,stage:'selection',state:'baseline_retained',reference_retained:true,applied:false,work_id:'work:synthetic',meaning},{id:'request',at,stage:'application_request',state:'queued',applied:false,work_id:'work:synthetic',meaning},{id:'applied',at,stage:'application_status',state:'completed',applied:true,work_id:'work:synthetic',meaning}]}};
const privateReview={updated_at:at,phase:'will_decided',state:'silence',reason:'Geen passende actie.',blocker:null,intent_id:null};
const stuckReview={updated_at:'2026-10-15T10:00:00Z',phase:'will_usage_uncertain',state:'attention',reason:'Geheugenvoorbereiding niet afgerond.',blocker:'review_needs_help',intent_id:null};
history.latest_review=privateReview;
history.review_lanes={private:{latest_review:privateReview,unresolved_review:null},household:{latest_review:stuckReview,unresolved_review:stuckReview}};
let access = 'private', reads = 0;
const privateWork = {traces:[], denied:true, requests:0};
async function verifyTraces(page) {
  const panel = page.getByRole('region', {name:'Leerhistorie'});
  const header = panel.getByText('Gesprekken en uitvoering', {exact:true});
  assert.equal(privateWork.requests, 0);
  const example = {id:'f'.repeat(64), at, channel:'telegram', status:'reply_committed',
    question:'Privévraag <img src="/private" alt="proef">', answer:'Voorbeeldantwoord',
    next_step:'Controleer het resultaat.', steps:[
      {at, kind:'model', index:1, action:'', status:'recorded', elapsed_ms:4312},
      {at, kind:'tool', index:1, action:'zoek_bron', status:'dispatched'},
      {at, kind:'tool', index:1, action:'zoek_bron', status:'proof_recorded', elapsed_ms:7},
      {at, kind:'tool', index:2, action:'bereken', status:'proof_recorded', elapsed_ms:0},
      {at, kind:'tool', index:3, action:'controleer', status:'conflict'},
      {at, kind:'work', index:1, action:'', status:'admitted'},
      {at, kind:'reply', index:0, action:'', status:'reply_committed'},
      {at, kind:'telegram', index:0, action:'', status:'delivery_acknowledged'},
      ...['call_started', 'succeeded', 'verified', 'delivery_claimed', 'delivery_acknowledged']
        .map(status => ({at, kind:'work', index:1, action:'', status})),
    ]};
  const older = Array.from({length:30}, (_, i) => ({...example, id:i.toString(16).padStart(64,'0'),
    at:new Date(Date.parse(at) - (30-i)*1000).toISOString(), channel:i === 0 ? 'telegram' : i === 29 ? 'voice' : 'dashboard',
    status:i === 29 ? 'stopped' : 'open', question:'', answer:'', steps:i === 29 ?
      [{at, kind:'stop', status:'requested', index:0, action:''}] : []}));
  const uncertain = { ...example, id:'1'.repeat(64), at:new Date(Date.parse(at) - 500).toISOString(),
    question:'[afgeschermd]', answer:'[afgeschermd]', steps:[
      {at, kind:'tool', index:1, action:'zoek_bron', status:'proof_recorded', elapsed_ms:11},
      {at, kind:'telegram', index:0, action:'', status:'delivery_ambiguous'},
      {at, kind:'work', index:1, action:'', status:'delivery_ambiguous'}]};
  const previous = {...example, id:'5'.repeat(64), at:new Date(Date.parse(at)-2000).toISOString(),
    answer:'Besloten eerdere inhoud', steps:[{...example.steps[2], elapsed_ms:1082}]};
  const otherChannel = {...previous, id:'6'.repeat(64), channel:'dashboard',
    at:new Date(Date.parse(at)-1500).toISOString(), steps:[{...example.steps[2], elapsed_ms:1789}]};
  const hidden = {...previous, id:'7'.repeat(64), question:'[afgeschermd]',
    at:new Date(Date.parse(at)-3000).toISOString(), steps:[{...example.steps[2], elapsed_ms:1889}]};
  // Legacy shared history must never provide data, including after an owner request fails.
  history.learning.traces = [{...example, question:'Gebruik dit gedeelde antwoord nooit'}];
  privateWork.traces = [null, ...older, uncertain, example, previous, otherChannel, hidden,
    ...[-1, 0.1, null, "7", Number.MAX_SAFE_INTEGER+1].map((elapsed_ms,i) =>
      ({...example, id:'8'+String(i).repeat(63), steps:[{...example.steps[2], elapsed_ms}]})),
    {...example, id:'2'.repeat(64), steps:[uncertain.steps[1], uncertain.steps[1]]},
    {...example, id:'3'.repeat(64), steps:Array(257).fill(uncertain.steps[2])},
    {...example, id:'4'.repeat(64), steps:Array(257).fill(example.steps[0])},
    {...example, id:'c'.repeat(64), status:'constructor'},
    {...example, id:'d'.repeat(64), steps:[{...example.steps[1], action:'<img>'}]},
    {...example, id:'e'.repeat(64), channel:'unknown'}];
  const refresh = page.getByRole('button', {name:'Vernieuwen', exact:true});
  await Promise.all([page.waitForResponse(r => r.url().endsWith('/initiatives/history')), refresh.click()]);
  await header.waitFor();
  const conversations = panel.locator('details details');
  assert.equal(await conversations.count(), 0);
  const denied = panel.getByRole('alert').filter({hasText:'lokale eigenaarsdashboard'});
  assert.equal(privateWork.requests, 0);
  await header.click();
  await denied.waitFor();
  assert.equal(privateWork.requests, 1);
  assert.equal(await conversations.count(), 0);
  assert.doesNotMatch(await panel.innerHTML(), /gedeelde antwoord|Voorbeeldantwoord/);
  await header.click();
  await denied.waitFor({state:'detached'});
  privateWork.denied = false;
  await header.click();
  await conversations.first().waitFor();
  assert.equal(privateWork.requests, 2);
  assert.equal(await conversations.count(), 30);
  const summaries = await conversations.locator('summary').allTextContents();
  assert.match(summaries[0], /^Telegram .*Antwoord vastgelegd$/);
  assert.match(summaries[1], /^Telegram .*Antwoord vastgelegd$/);
  assert.match(summaries[2], /^Spraak .*Gestopt$/);
  assert.match(summaries[3], /^Dashboard .*Antwoord vastgelegd$/);
  for (const index of [5, 7]) assert.match(summaries[index], /^Telegram .*Antwoord vastgelegd$/);
  assert.ok(summaries.every((t, i) => i <= 3 || i === 5 || i === 7 || /^Dashboard .*Nog open$/.test(t)));
  assert.doesNotMatch(await panel.innerHTML(), /Privévraag|Voorbeeldantwoord|zoek_bron/);
  const first = conversations.first();
  await first.locator('summary').click();
  await first.getByText('Verloop', {exact:true}).waitFor();
  assert.match(await first.innerText(), /Privévraag <img.*Voorbeeldantwoord.*Modelaanvraag 1 · Afgerond.*Hulpmiddel 1 · zoek_bron · Verzonden.*Bewijs vastgelegd.*Controleer het resultaat/s);
  assert.match(await first.innerText(), /Antwoord · Vastgelegd.*Ontvangst bevestigd door Telegram.*Achtergrondwerk.*Poging 1 · Toegelaten.*Resultaat gemeld.*Werkresultaat gecontroleerd.*Bezorging opgepakt.*Ontvangst bevestigd door kanaal.*wie het bericht heeft gelezen/s);
  assert.doesNotMatch(await first.innerText(), /taak geslaagd|uitgevoerd|afgeleverd|Antwoord 0/i);
  assert.match(await first.innerText(), /Modelaanvraag 1 · Afgerond · 4312 ms/);
  assert.match(await first.innerText(), /3 stappen met hulpmiddelen · 1 modelaanvraag/);
  assert.match(await first.innerText(), /Bewijs vastgelegd · 7 ms · Bij de vorige gelijke vraag in dit kanaal 1082 ms/);
  assert.match(await first.innerText(), /bereken · Bewijs vastgelegd · 0 ms/);
  assert.match(await first.innerText(), /Tegenstrijdige informatie · Duur onbekend/);
  assert.doesNotMatch(await panel.innerHTML(), /Besloten eerdere inhoud|1789 ms|1889 ms/);
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
  await page.setViewportSize({width:1440,height:1000});
  assert.equal(await first.locator('img').count(), 0);
  assert.ok(!(await panel.innerHTML()).includes(example.id));
  await conversations.nth(1).locator('summary').click();
  await conversations.nth(1).getByText('Verloop', {exact:true}).waitFor();
  assert.match(await conversations.nth(1).innerText(), /afgeschermd.*Telegram · Bezorging onzeker.*Ontvangst door kanaal onzeker/s);
  assert.doesNotMatch(await conversations.nth(1).innerText(), /Ontvangst bevestigd|Werkresultaat gecontroleerd|vorige gelijke vraag|1889 ms/);
  assert.match(await conversations.nth(1).innerText(), /1 stap met een hulpmiddel · Geen modelaanvraag geregistreerd/);
  await conversations.nth(2).locator('summary').click();
  await conversations.nth(2).getByText(/Geen vraagtekst beschikbaar/).waitFor();
  assert.match(await conversations.nth(2).innerText(), /Geen antwoordtekst beschikbaar.*Stopverzoek · Aangevraagd/s);
  await first.locator('summary').click();
  await first.getByText('Verloop', {exact:true}).waitFor({state:'detached'});
  assert.doesNotMatch(await panel.innerHTML(), /1082 ms|4312 ms|Privévraag|Voorbeeldantwoord/);
  await header.click();
  await first.waitFor({state:'detached'});
  assert.doesNotMatch(await panel.innerHTML(), /Privévraag|Voorbeeldantwoord/);
  privateWork.denied = true;
  await header.click();
  await denied.waitFor();
  assert.equal(privateWork.requests, 3);
  assert.doesNotMatch(await panel.innerHTML(), /Privévraag|Voorbeeldantwoord|gedeelde antwoord/);
  await refresh.click();
  await denied.waitFor({state:'detached'});
  await header.waitFor();
  assert.equal(await conversations.count(), 0);
  privateWork.denied = false;
  await header.click();
  await first.locator('summary').click();
  await first.getByText('Verloop', {exact:true}).waitFor();
  assert.equal(privateWork.requests, 4);
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', {configurable:true, value:true});
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await header.waitFor({state:'detached'});
  assert.doesNotMatch(await page.content(), /Privévraag|Voorbeeldantwoord/);
  await page.evaluate(() => {
    delete document.hidden;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await header.waitFor();
  assert.equal(privateWork.requests, 4);
  assert.equal(await conversations.count(), 0);
  await header.click();
  await first.locator('summary').click();
  await first.getByText('Verloop', {exact:true}).waitFor();
  assert.equal(privateWork.requests, 5);
  const loaded = reads;
  const retry = page.getByRole('button', {name:'Toegang opnieuw controleren'});
  access = 'guest';
  await retry.waitFor({timeout:6000});
  assert.equal(loaded, reads);
  assert.doesNotMatch(await page.content(), /Privévraag|Voorbeeldantwoord|Synthetic derived style|Synthetic contribution/);
  access = 'private';
  await retry.click();
  await header.waitFor();
  assert.equal(await conversations.count(), 0);
  assert.equal(privateWork.requests, 5);
  await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
  assert.doesNotMatch(await page.content(), /Gesprekken en uitvoering|Synthetic derived style|Synthetic contribution/);
  const before = reads;
  access = 'unknown';
  await page.evaluate(() => window.dispatchEvent(new Event('pageshow')));
  await retry.waitFor();
  assert.equal(reads, before);
  access = 'slow';
  await retry.click();
  await retry.waitFor({timeout:2700});
  assert.equal(reads, before);
  access = 'private';
  await retry.click();
  await header.waitFor();
  assert.equal(privateWork.requests, 5);
}

async function verifyDecisions(page) {
  const panel = page.getByRole('region', {name:'Leerhistorie'});
  const refresh = async (core, expected) => {
    history.learning.core_learning = core;
    await page.getByRole('button', {name:'Vernieuwen', exact:true}).click();
    await panel.getByText(expected, {exact:true}).waitFor();
    return panel.innerText();
  };
  await panel.getByText('Er zijn nog geen leerresultaten voor de kern beschikbaar.').waitFor();
  const previous = new Date(Date.now() - 3_600_000).toISOString();
  const report = {checked_at:previous, observations:5, rejected:1, incomplete:2, corrections:3, rules:2, before:4, after:8, cases:10, uses:15};
  const missing = 'Geen praktijkmeting per versie beschikbaar.';
  const old = await refresh(report, missing);
  assert.match(old, /In totaal 15 keer advies meegegeven/);
  assert.doesNotMatch(old, /keer toegepast|Geen passende beslismomenten/);
  const empty = {version:'b'.repeat(64), started_at:new Date(Date.now() - 7_200_000).toISOString(), ended_at:previous,
    opportunities:0, advised:0, bypassed:0, pending:0, changed:0, unchanged:0, verified:0, failed:0};
  const zero = await refresh({...report, impact:[empty]}, 'Geen passende beslismomenten in deze periode.');
  assert.match(zero, /Deze controle is niet meer actueel/);
  assert.match(zero, /Versie bbbbbbbbbbbb/);
  assert.equal(await panel.locator('time[datetime="'+empty.started_at+'"]').count(), 1);
  const invalid = await refresh({...report, impact:[{...empty, verified:1}]}, missing);
  assert.doesNotMatch(invalid, /Versie bbbbbbbbbbbb/);
  const now = new Date().toISOString();
  const row = {...empty, version:'d'.repeat(64), started_at:previous, ended_at:now,
    opportunities:10, advised:7, bypassed:1, pending:2, changed:3, unchanged:4, verified:1, failed:1};
  const current = {...report, checked_at:now, holdout_count:3, holdout_before:1, holdout_after:2};
  const short = await refresh({...current, impact:[row]}, 'Versie dddddddddddd');
  assert.match(short, /1 gelukt · 1 mislukt · 1 onbekend/);
  assert.doesNotMatch(short, /NaN|undefined|niet meer actueel/);
  const measured = await refresh({...current, impact:[{...row, unchanged_verified:3, unchanged_failed:1}, empty]}, 'Versie bbbbbbbbbbbb');
  assert.match(measured, /3 apart gehouden gevallen.*vorige versie 1 goed.*voorstel 2/);
  assert.match(measured, /10 keer van toepassing.*7 keer advies meegegeven.*1 keer overgeslagen.*2 keer nog geen terugmelding/s);
  assert.match(measured, /3 keer door advies.*1 gelukt · 1 mislukt · 1 onbekend/s);
  assert.match(measured, /4 keer advies zonder aantoonbare modelwissel.*3 gelukt · 1 mislukt · 0 onbekend/s);
  assert.match(measured, /Of het advies hielp om de hele opdracht af te ronden, blijft onbekend/);
  const title = 'AIDE² · Wat volgde op het advies?';
  const unavailable = 'Geen betrouwbare meting van de vervolgstappen beschikbaar.';
  assert.ok(!measured.includes(title) && !measured.includes(unavailable));
  const practice = {incidents:4, trials:2, advised:7, verified:3, failed:2, unresolved:2,
    timed:5, elapsed_ms:3317, measured:4, input_tokens:2100, output_tokens:245, tool_calls:6};
  const invalidCounts = [{failed:3}, {verified:-1, unresolved:6}, {timed:8}, {measured:8}, {timed:0}, {measured:0},
    {trials:1.5}, {incidents:'4'}, {tool_calls:null}, {input_tokens:2**53}, {output_tokens:undefined}];
  for (const [i, bad] of invalidCounts.entries()) {
    // Change the visible version on every refresh so a previous rejection cannot satisfy the wait.
    const version = i.toString(16).padStart(2, '0').repeat(32);
    const text = await refresh({...current, impact:[{...row, version}], practice:{...practice, ...bad}},
      'Versie ' + version.slice(0, 12));
    assert.ok(!text.includes(title) && text.includes(unavailable));
  }
  const noUsage = await refresh({...current, practice:{...practice, timed:0, elapsed_ms:0, measured:0,
    input_tokens:0, output_tokens:0, tool_calls:0}}, title);
  assert.match(noUsage, /Geen tijdmeting beschikbaar.*Geen verbruiksmeting beschikbaar/s);
  const usage = await refresh({...current, impact:[row], practice}, '3317 ms in totaal bij 5 van 7 adviezen');
  assert.match(usage, /4 incidenten · 2 proeven.*7 keer advies gegeven/s);
  assert.match(usage, /Eerste uitlezing na advies.*3 bevestigd · 2 mislukt · 2 nog onbewezen/s);
  assert.match(usage, /Of de hele opdracht is afgerond, blijft onbekend/);
  assert.match(usage, /Bij 4 van 7 adviezen samen.*2100 invoertokens · 245 uitvoertokens · 6 keer een hulpmiddel aangeroepen/s);
  assert.doesNotMatch(usage, /NaN|undefined|€|kosten/i);
}

(async()=>{let server,origin=process.env.EVA_DASHBOARD_ORIGIN,denied=false,artifactReads=0,writes=0;const errors=[],external=[];
if(!origin){server=http.createServer((req,res)=>{const u=new URL(req.url,'http://localhost');res.setHeader('Cache-Control','no-store');
if(u.pathname===base||u.pathname===base+'/'){res.setHeader('Content-Type','text/html');return res.end(fs.readFileSync(path.join(dist,'index.html')));}
if(u.pathname.startsWith(base+'/assets/')){const f=path.join(dist,'assets',path.basename(u.pathname));res.setHeader('Content-Type',f.endsWith('.js')?'text/javascript':'text/css');return res.end(fs.readFileSync(f));}
res.setHeader('Content-Type','application/json');
if(u.pathname===base+'/privacy'){
  assert.equal(req.method,'GET'); assert.equal(u.search,'');
  if (access === 'guest') res.writeHead(403);
  if (access === 'slow') return setTimeout(() => res.end('{"state":"private"}'), 3000);
  return res.end(JSON.stringify({state:access}));
}
if(u.pathname===base+'/work/traces'){
  assert.equal(req.method, 'POST');
  assert.equal(req.headers['content-type'], 'application/json');
  assert.equal(u.search, '');
  let body = '';
  req.on('data', x => body += x);
  req.on('end', () => {
    assert.equal(body, '{}');
    privateWork.requests++;
    if(privateWork.denied) res.writeHead(403);
    res.end(JSON.stringify({traces:privateWork.traces}));
  });
  return;
}
if(u.pathname===base+'/initiatives/history'){reads++;if(denied){res.writeHead(503);return res.end('{}');}return res.end(JSON.stringify(history));}
if(u.pathname.endsWith('/artifact')){artifactReads++;return res.end('Full synthetic contribution');}
if(u.pathname===base+'/initiatives/feedback'&&req.method==='POST'){let body='';req.on('data',x=>body+=x);req.on('end',()=>{const p=JSON.parse(body);assert.equal(p.intent_id,card.intent_id);card.feedback=p.feedback;writes++;res.end(JSON.stringify({status:'recorded',intent_id:p.intent_id}));});return;}
if(u.pathname===base+'/status')return res.end(JSON.stringify({contract:'EvaDashboardStatus/v1',read_only:true,runtime:{ready:true,state:'ready'}}));
if(u.pathname===base+'/identity')return res.end(JSON.stringify({contract:'EvaDashboardIdentity/v1',read_only:true,identity:{display_name:'Eva',identity_id:'synthetic',language:'nl',pack_sha256:'0'.repeat(64),pack_version:1,state:'current',temperament:[],voice_style:{maximum_paragraphs:3,name:'warm',qualities:[]}}}));
res.writeHead(404);res.end('{}');});await new Promise(r=>server.listen(0,'127.0.0.1',r));origin='http://127.0.0.1:'+server.address().port;}
const browser=await chromium.launch({executablePath:process.env.EVA_DASHBOARD_CHROMIUM,headless:true,args:['--no-sandbox','--disable-gpu']});
try{const context=await browser.newContext({viewport:{width:1440,height:1000}});await context.route('**/*',route=>{if(route.request().url().startsWith(origin+'/'))return route.continue();external.push(route.request().url());return route.abort();});
const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));page.setDefaultTimeout(12000);
await page.goto(origin+base+'#/?section=initiative');await page.getByRole('heading',{name:'Leren en dromen',exact:true}).waitFor();
if (server) {
  const lane = page.getByRole('article', {name:'Privéoriëntatie',exact:true});
  await lane.getByText('Bewust geen actie', {exact:true}).waitFor();
  assert.doesNotMatch(await page.innerText('body'), /Geen passende actie|Geheugenvoorbereiding niet afgerond/);
  const refresh = () => page.getByRole('button',{name:'Vernieuwen',exact:true}).click();
  const household = page.getByRole('article', {name:'Gedeeld huisinitiatief', exact:true});
  const close = household.getByRole('button', {name:'Beoordeling afsluiten'});
  const confirm = household.getByRole('button', {name:'Ja, afsluiten zonder herhaling'});
  assert.equal(await close.count(), 0);
  const old = history.review_lanes.household;
  const stuck = {...stuckReview, thread_id:'private-fixture', revision:4};
  history.review_lanes.household = {latest_review:stuck, unresolved_review:stuck};
  const attempts = [];
  let release, entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const held = new Promise(resolve => { release = resolve; });
  await page.route('**/initiatives/review/abandon', async route => {
    assert.equal(route.request().method(), 'POST');
    attempts.push(route.request().postDataJSON());
    const success = attempts.length === 2;
    if (success) { entered(); await held; }
    if (success) history.review_lanes.household = {unresolved_review:null,
      latest_review:{...stuck, phase:'will_abandoned', state:'abandoned', blocker:null}};
    await route.fulfill({status:200, json:{contract:'EvaPrivateReviewRecovery/v1',
      usage:'unknown', disposition:'abandoned', replayed:!success}});
  });
  await refresh();
  await close.click();
  await household.getByRole('button', {name:'Annuleren'}).click();
  assert.equal(attempts.length, 0);
  await close.click();
  await confirm.click();
  await page.getByText(/Afsluiten is niet bevestigd/).waitFor();
  assert.equal(await household.count(), 0);
  await refresh();
  await close.click();
  await confirm.click();
  await waiting;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  release();
  await household.getByText('Afgesloten · verbruik onbekend', {exact:true}).waitFor();
  await page.getByText(/Beoordeling afgesloten zonder herhaling/).waitFor();
  assert.equal(await close.count(), 0);
  assert.deepEqual(attempts, Array(2).fill({thread_id:'private-fixture', expected_revision:4}));
  history.review_lanes.household = old;
  await refresh();
  await lane.getByText('Bewust geen actie', {exact:true}).waitFor();
  await lane.getByText('Het tijdstip van de bron ontbreekt.').waitFor();
  const sourceAt = '2026-10-16T11:00:00Z';
  const silent = {...privateReview, source_at:sourceAt, reason:'PrivateReasonMarker'};
  history.review_lanes.private.latest_review = {...silent, silence_cause:'private_unchanged'};
  history.review_lanes.household = {latest_review:{...silent, silence_cause:'household_empty'},unresolved_review:null};
  await refresh();
  await lane.getByText(/De privébronnen waren ongewijzigd/).waitFor();
  await household.getByText(/Er was geen gedeelde informatie/).waitFor();
  for (const item of [lane, household]) {
    assert.equal(await item.locator('time[datetime="' + sourceAt + '"]').count(), 1);
    assert.equal(await item.locator('time[datetime="' + at + '"]').count(), 1);
  }
  history.review_lanes.private.latest_review = {...silent, silence_cause:'PrivateReasonMarker'};
  history.review_lanes.household.latest_review = {...silent, silence_cause:'private_unchanged'};
  await refresh();
  for (const item of [lane, household]) await item.getByText(/geen afzonderlijke reden/).waitFor();
  assert.doesNotMatch(await page.locator('body').innerText(), /PrivateReasonMarker|De privébronnen waren/);
  history.review_lanes.private.latest_review = privateReview;
  history.review_lanes.household = old;
  await refresh();
  const check = page.getByRole('article', {name:'Controle van privémomenten'});
  await check.getByText(/Geen meting beschikbaar/).waitFor();
  history.private_check = {state:'queued', at:null};
  await refresh();
  await check.getByText(/Controle aangevraagd/).waitFor();
  assert.equal(await check.locator('time').count(), 0);
  for (const [state, label] of [
    ['checking', /Controle bezig/], ['no_source', /Geen nieuwe geldige aanleiding/],
    ['waiting', /wacht op een volgende stap/], ['blocked', /Controle overgeslagen/],
    ['failed', /controle is mislukt/], ['silence', /stil te blijven/], ['stale', /meting is verouderd/],
    ['constructor', /Geen meting beschikbaar/],
  ]) {
    history.private_check = {state, at};
    await refresh();
    await check.getByText(label).waitFor();
    assert.equal(await check.locator('time').count(), state === 'constructor' ? 0 : 1);
    await lane.getByText('Bewust geen actie', {exact:true}).waitFor();
  }
  delete history.private_check;
  const original = history.review_lanes;
  const rejected = {...privateReview, phase:'will_decision_rejected', state:'rejected', reason:'PrivateReasonMarker'};
  history.latest_review = rejected;
  original.private.latest_review = rejected;
  await refresh();
  await lane.getByText('Modelantwoord afgewezen',{exact:true}).waitFor();
  await page.getByText('Korte bijdrage',{exact:true}).waitFor();
  assert.doesNotMatch(await page.innerText('body'), /PrivateReasonMarker/);
  history.review_lanes = {private:original.private};
  await refresh();
  await page.getByRole('article',{name:'Gedeeld huisinitiatief',exact:true})
    .getByText('De status van deze route is onbekend.',{exact:true}).waitFor();
  await lane.getByText('Modelantwoord afgewezen',{exact:true}).waitFor();
  delete history.review_lanes;
  delete history.latest_review;
  await refresh();
  await lane.getByText('De status van deze route is onbekend.',{exact:true}).waitFor();
  history.latest_review = null;
  await refresh();
  await lane.getByText('Er is voor deze route nog geen beoordeling geregistreerd.',{exact:true}).waitFor();
  history.latest_review = privateReview;
  original.private.latest_review = privateReview;
  history.review_lanes = original;
  await refresh();
}
if(server){await page.getByRole('article',{name:'Gedeeld huisinitiatief',exact:true}).getByText('Technisch vastgelopen · herstel nodig',{exact:true}).waitFor();await page.getByRole('article',{name:'Privéoriëntatie',exact:true}).getByText('Bewust geen actie',{exact:true}).waitFor();await page.getByText('Laatst opgeslagen eigen resultaat:',{exact:true}).waitFor();history.review_lanes.household={latest_review:{...stuckReview,state:'working',phase:'will_model_started',blocker:null,reason:'Een actuele afweging is bezig.'},unresolved_review:{...stuckReview,state:'working',phase:'will_model_started',blocker:null,reason:'Een actuele afweging is bezig.'}};await page.getByRole('button',{name:'Vernieuwen',exact:true}).click();await page.getByRole('article',{name:'Gedeeld huisinitiatief',exact:true}).getByText('Beoordeling bezig',{exact:true}).waitFor();assert.equal(await page.getByText('Technisch vastgelopen · herstel nodig',{exact:true}).count(),0);await page.getByText('Korte bijdrage',{exact:true}).waitFor();assert.equal(artifactReads,0);await page.getByRole('button',{name:'Volledige bijdrage tonen'}).click();await page.getByText('Full synthetic contribution',{exact:true}).waitFor();assert.equal(artifactReads,1);
let stops = 0;
await page.route('**/initiatives/stop', async route => {
  assert.deepEqual(route.request().postDataJSON(), {intent_id:card.intent_id});
  assert.equal(route.request().method(), 'POST');
  stops++;
  card.can_stop = false;
  await route.fulfill({json:{intent_id:card.intent_id,status:'already_completed',followup_stopped:true}});
});
const stopReturn = page.getByRole('button',{name:'Stop terugmelding',exact:true});
await stopReturn.click();
await page.getByText(/^Terugmelding gestopt\./).waitFor();
await stopReturn.waitFor({state:'detached'});
assert.equal(stops,1);
await page.getByText('Korte bijdrage',{exact:true}).waitFor();
await page.getByLabel('Feedback: Synthetic contribution',{exact:true}).fill('Dit is bruikbaar');await page.getByRole('button',{name:'Feedback bewaren'}).click();await page.getByText('Dit is bruikbaar',{exact:true}).waitFor();assert.equal(writes,1);
await page.getByText('Werkelijk geïnstalleerd volgens het ontvangstbewijs',{exact:true}).waitFor();await page.getByText('Toepassing aangevraagd',{exact:true}).waitFor();await page.getByText('Referentie behouden',{exact:true}).first().waitFor();
assert.match(await page.getByRole('region',{name:'Leerhistorie'}).innerText(),/Later als gesprekscontext aangeboden/);
await verifyDecisions(page);await verifyTraces(page);}
if(process.env.EVA_DASHBOARD_SCREENSHOT)await page.screenshot({path:process.env.EVA_DASHBOARD_SCREENSHOT,fullPage:true});
await page.setViewportSize({width:390,height:844});assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
if(server){denied=true;await page.getByRole('button',{name:'Vernieuwen',exact:true}).click();await page.getByRole('alert').waitFor();assert.equal(await page.getByText('AIDE² · Wat volgde op het advies?',{exact:true}).count(),0);assert.equal(await page.getByText('Versie dddddddddddd',{exact:true}).count(),0);assert.equal(await page.getByText('Synthetic derived style',{exact:true}).count(),0);assert.equal(await page.getByText('Full synthetic contribution',{exact:true}).count(),0);}
if(server)assert.doesNotMatch(await page.content(), /Privévraag|Voorbeeldantwoord|Gesprekken en uitvoering/);
assert.deepEqual(errors,[]);assert.deepEqual(external,[]);console.log(JSON.stringify({contract:'EvaOwnerLearningBrowserProof/v1',status:'passed',mode:server?'isolated':'installed',feedbackWrite:server?1:0,artifactOnRequest:!!server,mobileWidth:390,authorityFailureClears:!!server,modelCalls:0,javascriptErrors:0}));
}finally{await browser.close();if(server)await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e.stack);process.exitCode=1;});
