// Pipe the packaged dashboard conversation HTML into this isolated browser.
const assert=require('node:assert/strict');
const {chromium}=require(process.env.EVA_DASHBOARD_PLAYWRIGHT_PACKAGE);
const {createHash}=require('node:crypto');
const html=require('node:fs').readFileSync(0,'utf8');
const root='http://127.0.0.1:9999/internal/v1/dashboard/';
const output='Uitsluitend voor de eigenaar';
const contract='EvaPrivateWorkReturn/v1';
const result={output,work_id:'work-one',operation_id:'a'.repeat(64),
  output_sha256:createHash('sha256').update(output).digest('hex')};

(async()=>{
  const browser=await chromium.launch({executablePath:process.env.EVA_DASHBOARD_CHROMIUM,
    headless:true,args:['--no-sandbox','--disable-gpu']});
  try {
    const page=await browser.newPage();
    const errors=[];
    page.on('pageerror',err=>errors.push(err.message));
    const denial=process.argv[2];
    let guest=false, checks=0, cards=0, polls=0, ack=0;
    let release;
    const stalled=new Promise(resolve=>{release=resolve;});
    await page.route('**/*',async route=>{
      const req=route.request(), url=req.url();
      if(!url.startsWith(root))return route.abort();
      switch(url.slice(root.length)){
        case 'conversation': return route.fulfill({contentType:'text/html',body:html});
        case 'conversation/voice-client.js':return route.fulfill({contentType:'text/javascript',body:''});
        case 'work/privacy':
          assert.equal(req.method(),'POST');assert.deepEqual(req.postDataJSON(),{});checks++;
          return route.fulfill({status:guest?403:200,json:{state:guest?'denied':'private'}});
        case 'conversation/work':
          if(++cards===2){
            if(denial==='card')return route.fulfill({status:403,json:{}});
            await stalled;
          }
          return route.fulfill({json:{contract:'EvaConversationWork/v1',conversation_id:'dashboard:one',
            jobs:[{work_id:'work-one',state:'verified',task_preview:'Privéopdracht',origin_message_id:'fixture'}]}});
        case 'work/return/history':return route.fulfill({json:{contract,status:'history',results:ack?[result]:[]}});
        case 'work/return/poll':
          if(++polls===2){
            if(denial==='poll')return route.fulfill({status:401,json:{}});
            await stalled;
          }
          return route.fulfill({json:polls===1?{contract,status:'claimed',result}:{contract,status:'idle',result:null}});
        case 'work/return/ack':
          assert.equal(guest,false);ack++;
          return route.fulfill({json:{contract,status:'acknowledged'}});
        default:return route.fulfill({status:403,json:{}});
      }
    });
    await page.goto(root+'conversation');
    const card=page.getByText('Privéopdracht',{exact:true}), body=page.getByText(output,{exact:true});
    const visible=async()=>{await card.waitFor();await body.waitFor();};
    const hidden=async()=>{
      await Promise.all([card,body].map(item=>item.waitFor({state:'detached',timeout:5700})));
      assert.equal(await page.locator('[data-work-id]').count(),0);
    };
    await visible();
    await page.evaluate(()=>{
      document.querySelector('#chat .state').dataset.messageId='fixture';
      window.dispatchEvent(new Event('eva-reply-saved'));
    });
    await page.waitForTimeout(600);
    if(denial){
      assert.equal(ack,1);
      assert.equal(checks,1);
      assert.equal(await card.count()+await body.count(),0);
      release();
      await page.waitForTimeout(300);
      assert.equal(await card.count()+await body.count(),0);
      assert.deepEqual(errors,[]);
      console.log(JSON.stringify({denial,checks,ack}));
      return;
    }
    assert.deepEqual([cards,polls,ack],[2,2,1]);
    guest=true;
    await hidden();
    release();
    await page.waitForTimeout(300);
    await hidden();
    guest=false;
    await visible();
    assert.equal(ack,1);
    await page.evaluate(()=>window.dispatchEvent(new Event('pagehide')));
    await hidden();
    guest=true;
    await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true})));
    await page.waitForTimeout(400);
    await hidden();
    assert.equal(ack,1);assert.ok(checks>=4);assert.deepEqual(errors,[]);
    console.log(JSON.stringify({checks,ack,guestShield:true,lateResponsesHidden:true}));
  } finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
