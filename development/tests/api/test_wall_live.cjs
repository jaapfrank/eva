const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('one trial owns one native stream, one final handoff, no replay after closure', async () => {
  let socket, closed=0, stopped=0;
  const events=[];
  class Socket {
    constructor(url) {
      socket=this;
      assert.equal(url,'wss://display.test/internal/v1/appliance/living/realtime/wall-live?client_id=display_ab');
      this.readyState=1;
      this.bufferedAmount=0;
    }
    receive(m){ this.onmessage({data:JSON.stringify(m)}); }
    close(){ closed++; }
    send(data){ assert.ok(data instanceof Int16Array); }
  }
  const window={};
  vm.runInNewContext(fs.readFileSync(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-wall-live.js'),'utf8'),
    {window,WebSocket:Socket,location:{host:'display.test'},EventTarget,Event});
  const track={stop(){stopped++;}};
  const stream={getTracks:()=>[track],getAudioTracks:()=>[track]};
  const pc=window.evaWallLiveTransport({createMediaStreamDestination:()=>({stream})},'display_ab',assert.fail);
  const dc=pc.channel, abort=new AbortController();
  const ready=pc.connect(abort.signal);
  socket.receive({type:'ready',backend:'gemini_live'});
  assert.equal((await ready).data.backend,'gemini_live');
  let ended=false;
  dc.addEventListener('close',()=>{ended=true;});
  pc.ontrack=()=>{};
  dc.onopen=()=>{};
  dc.onmessage=({data})=>events.push(JSON.parse(data));
  pc.activate();
  pc.feed(new Int16Array(960));
  const id='turn1';
  socket.receive({type:'input',id,text:'Hoe laat'});
  socket.receive({type:'input',id,text:' is het?'});
  const final={type:'final',id,text:'Hoe laat is het?',handoff:true};
  socket.receive(final);
  socket.receive(final);
  socket.receive({type:'pcm',id,blocks:[]});
  socket.receive({type:'end',id});
  assert.equal(events.filter(m=>m.handoff===true).length,1);
  assert.equal(events.at(-1).turn.transcript,final.text);
  abort.abort();
  dc.close();pc.close();
  assert.equal(ended,true);
  assert.equal(stopped,1);
  assert.equal(closed,1);
});
