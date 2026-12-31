// Run in the same private loopback sandbox as the daemon, from the repository root.
// No Playwright tracing, persistent browser profile, injected API responses or URL credentials.
'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { spawn } = require('node:child_process');
const { createHash } = require('node:crypto');
const { createInterface } = require('node:readline');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

function encode(value){
  if(typeof value==='string')value=Buffer.from(value);
  if(Buffer.isBuffer(value))return Buffer.concat([Buffer.from(`${value.length}:`),value]);
  if(typeof value==='number')return Buffer.from(`i${value}e`);
  const list=Array.isArray(value);
  const elements=list?value:Object.keys(value).sort().flatMap(k=>[k,value[k]]);
  return Buffer.concat([Buffer.from(list?'l':'d'),...elements.map(encode),Buffer.from('e')]);
}
function fixture(root){
  const name='Elevation survey';
  const directory=`${root}/${name}`;
  fs.mkdirSync(directory);
  const contents=new Map();
  const files=Array.from({length:130},(_,i)=>{
    const path=`tile-${String(i+1).padStart(3,'0')}.bin`;
    const bytes=Buffer.alloc(1024,i);
    contents.set(`${directory}/${path}`,bytes);
    return {length:bytes.length,path:[path]};
  });
  const payload=Buffer.concat([...contents.values()]);
  const hashes=[];
  const size=16384;
  for(let i=0;i<payload.length;i+=size)
    hashes.push(createHash('sha1').update(payload.subarray(i,i+size)).digest());
  const info={files,name,'piece length':size,pieces:Buffer.concat(hashes)};
  const metadata=`${root}/survey.torrent`;
  contents.set(metadata,encode({info}));
  for(const [path,bytes] of contents)fs.writeFileSync(path,bytes);
  return {metadata,verify(){
    for(const [path,bytes] of contents)assert.ok(fs.readFileSync(path).equals(bytes),'source changed');
  }};
}
async function start(root,hooks){
  const child=spawn(process.env.TYPEBTD||'build/typebtd',['--state',`${root}/state`,'--allow-root',root,
    '--web','build/index.html','--metrics','--trust-stat'],{stdio:['ignore','pipe','ignore']});
  const stopped=new Promise(resolve=>child.once('close',resolve));
  hooks.push(async()=>{
    if(child.exitCode!==null||child.signalCode!==null)return;
    child.kill('SIGTERM');
    const timer=setTimeout(()=>child.kill('SIGKILL'),3000);
    try{await stopped}finally{clearTimeout(timer)}
  });
  const lines=createInterface({input:child.stdout});
  const timer=setTimeout(()=>lines.close(),5000);
  try{
    let origin;
    for await(const line of lines){
      if(/^control http:\/\/127\.0\.0\.1:\d+$/.test(line))origin=line.slice(8);
      if(origin&&/^listening 127\.0\.0\.1:\d+$/.test(line))return origin;
    }
    throw Error('Local daemon did not become ready');
  }finally{clearTimeout(timer)}
}
test('real daemon: operator lifecycle, file pagination, viewer and preserved source',async t=>{
  const root=fs.realpathSync(fs.mkdtempSync('/tmp/typebt-web-'));
  const hooks=[];
  // Close the browser before terminating the daemon and deleting its private state.
  t.after(async()=>{
    try{await hooks[1]?.()}
    finally{
      try{await hooks[0]?.()}
      finally{fs.rmSync(root,{recursive:true,force:true})}
    }
  });
  const source=fixture(root);
  const origin=await start(root,hooks);
  const browser=await chromium.launch();
  hooks.push(()=>browser.close());
  const page=await browser.newPage({viewport:{width:1280,height:800},colorScheme:'light'});
  page.setDefaultTimeout(7500);
  const $=selector=>page.locator(selector);
  const posts=[];
  let issues=0;
  page.on('pageerror',()=>issues++);
  page.on('request',req=>{
    const url=new URL(req.url());
    if(url.origin!==origin||url.hash||/token/i.test(url.search))issues++;
    if(req.method()==='POST')posts.push(url.pathname.split('/').at(-1));
  });
  async function connect(file){
    // Avoid propagating a Playwright call log containing a password on failure.
    try{
      const secret=fs.readFileSync(`${root}/state/${file}`,'utf8').trim();
      if(!/^[a-f0-9]{64}$/i.test(secret))throw Error();
      await $('#auth input').fill(secret);
      await $('#auth .primary').click();
      await $('#dialog').waitFor({state:'hidden'});
    }catch{throw Error('Local credential entry failed')}
  }
  async function capture(name){
    if(!process.env.REVIEW)return;
    assert.ok(await $('#dialog').isHidden());
    assert.ok(await page.evaluate(()=>!/[a-f0-9]{64}/i.test(document.body.innerText)));
    await page.screenshot({path:`build/web-live/${name}.png`});
  }
  async function confirmed(message){
    await $('#notice').filter({hasText:message}).waitFor();
    await $('#notice button').click();
  }
  const response=await page.goto(origin);
  assert.equal(response.status(),200);
  await $('#auth input').waitFor();
  await connect('token');
  await page.getByText('No transfers yet').waitFor();
  await page.setViewportSize({width:375,height:720});
  await $('#add').click();
  if(process.env.REVIEW){
    assert.equal(await $('#dialog').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    await page.screenshot({path:'build/web-live/import-light.png'});
  }
  await page.setViewportSize({width:1280,height:800});
  await $('[name=metadata]').fill(source.metadata);
  await $('[name=root]').fill(root);
  // A silent, explicit loopback node should produce one observed timeout.
  // Leave KRPC reply and token checks to tests/test_dht.py.
  const node=require('node:dgram').createSocket('udp4');
  const probes=[];
  node.on('message',(msg,addr)=>probes.push({msg,addr}));
  await new Promise((resolve,reject)=>node.once('error',reject).bind(0,'127.0.0.1',resolve));
  t.after(()=>node.close());
  const bootstrap=`127.0.0.1:${node.address().port}`;
  await $('[name=dht]').fill(bootstrap);
  await $('#import .primary').click();
  await confirmed('Torrent added');
  await $('#rows .status.seed').waitFor();
  await $('#rows button').click();
  await $('#tab2').click();
  await page.getByText(/Timeouts: 1 · Connection attempts: 0/).waitFor();
  assert.equal(probes.length,1);
  assert.equal(probes[0].addr.address,'127.0.0.1');
  assert.ok(probes[0].msg.includes('9:get_peers'));
  const detail=await $('.tracker').innerText();
  assert.equal(await $('.tracker dd').last().innerText(),String(probes[0].addr.port));
  assert.ok(detail.includes('Queries: 1 · Replies: 0')&&!detail.includes(bootstrap));
  await capture('dht-retry');
  await $('#tab0').click();
  await page.getByText('No connected peers. Demand is unknown.',{exact:true}).waitFor();
  assert.equal(await $('.finding p').count(),1);
  await $('#act').click();
  await confirmed('Pause accepted');
  await $('#rows .status.stop').waitFor();
  await $('#act').click();
  await confirmed('Resume accepted');
  await $('#rows .status.seed').waitFor();
  await $('#tab3').click();
  await page.getByText('Reused 9 pieces (130 KiB) from checkpoint.').waitFor();
  await capture('checkpoint-resume');
  await page.setViewportSize({width:320,height:640});
  await $('.record').first().click();
  await $('#tab3').click();
  await page.getByText('Reused 9 pieces (130 KiB) from checkpoint.').waitFor();
  assert.ok(await $('#panel').evaluate(el=>el.clientWidth>0&&el.scrollWidth===el.clientWidth));
  await capture('checkpoint-narrow');
  await page.setViewportSize({width:1280,height:800});
  await $('#more').click();
  await $('#recheck').click();
  await confirmed('Recheck accepted');
  await $('#rows .status.seed').waitFor();
  await page.getByText('Reused 0 pieces (0 B) from checkpoint.').waitFor();
  await $('#tab0').click();
  await capture('operator-light');
  await $('#session').click();
  await connect('viewer-token');
  await $('#viewer').waitFor();
  await $('#rows .status.seed').waitFor();
  assert.ok(await $('#act').isDisabled()&&await $('#add').isDisabled());
  await $('#more').click();
  assert.ok(await $('#recheck').isDisabled()&&await $('#remove').isDisabled());
  await page.keyboard.press('Escape');
  await $('#theme').click();
  await $('#tab3').click();
  await $('.file-rows li').nth(127).waitFor({state:'attached'});
  assert.equal(await $('.file-rows li').count(),128);
  await page.getByRole('button',{name:'Next',exact:true}).click();
  await page.getByText(/tile-130\.bin/).waitFor();
  assert.equal(await $('.file-rows li').count(),2);
  await capture('viewer-dark-files');
  await page.getByRole('button',{name:'Previous',exact:true}).click();
  await $('.file-rows li').nth(127).waitFor({state:'attached'});
  assert.equal(await $('.file-rows li').count(),128);
  await page.setViewportSize({width:320,height:640});
  await $('.record').first().click();
  assert.equal(await page.evaluate(()=>document.body.scrollWidth),320);
  await capture('viewer-narrow');
  await $('#tab3').click();
  await page.getByRole('button',{name:'Next',exact:true}).click();
  await page.getByText(/tile-130\.bin/).waitFor();
  assert.equal(await $('#panel').evaluate(el=>el.scrollWidth-el.clientWidth),0);
  await capture('viewer-narrow-files');
  await $('#viewer button').click();
  await connect('token');
  await $('#add:enabled').waitFor();
  assert.ok(await $('#viewer').isHidden());
  await $('.record').first().click();
  await $('#more').click();
  await $('#remove').click();
  await $('#confirm').click();
  await page.getByText('No transfers yet').waitFor();
  await page.setViewportSize({width:1280,height:800});
  const payload=Buffer.alloc(16384+37,73);
  const served=[];
  const mirror=require('node:http').createServer((req,res)=>{
    served.push([req.method,req.url,req.headers.range]);
    res.writeHead(206,{'Content-Range':`bytes 0-${payload.length-1}/${payload.length}`,'Content-Length':payload.length});
    res.end(payload);
  });
  await new Promise((resolve,reject)=>mirror.once('error',reject).listen(0,'127.0.0.1',resolve));
  try{
    const name='Moon sample';
    const info={name,length:payload.length,'piece length':32768,pieces:createHash('sha1').update(payload).digest()};
    const endpoint=`http://127.0.0.1:${mirror.address().port}/sample`;
    fs.writeFileSync(`${root}/sample.torrent`,encode({info,'url-list':endpoint}));
    await $('#add').click();
    await $('[name=metadata]').fill(`${root}/sample.torrent`);
    await $('[name=root]').fill(root);
    await $('[name=mode]').selectOption('download');
    await $('[name=web_seed]').check();
    await $('#import .primary').click();
    await confirmed('Torrent added');
    await $('#rows .status.seed').waitFor();
    await $('#rows button').click();
    await $('#tab2').click();
    await page.getByText(/Download complete ·/).waitFor();
    assert.deepEqual(served,[['GET','/sample',`bytes=0-${payload.length-1}`]]);
    assert.ok(fs.readFileSync(`${root}/${name}`).equals(payload));
    assert.ok(!(await $('#panel').innerText()).includes(endpoint));
    await capture('web-seed');
  }finally{await new Promise(resolve=>mirror.close(resolve))}
  assert.deepEqual(posts,['transfers','pause','resume','recheck','remove','transfers']);
  assert.equal(issues,0);
  source.verify();
});
