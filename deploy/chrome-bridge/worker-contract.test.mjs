import test from 'node:test';import assert from 'node:assert/strict';
import {spawn}from 'node:child_process';import {createInterface}from 'node:readline';import {createRequire}from 'node:module';import {fileURLToPath}from 'node:url';
const req=createRequire(import.meta.url);const {attachExtension}=req('./extension-attach.cjs');const here=fileURLToPath(new URL('.',import.meta.url));
function fixture(factory){const script=`const{EventEmitter}=require('node:events');require(${JSON.stringify(here+'worker.cjs')}).main(${factory}).catch(()=>process.exit(1))`;const child=spawn(process.execPath,['-e',script,here+'package.json'],{stdio:['pipe','pipe','pipe']});const messages=[],waiting=[];createInterface({input:child.stdout}).on('line',line=>{const v=JSON.parse(line);const w=waiting.shift();w?w(v):messages.push(v)});return{child,read:()=>messages.length?Promise.resolve(messages.shift()):new Promise(r=>waiting.push(r)),write:v=>child.stdin.write(JSON.stringify(v)+'\n'),stop:()=>new Promise(r=>{child.once('close',r);child.stdin.end()})};}
for(const [name,factory]of [['file URL',`async()=>({browser:Object.assign(new EventEmitter(),{contexts:()=>[{pages:()=>[{url:()=>"file:///secret",isClosed:()=>false}]}],isConnected:()=>true})})`],['two tabs',`async()=>({browser:Object.assign(new EventEmitter(),{contexts:()=>[{pages:()=>[{},{}]}],isConnected:()=>true})})`]])test('unapproved '+name+' never reaches public tool backend',{timeout:5000},async()=>{const f=fixture(factory);try{assert.equal((await f.read()).tools.length,7);f.write({id:1,method:'connect'});assert.ok((await f.read()).error);f.write({id:2,method:'call',name:'chrome_snapshot'});assert.ok((await f.read()).error);}finally{assert.equal(await f.stop(),0)}});
test('tool call before explicit connection denied',{timeout:5000},async()=>{const f=fixture('async()=>{throw Error("must not attach")}');try{assert.equal((await f.read()).tools.length,7);f.write({id:1,method:'call',name:'chrome_snapshot'});assert.ok((await f.read()).error);}finally{assert.equal(await f.stop(),0)}});
test('unreviewed attach version refused before native core execution',async()=>{let loaded=0;const mock=()=>{loaded++;return{version:'wrong'}};mock.resolve=()=>here+'worker.cjs';await assert.rejects(attachExtension(mock),/Unreviewed/);assert.equal(loaded,1)});
test('unreviewed attach hash refused before native core execution',async()=>{let native=0;const expected=req('./extension-attach.json');const mock=name=>{if(name==='@playwright/mcp/package.json')return{version:expected.packageVersion};if(name==='playwright-core/package.json')return{version:expected.playwrightCoreVersion};native++;return{}};mock.resolve=()=>here+'worker.cjs';await assert.rejects(attachExtension(mock),/Unreviewed/);assert.equal(native,0)});

test('extension uses the exact upstream bundle without browser server options', async () => {
 const file = req.resolve('playwright-core/lib/coreBundle');
 const {tools} = req(file);
 let calls = 0;
 const mock = name => name !== file ? req(name) : {tools:{
   resolveCLIConfigForMCP: tools.resolveCLIConfigForMCP,
   createBrowserWithInfo(...args) {
     calls++;
     assert.equal(args.length, 3);
     assert.equal(args[0].saveSession, false);
     assert.equal(args[0].extension, true);
   }
 }};
 mock.resolve = req.resolve;
 await attachExtension(mock);
 assert.equal(calls, 1);
});
