const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http'),path=require('node:path');
const {chromium}=require(process.env.EVA_DASHBOARD_PLAYWRIGHT_PACKAGE);
const base='/internal/v1/dashboard',dist=process.env.EVA_DASHBOARD_DIST||path.join(__dirname,'dist');
const at='2026-10-16T12:00:00Z',meaning='Opgeslagen registratie; geen bewezen gedragsverbetering.';
const card={intent_id:'personal-interest:'+'a'.repeat(64),title:'Synthetic contribution',status:'done',motivation:'Een echte aanleiding',question:'Eigen besluit',adopted_at:at,result_at:at,result_preview:'Korte bijdrage',has_artifact:true,can_stop:false,feedback:null,feedback_later_use:'Later gedrag nog niet afzonderlijk bewezen.'};
const history={contract:'EvaOwnerInitiativeHistory/v1',cards:[card],latest_review:null,checked_at:at,learning:{current_styles:[{state:'available',content:'Synthetic derived style',meaning}],reflections:[{id:'reflection',at,changed:true,content_sha256:'a'.repeat(64),source_fact_count:2,later_context_at:at,meaning}],components:[{id:'kept',at,stage:'selection',state:'baseline_retained',reference_retained:true,applied:false,work_id:'work:synthetic',meaning},{id:'request',at,stage:'application_request',state:'queued',applied:false,work_id:'work:synthetic',meaning},{id:'applied',at,stage:'application_status',state:'completed',applied:true,work_id:'work:synthetic',meaning}]}};
const privateReview={updated_at:at,phase:'will_decided',state:'silence',reason:'Geen passende actie.',blocker:null,intent_id:null};
const stuckReview={updated_at:'2026-10-15T10:00:00Z',phase:'will_usage_uncertain',state:'attention',reason:'Geheugenvoorbereiding niet afgerond.',blocker:'review_needs_help',intent_id:null};
history.latest_review=privateReview;
history.review_lanes={private:{latest_review:privateReview,unresolved_review:null},household:{latest_review:stuckReview,unresolved_review:stuckReview}};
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
}

(async()=>{let server,origin=process.env.EVA_DASHBOARD_ORIGIN,denied=false,artifactReads=0,writes=0;const errors=[],external=[];
if(!origin){server=http.createServer((req,res)=>{const u=new URL(req.url,'http://localhost');res.setHeader('Cache-Control','no-store');
if(u.pathname===base||u.pathname===base+'/'){res.setHeader('Content-Type','text/html');return res.end(fs.readFileSync(path.join(dist,'index.html')));}
if(u.pathname.startsWith(base+'/assets/')){const f=path.join(dist,'assets',path.basename(u.pathname));res.setHeader('Content-Type',f.endsWith('.js')?'text/javascript':'text/css');return res.end(fs.readFileSync(f));}
res.setHeader('Content-Type','application/json');
if(u.pathname===base+'/initiatives/history'){if(denied){res.writeHead(503);return res.end('{}');}return res.end(JSON.stringify(history));}
if(u.pathname.endsWith('/artifact')){artifactReads++;return res.end('Full synthetic contribution');}
if(u.pathname===base+'/initiatives/feedback'&&req.method==='POST'){let body='';req.on('data',x=>body+=x);req.on('end',()=>{const p=JSON.parse(body);assert.equal(p.intent_id,card.intent_id);card.feedback=p.feedback;writes++;res.end(JSON.stringify({status:'recorded',intent_id:p.intent_id}));});return;}
if(u.pathname===base+'/status')return res.end(JSON.stringify({contract:'EvaDashboardStatus/v1',read_only:true,runtime:{ready:true,state:'ready'}}));
if(u.pathname===base+'/identity')return res.end(JSON.stringify({contract:'EvaDashboardIdentity/v1',read_only:true,identity:{display_name:'Eva',identity_id:'synthetic',language:'nl',pack_sha256:'0'.repeat(64),pack_version:1,state:'current',temperament:[],voice_style:{maximum_paragraphs:3,name:'warm',qualities:[]}}}));
res.writeHead(404);res.end('{}');});await new Promise(r=>server.listen(0,'127.0.0.1',r));origin='http://127.0.0.1:'+server.address().port;}
const browser=await chromium.launch({executablePath:process.env.EVA_DASHBOARD_CHROMIUM,headless:true,args:['--no-sandbox','--disable-gpu']});
try{const context=await browser.newContext({viewport:{width:1440,height:1000}});await context.route('**/*',route=>{if(route.request().url().startsWith(origin+'/'))return route.continue();external.push(route.request().url());return route.abort();});
const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));page.setDefaultTimeout(12000);
await page.goto(origin+base+'#/?section=initiative');await page.getByRole('heading',{name:'Leren en dromen',exact:true}).waitFor();
if(server){await page.getByRole('article',{name:'Gedeeld huisinitiatief',exact:true}).getByText('Technisch vastgelopen · herstel nodig',{exact:true}).waitFor();await page.getByRole('article',{name:'Privéoriëntatie',exact:true}).getByText('Bewust geen actie',{exact:true}).waitFor();await page.getByText('Laatst opgeslagen eigen resultaat:',{exact:true}).waitFor();history.review_lanes.household={latest_review:{...stuckReview,state:'working',phase:'will_model_started',blocker:null,reason:'Een actuele afweging is bezig.'},unresolved_review:{...stuckReview,state:'working',phase:'will_model_started',blocker:null,reason:'Een actuele afweging is bezig.'}};await page.getByRole('button',{name:'Vernieuwen',exact:true}).click();await page.getByRole('article',{name:'Gedeeld huisinitiatief',exact:true}).getByText('Beoordeling bezig',{exact:true}).waitFor();assert.equal(await page.getByText('Technisch vastgelopen · herstel nodig',{exact:true}).count(),0);await page.getByText('Korte bijdrage',{exact:true}).waitFor();assert.equal(artifactReads,0);await page.getByRole('button',{name:'Volledige bijdrage tonen'}).click();await page.getByText('Full synthetic contribution',{exact:true}).waitFor();assert.equal(artifactReads,1);
await page.getByLabel('Feedback: Synthetic contribution',{exact:true}).fill('Dit is bruikbaar');await page.getByRole('button',{name:'Feedback bewaren'}).click();await page.getByText('Dit is bruikbaar',{exact:true}).waitFor();assert.equal(writes,1);
await page.getByText('Werkelijk geïnstalleerd volgens het ontvangstbewijs',{exact:true}).waitFor();await page.getByText('Toepassing aangevraagd',{exact:true}).waitFor();await page.getByText('Referentie behouden',{exact:true}).first().waitFor();
assert.match(await page.getByRole('region',{name:'Leerhistorie'}).innerText(),/Later als gesprekscontext aangeboden/);
await verifyDecisions(page);}
if(process.env.EVA_DASHBOARD_SCREENSHOT)await page.screenshot({path:process.env.EVA_DASHBOARD_SCREENSHOT,fullPage:true});
await page.setViewportSize({width:390,height:844});assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
if(server){denied=true;await page.getByRole('button',{name:'Vernieuwen',exact:true}).click();await page.getByRole('alert').waitFor();assert.equal(await page.getByText('Versie dddddddddddd',{exact:true}).count(),0);assert.equal(await page.getByText('Synthetic derived style',{exact:true}).count(),0);assert.equal(await page.getByText('Full synthetic contribution',{exact:true}).count(),0);}
assert.deepEqual(errors,[]);assert.deepEqual(external,[]);console.log(JSON.stringify({contract:'EvaOwnerLearningBrowserProof/v1',status:'passed',mode:server?'isolated':'installed',feedbackWrite:server?1:0,artifactOnRequest:!!server,mobileWidth:390,authorityFailureClears:!!server,modelCalls:0,javascriptErrors:0}));
}finally{await browser.close();if(server)await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e.stack);process.exitCode=1;});
