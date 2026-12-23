// WebRTC AEC3 for Android AudioRecord, which bypasses getUserMedia's AEC.
// One isolated instance per call. Native 16 kHz, 10 ms frames. No VAD or AGC.
// See native/eva-wake-wall/webrtc-aec3/ for the pinned binary and notices.
'use strict';
async function start(){
  const response=await fetch('eva-webrtc-aec3.wasm',{credentials:'omit',mode:'same-origin'});
  if (!response.ok) throw Error('AEC unavailable');
  let memory;
  const {instance}=await WebAssembly.instantiate(await response.arrayBuffer(),{
    env:{emscripten_notify_memory_growth(){}},
    wasi_snapshot_preview1:{
      clock_time_get(id,precision,ptr){
        new DataView(memory.buffer).setBigUint64(ptr,BigInt(Date.now())*1000000n,true);
        return 0;
      },
      fd_write(){return 8;},fd_close(){return 0;},fd_seek(){return 70;}
    }
  });
  const x=instance.exports;
  memory=x.memory;
  x._initialize();
  const apm=x.wap_create(16000,0,-1);
  if (!apm || x.wap_frame(apm)!==160) throw Error('AEC unavailable');
  const mic=x.wap_mic(apm), ref=x.wap_ref(apm), out=x.wap_out(apm);
  self.onmessage=({data:{pcm,reference}})=>{
    for(let i=0;i<pcm.length;i+=160) {
      const input=new Float32Array(memory.buffer,mic,160);
      for(let j=0;j<160;j++) input[j]=pcm[i+j]/32768;
      new Float32Array(memory.buffer,ref,160).set(reference.subarray(i,i+160));
      if(x.wap_process(apm)!==0) throw Error('AEC processing failed');
      const clean=new Float32Array(memory.buffer,out,160);
      for(let j=0;j<160;j++) pcm[i+j]=Math.min(32767,Math.max(-32768,Math.round(clean[j]*32768)));
    }
    self.postMessage(pcm,[pcm.buffer]);
  };
  self.postMessage('ready');
}
start().catch(()=>self.postMessage('failed'));
