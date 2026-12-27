import assert from 'node:assert/strict';
import http from 'node:http';
import { once } from 'node:events';
import test from 'node:test';
import { createLocalOwner } from '../../../deploy/dashboard/local-owner.mjs';
import { createHoloStageLanProxy } from '../../../deploy/dashboard/holostage-lan.mjs';

test('receipt headers reach the browser before any model response body', {timeout: 4000}, async () => {
  let upstreamResponse;
  const upstream = http.createServer((req, res) => {
    assert.equal(req.headers.authorization, 'Bearer synthetic-test-authority');
    upstreamResponse = res;
    res.writeHead(200, {'content-type':'application/x-ndjson', 'x-eva-input-receipt':'Een momentje.',
                       'set-cookie':'must-not-reach-browser', 'www-authenticate':'private'});
    res.flushHeaders();
    // Body deliberately waits until the browser receives the receipt.
  });
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening');
  const proxy = createLocalOwner({token:'synthetic-test-authority',port:0,upstreamPort:upstream.address().port});
  proxy.listen(0, '127.0.0.1'); await once(proxy, 'listening');
  let request;
  try {
    const headers = new Promise((resolve, reject) => {
      request = http.get({hostname:'127.0.0.1',port:proxy.address().port,
        path:'/internal/v1/dashboard/conversation/respond',headers:{host:'localhost:0'}}, resolve);
      request.on('error', reject);
    });
    let timer;
    const response = await Promise.race([headers, new Promise((_,reject) => {
      timer = setTimeout(() => reject(new Error('receipt waited for response body')), 1000);
    })]).finally(() => clearTimeout(timer));
    assert.equal(response.headers['x-eva-input-receipt'],'Een momentje.');
    assert.equal(response.headers['set-cookie'],undefined);
    assert.equal(response.headers['www-authenticate'],undefined);
    let body=''; response.on('data', chunk => {body+=chunk;});
    upstreamResponse.end('{"contract":"test-final"}\n');
    await once(response,'end');
    assert.equal(body,'{"contract":"test-final"}\n');
  } finally {
    request?.destroy(); proxy.closeAllConnections(); upstream.closeAllConnections();
    await Promise.all([new Promise(resolve=>proxy.close(resolve)),new Promise(resolve=>upstream.close(resolve))]);
  }
});

test('cross-site requests stay blocked except the exact one-time callback GET', {timeout:4000}, async()=>{
  const seen=[];
  const upstream=http.createServer((req,res)=>{seen.push(req.url);res.writeHead(200).end('fixture callback only');});
  upstream.listen(0,'127.0.0.1');await once(upstream,'listening');
  const proxy=createLocalOwner({token:'synthetic-test-authority',port:0,upstreamPort:upstream.address().port});
  proxy.listen(0,'127.0.0.1');await once(proxy,'listening');
  const call=(path,method='GET')=>new Promise((resolve,reject)=>{
    const req=http.request({hostname:'127.0.0.1',port:proxy.address().port,path,method,
      headers:{host:'localhost:0',origin:'https://foreign.invalid','sec-fetch-site':'cross-site'}},res=>{res.resume();res.on('end',()=>resolve(res.statusCode));});
    req.on('error',reject);req.end();
  });
  try{
    const path='/internal/v1/dashboard/owned-packages/'+'a'.repeat(64)+'/callback';
    assert.equal(await call('/internal/v1/dashboard/model-providers'),403);
    assert.equal(await call(path,'POST'),403);
    assert.equal(await call(path.replace('/callback','/save')),403);
    assert.equal(await call(path+'?state=fixture'),200);
    assert.equal(seen.length,1);
  }finally{
    proxy.closeAllConnections();upstream.closeAllConnections();
    await Promise.all([new Promise(r=>proxy.close(r)),new Promise(r=>upstream.close(r))]);
  }
});

test('holostage voice routes proxy strictly to LiveKit voice service with owner auth and origin rewrite', {timeout:4000}, async()=>{
  const voiceSeen=[];
  const voiceUpstream=http.createServer((req,res)=>{
    voiceSeen.push({method:req.method,url:req.url,auth:req.headers.authorization,origin:req.headers.origin,host:req.headers.host});
    res.writeHead(200,{'content-type':'application/json'}).end('{"ready":true}');
  });
  voiceUpstream.listen(0,'127.0.0.1');await once(voiceUpstream,'listening');
  const coreUpstream=http.createServer((req,res)=>res.writeHead(200).end('core'));
  coreUpstream.listen(0,'127.0.0.1');await once(coreUpstream,'listening');
  const vPort=voiceUpstream.address().port;
  const proxy=createLocalOwner({token:'synthetic-test-authority',port:0,upstreamPort:coreUpstream.address().port,voiceUpstreamPort:vPort});
  proxy.listen(0,'127.0.0.1');await once(proxy,'listening');
  const call=(path,method='GET',origin=null)=>new Promise((resolve,reject)=>{
    const headers={host:'localhost:0'};
    if(origin)headers.origin=origin;
    const req=http.request({hostname:'127.0.0.1',port:proxy.address().port,path,method,headers},res=>{
      res.resume();res.on('end',()=>resolve(res.statusCode));
    });
    req.on('error',reject);req.end();
  });
  try{
    assert.equal(await call('/internal/v1/dashboard/holostage/voice/session/ready','GET'),200);
    assert.equal(await call('/internal/v1/dashboard/holostage/voice/session','POST',null),403);
    assert.equal(await call('/internal/v1/dashboard/holostage/voice/session','POST','http://localhost:0'),200);
    assert.equal(await call('/internal/v1/dashboard/holostage/voice/../../secret','GET'),403);
    assert.equal(voiceSeen.length,2);
    assert.equal(voiceSeen[0].url,'/session/ready');
    assert.equal(voiceSeen[1].url,'/session');
    assert.equal(voiceSeen[1].origin,`http://localhost:${vPort}`);
    assert.equal(voiceSeen[1].auth,'Bearer synthetic-test-authority');
  }finally{
    proxy.closeAllConnections();voiceUpstream.closeAllConnections();coreUpstream.closeAllConnections();
    await Promise.all([new Promise(r=>proxy.close(r)),new Promise(r=>voiceUpstream.close(r)),new Promise(r=>coreUpstream.close(r))]);
  }
});

test('LAN HoloStage proxy jails strictly to holostage routes and strips owner Authorization', {timeout:4000}, async()=>{
  const seen=[];
  const coreUpstream=http.createServer((req,res)=>{
    seen.push({url:req.url,auth:req.headers.authorization,cookie:req.headers.cookie});
    res.writeHead(200,{'set-cookie':'eva_holostage_session=stg_'+'b'.repeat(43)+'; HttpOnly'}).end('ok');
  });
  coreUpstream.listen(0,'127.0.0.1');await once(coreUpstream,'listening');
  const lan=createHoloStageLanProxy({bindHost:'127.0.0.1',port:0,upstreamPort:coreUpstream.address().port});
  lan.listen(0,'127.0.0.1');await once(lan,'listening');
  const call=(path,method='GET',headers={})=>new Promise((resolve,reject)=>{
    const req=http.request({hostname:'127.0.0.1',port:lan.address().port,path,method,
      headers:{host:'127.0.0.1:0',...headers}},res=>{res.resume();res.on('end',()=>resolve({status:res.statusCode,setCookie:res.headers['set-cookie']}));});
    req.on('error',reject);req.end();
  });
  try{
    assert.equal((await call('/internal/v1/dashboard')).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage/voice/session/ready')).status,403);
    const validTok='stg_'+'a'.repeat(43);
    const stRes=await call('/internal/v1/dashboard/holostage/state?mode=tv_cast','GET',{
      authorization:'Bearer attacker-attempt',
      cookie:`other=1; eva_holostage_session=${validTok}`,
    });
    assert.equal(stRes.status,200);
    assert.equal(stRes.setCookie,undefined);
    assert.equal(seen[0].auth,undefined);
    assert.equal(seen[0].cookie,`eva_holostage_session=${validTok}`);
    const sessRes=await call('/internal/v1/dashboard/holostage/session','POST',{origin:'http://127.0.0.1:0'});
    assert.equal(sessRes.status,200);
    assert.ok(Array.isArray(sessRes.setCookie));
  }finally{
    lan.closeAllConnections();coreUpstream.closeAllConnections();
    await Promise.all([new Promise(r=>lan.close(r)),new Promise(r=>coreUpstream.close(r))]);
  }
});

test('Tailscale Funnel HTTPS stage proxy enforces private_stage grant check, rewrites LiveKit URL to wss://, and proxies /rtc WS', {timeout:5000}, async()=>{
  const privTok='stg_'+'p'.repeat(43);
  const tvTok='stg_'+'t'.repeat(43);
  const voiceTok='v'.repeat(40);
  const coreUpstream=http.createServer((req,res)=>{
    if(req.url==='/internal/v1/dashboard/holostage/voice-grant-check'){
      const ck=req.headers.cookie||'';
      if(ck.includes(privTok)){res.writeHead(200,{'content-type':'application/json'}).end('{"voice_allowed":true}');return;}
      res.writeHead(403).end('ambient denied');return;
    }
    res.writeHead(200).end('ok');
  });
  const voiceUpstream=http.createServer((req,res)=>{
    if(req.url==='/session'&&req.method==='POST'){
      res.writeHead(200,{'content-type':'application/json'}).end(JSON.stringify({
        url:'ws://localhost:7880',token:'eyJhbGci.eyJzdWIi.c2lnbmF0dXJl',room:'eva-voice-1'
      }));
      return;
    }
    res.writeHead(200).end('{"ready":true}');
  });
  let rtcUpgraded=false;
  const lkUpstream=http.createServer((req,res)=>{
    if(req.url?.startsWith('/rtc/validate')){
      res.writeHead(200,{'content-type':'text/plain'}).end('success');
      return;
    }
    res.writeHead(404).end();
  });
  lkUpstream.on('upgrade',(req,sock)=>{
    rtcUpgraded=true;
    sock.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n');
    sock.end();
  });
  for(const s of [coreUpstream,voiceUpstream,lkUpstream]){s.listen(0,'127.0.0.1');await once(s,'listening');}
  const funnelHost='jaap-pc.tail1234.ts.net';
  const lan=createHoloStageLanProxy({
    bindHost:'127.0.0.1',port:0,
    upstreamPort:coreUpstream.address().port,
    voiceUpstreamPort:voiceUpstream.address().port,
    livekitUpstreamPort:lkUpstream.address().port,
    voiceToken:voiceTok,
    publicHost:funnelHost,
  });
  lan.listen(0,'127.0.0.1');await once(lan,'listening');
  const reqFunnel=(path,method,headers={})=>new Promise((resolve,reject)=>{
    const req=http.request({hostname:'127.0.0.1',port:lan.address().port,path,method,headers:{
      host:funnelHost,'x-forwarded-proto':'https',origin:`https://${funnelHost}`,...headers
    }},res=>{
      let body='';res.setEncoding('utf8');res.on('data',c=>body+=c);
      res.on('end',()=>resolve({status:res.statusCode,body}));
    });
    req.on('error',reject);req.end();
  });
  try{
    // Unauthenticated voice -> 401
    assert.equal((await reqFunnel('/internal/v1/dashboard/holostage/voice/session/ready','GET')).status,401);
    // Ambient TV token -> 403
    assert.equal((await reqFunnel('/internal/v1/dashboard/holostage/voice/session','POST',{
      cookie:`eva_holostage_session=${tvTok}`
    })).status,403);
    // Private Pocket token -> 200 and URL rewritten to wss://jaap-pc.tail1234.ts.net
    const vRes=await reqFunnel('/internal/v1/dashboard/holostage/voice/session','POST',{
      cookie:`eva_holostage_session=${privTok}`
    });
    assert.equal(vRes.status,200);
    assert.equal(JSON.parse(vRes.body).url,`wss://${funnelHost}`);
    // LiveKit /rtc/validate preflight with valid JWT -> 200; spoofed other *.ts.net host -> 403
    const valRes=await reqFunnel('/rtc/validate?access_token=eyJhbGciOiJIUzI1NiJ9.eyJyb29tIjoiZXZhIn0.c2lnbmF0dXJlMTIzNDU','GET');
    assert.equal(valRes.status,200);
    assert.equal(valRes.body,'success');
    const spoofRes=await reqFunnel('/internal/v1/dashboard/holostage','GET',{host:'other-node.tail9999.ts.net',origin:'https://other-node.tail9999.ts.net'});
    assert.equal(spoofRes.status,403);
    // LiveKit /rtc WebSocket upgrade with valid JWT -> 101
    const wsStatus=await new Promise((resolve,reject)=>{
      const req=http.request({
        hostname:'127.0.0.1',port:lan.address().port,
        path:'/rtc?access_token=eyJhbGciOiJIUzI1NiJ9.eyJyb29tIjoiZXZhIn0.c2lnbmF0dXJlMTIzNDU',
        headers:{host:funnelHost,origin:`https://${funnelHost}`,connection:'Upgrade',upgrade:'websocket'}
      });
      req.on('upgrade',(_res,sock)=>{sock.destroy();resolve(101);});
      req.on('response',res=>{res.resume();resolve(res.statusCode);});
      req.on('error',reject);req.end();
    });
    assert.equal(wsStatus,101);
    assert.equal(rtcUpgraded,true);
  }finally{
    for(const s of [lan,coreUpstream,voiceUpstream,lkUpstream])s.closeAllConnections();
    await Promise.all([lan,coreUpstream,voiceUpstream,lkUpstream].map(s=>new Promise(r=>s.close(r))));
  }
});

test('local owner allows cross-site top-level GET HTML shell navigations while blocking fetch, iframe, POST, WS, and API routes', {timeout:5000}, async()=>{
  const seen=[];
  let wsUpgraded=0;
  const upstream=http.createServer((req,res)=>{
    seen.push({method:req.method,url:req.url});
    if(req.url==='/internal/v1/dashboard/subroute-redirect'){
      res.writeHead(307,{location:`http://localhost:${upstream.address().port}/internal/v1/dashboard/holostage`}).end();
      return;
    }
    res.writeHead(200,{'content-type':'text/html; charset=utf-8'}).end('<!doctype html><title>Eva</title>');
  });
  upstream.on('upgrade',(_req,sock)=>{
    wsUpgraded+=1;
    sock.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n');
    sock.end();
  });
  upstream.listen(0,'127.0.0.1');await once(upstream,'listening');
  const proxy=createLocalOwner({token:'synthetic-test-authority',port:0,upstreamPort:upstream.address().port});
  proxy.listen(0,'127.0.0.1');await once(proxy,'listening');
  const pPort=proxy.address().port;
  const call=(path,method='GET',headers={})=>new Promise((resolve,reject)=>{
    const req=http.request({
      hostname:'127.0.0.1',port:pPort,path,method,
      headers:{host:`localhost:${pPort}`,...headers}
    },res=>{
      res.resume();
      res.on('end',()=>resolve({status:res.statusCode,location:res.headers.location}));
    });
    req.on('error',reject);req.end();
  });
  const callWs=(path,headers={})=>new Promise((resolve,reject)=>{
    const req=http.request({
      hostname:'127.0.0.1',port:pPort,path,
      headers:{host:`localhost:${pPort}`,connection:'Upgrade',upgrade:'websocket',...headers}
    });
    req.on('upgrade',(_res,sock)=>{sock.destroy();resolve(101);});
    req.on('response',res=>{res.resume();resolve(res.statusCode);});
    req.on('error',reject);req.end();
  });
  const crossSiteDocNav={'sec-fetch-site':'cross-site','sec-fetch-mode':'navigate','sec-fetch-dest':'document','sec-fetch-user':'?1'};
  try{
    // 1. Safe top-level cross-site GET HTML shell navigations succeed (including redirect chains & trailing slashes)
    assert.equal((await call('/internal/v1/dashboard/holostage','GET',crossSiteDocNav)).status,200);
    assert.equal((await call('/internal/v1/dashboard/holostage?mode=cockpit','GET',crossSiteDocNav)).status,200);
    assert.equal((await call('/internal/v1/dashboard','GET',crossSiteDocNav)).status,200);
    const rootRedir=await call('/','GET',crossSiteDocNav);
    assert.equal(rootRedir.status,302);
    assert.equal(rootRedir.location,'/internal/v1/dashboard');
    const slashHoloRedir=await call('/internal/v1/dashboard/holostage/?mode=cockpit','GET',crossSiteDocNav);
    assert.equal(slashHoloRedir.status,302);
    assert.equal(slashHoloRedir.location,'/internal/v1/dashboard/holostage?mode=cockpit');
    const slashDashRedir=await call('/internal/v1/dashboard/','GET',crossSiteDocNav);
    assert.equal(slashDashRedir.status,302);
    assert.equal(slashDashRedir.location,'/internal/v1/dashboard');

    // 2. Host casing and upstream Location port-leak rewrite stay on proxy
    assert.equal((await call('/internal/v1/dashboard/holostage','GET',{...crossSiteDocNav,host:`LOCALHOST:${pPort}`})).status,200);
    const upRedir=await call('/internal/v1/dashboard/subroute-redirect','GET',{'sec-fetch-site':'same-origin'});
    assert.equal(upRedir.status,307);
    assert.equal(upRedir.location,'/internal/v1/dashboard/holostage');

    // 3. Cross-site fetch / XHR (cors & no-cors without Origin) stay strictly 403
    assert.equal((await call('/internal/v1/dashboard/holostage','GET',{'sec-fetch-site':'cross-site','sec-fetch-mode':'no-cors','sec-fetch-dest':'empty'})).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage','GET',{'sec-fetch-site':'cross-site','sec-fetch-mode':'cors','sec-fetch-dest':'empty',origin:'https://foreign.invalid'})).status,403);

    // 4. Cross-site & cross-port iframe / embed / object / fencedframe stay strictly 403
    for(const dest of ['iframe','frame','embed','object','fencedframe']){
      assert.equal((await call('/internal/v1/dashboard/holostage','GET',{'sec-fetch-site':'cross-site','sec-fetch-mode':'navigate','sec-fetch-dest':dest})).status,403);
      assert.equal((await call('/internal/v1/dashboard/holostage','GET',{'sec-fetch-site':'same-site','sec-fetch-mode':'navigate','sec-fetch-dest':dest})).status,403);
    }
    const cbPath='/internal/v1/dashboard/owned-packages/'+'b'.repeat(64)+'/callback';
    assert.equal((await call(cbPath,'GET',{'sec-fetch-site':'cross-site','sec-fetch-mode':'navigate','sec-fetch-dest':'iframe'})).status,403);

    // 5. Cross-site POST, Origin-bearing GET, and cross-site navigations to JSON API routes stay strictly 403
    assert.equal((await call('/internal/v1/dashboard/holostage','POST',{'sec-fetch-site':'cross-site','sec-fetch-mode':'navigate','sec-fetch-dest':'document'})).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage/turn-stream','POST',{'sec-fetch-site':'cross-site','sec-fetch-mode':'cors','sec-fetch-dest':'empty',origin:'https://foreign.invalid'})).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage','GET',{...crossSiteDocNav,origin:'https://foreign.invalid'})).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage','GET',{...crossSiteDocNav,origin:'null'})).status,403);
    assert.equal((await call('/internal/v1/dashboard/model-providers','GET',crossSiteDocNav)).status,403);
    assert.equal((await call('/internal/v1/dashboard/people-memory','GET',crossSiteDocNav)).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage/state','GET',crossSiteDocNav)).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage/voice/session/ready','GET',crossSiteDocNav)).status,403);

    // 6.Encoded traversal and protocol-relative paths stay strictly 403
    assert.equal((await call('//evil.invalid/internal/v1/dashboard/holostage','GET')).status,403);
    assert.equal((await call('/internal/v1/dashboard/holostage/voice/%2e%2e/state','GET')).status,403);

    // 7. Cross-site WebSocket upgrades stay 403 even if spoofing navigate/document; same-origin WS upgrades succeed
    assert.equal(await callWs('/internal/v1/dashboard/browser/ws',{origin:'https://foreign.invalid','sec-fetch-site':'cross-site','sec-fetch-mode':'websocket','sec-fetch-dest':'empty'}),403);
    assert.equal(await callWs('/internal/v1/dashboard/browser/ws',{...crossSiteDocNav}),403);
    assert.equal(await callWs('/internal/v1/dashboard/browser/ws',{origin:`http://localhost:${pPort}`,'sec-fetch-site':'same-origin','sec-fetch-mode':'websocket','sec-fetch-dest':'empty'}),101);
    assert.equal(wsUpgraded,1);
    assert.equal(seen.length,5);
  }finally{
    proxy.closeAllConnections();upstream.closeAllConnections();
    await Promise.all([new Promise(r=>proxy.close(r)),new Promise(r=>upstream.close(r))]);
  }
});

test('local owner accepts IPv6 loopback ::1 when bound to ::1', {timeout:4000}, async()=>{
  const upstream=http.createServer((_req,res)=>res.writeHead(200).end('ipv6-ok'));
  upstream.listen(0,'127.0.0.1');await once(upstream,'listening');
  const proxy=createLocalOwner({token:'synthetic-test-authority',port:0,upstreamPort:upstream.address().port});
  proxy.listen(0,'::1');await once(proxy,'listening');
  const pPort=proxy.address().port;
  try{
    const status=await new Promise((resolve,reject)=>{
      const req=http.request({
        hostname:'::1',port:pPort,path:'/internal/v1/dashboard/holostage',method:'GET',
        headers:{host:`[::1]:${pPort}`,'sec-fetch-site':'cross-site','sec-fetch-mode':'navigate','sec-fetch-dest':'document'}
      },res=>{res.resume();res.on('end',()=>resolve(res.statusCode));});
      req.on('error',reject);req.end();
    });
    assert.equal(status,200);
  }finally{
    proxy.closeAllConnections();upstream.closeAllConnections();
    await Promise.all([new Promise(r=>proxy.close(r)),new Promise(r=>upstream.close(r))]);
  }
});

test('private task list stays reachable through the local owner cockpit', {timeout: 4000}, async () => {
  const calls = [];
  const upstream = http.createServer((req, res) => {
    calls.push([req.url, req.headers.authorization]);
    res.writeHead(200, {'content-type': 'application/json', 'cache-control': 'no-store'});
    res.end(JSON.stringify({items: [{title: 'Eigen privéopdracht'}]}));
  });
  upstream.listen(0, '127.0.0.1');
  await once(upstream, 'listening');
  const proxy = createLocalOwner({token: 'synthetic-owner-auth', port: 0, upstreamPort: upstream.address().port});
  proxy.listen(0, '127.0.0.1');
  await once(proxy, 'listening');
  const url = `http://127.0.0.1:${proxy.address().port}/internal/v1/dashboard/work`;
  try {
    const blocked = await fetch(url, {headers: {'sec-fetch-site': 'cross-site'}});
    assert.equal(blocked.status, 403);
    await blocked.text();
    const allowed = await fetch(url, {headers: {'sec-fetch-site': 'same-origin'}});
    assert.equal(allowed.status, 200);
    assert.deepEqual(await allowed.json(), {items: [{title: 'Eigen privéopdracht'}]});
    assert.deepEqual(calls, [['/internal/v1/dashboard/work', 'Bearer synthetic-owner-auth']]);
  } finally {
    proxy.closeAllConnections();
    upstream.closeAllConnections();
    proxy.close();
    upstream.close();
  }
});

test('only the host owner connector supplies work-return proof to Core', {timeout: 4000}, async () => {
  const token = 'test_owner_secret_token_with_36_chars_ok';
  const seen = [];
  const upstream = http.createServer((req, res) => {
    seen.push([req.url, req.headers['x-eva-local-work-proof']]);
    // Even an accidental upstream header is never exposed to the browser.
    res.writeHead(200, {'x-eva-local-work-proof':'upstream-fixture'}).end('{}');
  });
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening');
  const proxy = createLocalOwner({token, port:0, upstreamPort:upstream.address().port});
  proxy.listen(0, '127.0.0.1'); await once(proxy, 'listening');
  const call = (path, method = 'POST') => new Promise((resolve, reject) => {
    const req = http.request({hostname:'127.0.0.1', port:proxy.address().port, path, method,
      headers:{host:'localhost:0','x-eva-local-work-proof':'caller-value'}}, res => {
        res.resume();
        res.on('end',()=>resolve([res.statusCode, res.headers['x-eva-local-work-proof']]));
      });
    req.on('error', reject);
    req.end();
  });
  try {
    assert.deepEqual(await call('/internal/v1/dashboard/work/return/poll'), [200, undefined]);
    assert.deepEqual(await call('/internal/v1/dashboard/work', 'GET'), [200, undefined]);
    assert.deepEqual(await call('/internal/v1/dashboard/conversation/work', 'GET'), [200, undefined]);
    assert.deepEqual(await call('/internal/v1/dashboard/work/result'), [200, undefined]);
    assert.deepEqual(await call('/internal/v1/dashboard/conversation/respond'), [200, undefined]);
    assert.deepEqual(seen, [
      ['/internal/v1/dashboard/work/return/poll', '268f51bdf456d2f1580bb85c84aeaf4b6a1f5437e870ac2a5632ff284cee6d9b'],
      ['/internal/v1/dashboard/work', '6a0ecba9cfff6e521350ca685003e1d0bfc422ef8b3ac1ae107f608de33eeda7'],
      ['/internal/v1/dashboard/conversation/work', '5f17ac97e6b43df86060e729de9b0def158df2da306fe040ab14de802399571c'],
      ['/internal/v1/dashboard/work/result', 'ddc626af9337e1684acee2493fd8ea29b80c609e67cc5d67557711087f5bd326'],
      ['/internal/v1/dashboard/conversation/respond', undefined],
    ]);
  } finally {
    proxy.closeAllConnections(); upstream.closeAllConnections();
    await Promise.all([new Promise(r => proxy.close(r)), new Promise(r => upstream.close(r))]);
  }
});

test('private work monitoring receives a proof only for the signed action path', {timeout:4000}, async () => {
  const {createHmac} = await import('node:crypto');
  const token = 'synthetic-work-authority';
  const path = '/internal/v1/dashboard/work/privacy';
  const seen = [];
  const upstream = http.createServer((req, res) => {
    seen.push([req.method, req.url, req.headers['x-eva-local-work-proof'], req.headers.origin]);
    req.resume();
    res.writeHead(200).end('{}');
  });
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening');
  const proxy = createLocalOwner({ token, port: 0, upstreamPort: upstream.address().port });
  proxy.listen(0, '127.0.0.1'); await once(proxy, 'listening');
  try {
    const origin = 'http://127.0.0.1:' + proxy.address().port;
    const target = 'http://localhost:' + upstream.address().port;
    for (const method of ['GET', 'POST']) {
      const result = await fetch(origin + path, { method, headers: {
        origin, 'content-type': 'application/json', 'x-eva-local-work-proof': 'untrusted',
      }, body: method === 'POST' ? '{}' : undefined });
      await result.text();
    }
    const proof = createHmac('sha256', token).update('eva-local-work-route-v1\nPOST\n' + path).digest('hex');
    assert.deepEqual(seen, [['GET', path, undefined, target], ['POST', path, proof, target]]);
  } finally {
    proxy.closeAllConnections(); upstream.closeAllConnections();
    await Promise.all([new Promise(r => proxy.close(r)), new Promise(r => upstream.close(r))]);
  }
});
