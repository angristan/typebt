// Run in the same private loopback sandbox as the daemon, from the repository root.
// No Playwright tracing, persistent browser profile, injected API responses or URL credentials.
'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { execFileSync, spawn } = require('node:child_process');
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
  const magnet='magnet:?xt=urn:btih:'+createHash('sha1').update(encode(info)).digest('hex');
  return {metadata,magnet,verify(copy,omitted=[]){
    for(const [path,bytes] of contents){
      if(copy&&path===metadata)continue;
      const file=copy?copy+path.slice(root.length):path;
      if(omitted.includes(path.slice(directory.length+1))){
        assert.ok(!fs.existsSync(file),'skipped payload unexpectedly published');
      }else assert.ok(fs.readFileSync(file).equals(bytes),'payload changed');
    }
  }};
}
function loopbackCert(directory){
  const cert=`${directory}/loopback.pem`,key=`${directory}/loopback.key`;
  execFileSync('openssl',['req','-new','-x509','-days','1','-noenc','-newkey','ec',
    '-pkeyopt','ec_paramgen_curve:prime256v1','-keyout',key,'-out',cert,'-subj','/CN=Test mirror',
    '-addext','subjectAltName=IP:127.0.0.1','-addext','extendedKeyUsage=serverAuth'],
    {stdio:'ignore',timeout:5000});
  return {cert,key};
}
async function start(root,hooks,env=process.env){
  const child=spawn(process.env.TYPEBTD||'build/typebtd',['--state',`${root}/state`,'--allow-root',root,
    '--web','build/index.html','--metrics','--trust-stat'],{env,stdio:['ignore','pipe','ignore']});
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
      if(origin&&/^listening 127\.0\.0\.1:\d+$/.test(line))return {origin,peer:line.slice(10)};
    }
    throw Error('Local daemon did not become ready');
  }finally{clearTimeout(timer)}
}
test('real daemon: operator lifecycle, speed limits, file pagination, viewer and preserved source',async t=>{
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
  const directory=fs.mkdtempSync('/tmp/typebt-mirror-');
  t.after(()=>fs.rmSync(directory,{recursive:true,force:true}));
  const {cert,key}=loopbackCert(directory);
  const source=fixture(root);
  const {origin}=await start(root,hooks,{...process.env,SSL_CERT_FILE:cert});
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
    if(req.method()==='POST'){
      const action=url.pathname.split('/').at(-1);
      if(['pause','resume','recheck','remove','labels'].includes(action)&&!/^[0-9a-f]{16}$/.test(req.postDataJSON()?.version))issues++;
      posts.push(action);
    }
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
  const idle=await page.waitForResponse(r=>r.url().startsWith(`${origin}/v1/snapshot?since=`));
  const empty=await idle.json();
  assert.equal(empty.base_cursor,new URL(idle.url()).searchParams.get('since'));
  assert.notEqual(empty.cursor,empty.base_cursor);
  assert.equal(empty.transfer_count,0);
  assert.deepEqual(empty.transfers,[]);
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
  const history=page.waitForResponse(r=>r.url().endsWith('/history'));
  await $('#tab0').click();
  const past=await (await history).json();
  assert.ok(past.samples.length>0&&past.samples.every(s=>s.requests===0&&s.peers===0));
  await $('.track.requests rect.zero').first().waitFor({state:'attached'});
  const lastSlot=59-Math.floor(past.samples.at(-1).age_ms/1000);
  await $('#scrub').fill(String(lastSlot));
  assert.equal(await $('[data-read=requests]').innerText(),'0');
  await page.getByText('No connected peers. Demand is unknown.',{exact:true}).waitFor();
  assert.equal(await $('.finding p').count(),1);
  const paused=page.waitForResponse(async r=>r.url().startsWith(`${origin}/v1/snapshot?since=`)&&
    (await r.json()).transfers.some(t=>t.state==='paused'));
  await $('#act').click();
  await confirmed('Pause accepted');
  await $('#rows .status.stop').waitFor();
  const replacement=await paused;
  assert.equal((await replacement.json()).base_cursor,new URL(replacement.url()).searchParams.get('since'));
  await $('#act').click();
  await confirmed('Resume accepted');
  await $('#rows .status.seed').waitFor();
  await $('#tab3').click();
  await page.getByText('Reused 9 pieces (130 KiB) from checkpoint.').waitFor();
  assert.equal(await $('.file-rows select').count(),0);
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
  // Compare the editor's snapshot with the daemon's independent limits endpoint.
  const endpoint=`${origin}/v1/limits`;
  const auth=file=>({Authorization:`Bearer ${fs.readFileSync(`${root}/state/${file}`,'utf8').trim()}`});
  const labelPath=`${origin}/v1/transfers/${source.magnet.split(':').at(-1)}/labels`;
  const readLabels=async()=>{
    const reply=await fetch(labelPath,{headers:auth('viewer-token')});
    assert.equal(reply.status,200);
    return reply.json();
  };
  assert.equal(empty.transfer_labels,true);
  const before=await readLabels();
  assert.deepEqual(before.labels,[]);
  await $('#edit-labels').click();
  const editor=$('#label-editor textarea');
  await editor.fill('Research , À vérifier');
  const submitted=page.waitForResponse(labelPath);
  await editor.press('Enter');
  const written=await submitted;
  assert.equal(written.status(),200);
  const labels=['Research','À vérifier'];
  assert.deepEqual(written.request().postDataJSON(),{version:before.version,labels});
  await confirmed('Labels saved');
  await $('.labels bdi').filter({hasText:'À vérifier'}).waitFor();
  const current=await readLabels();
  assert.deepEqual(current.labels,labels);
  assert.notEqual(current.version,before.version);
  // Another operator edits this transfer after the browser has submitted.
  await $('#edit-labels').click();
  assert.equal(await editor.inputValue(),labels.join(', '));
  await editor.fill('');
  let winner;
  await page.route(labelPath,async route=>{
    const other=await fetch(labelPath,{method:'POST',headers:{...auth('token'),'Content-Type':'application/json'},
      body:JSON.stringify({version:current.version,labels:['Archive']})});
    winner=other.status;
    await route.continue();
  },{times:1});
  const outdated=page.waitForResponse(labelPath);
  await editor.press('Enter');
  assert.equal((await outdated).status(),409);
  assert.equal(winner,200);
  await $('#label-editor [role=alert]').filter({hasText:'Labels not saved'}).waitFor();
  assert.ok(await $('#label-editor [data-write]').isDisabled());
  assert.equal(await editor.inputValue(),'');
  await page.keyboard.press('Escape');
  await $('.labels bdi').filter({hasText:'Archive'}).waitFor();
  await capture('labels');
  async function readLimits(file,upload_kib_s,download_kib_s){
    const reply=await fetch(endpoint,{headers:auth(file)});
    assert.equal(reply.status,200);
    const current=await reply.json();
    assert.match(current.version,/^[a-f0-9]{16}$/);
    assert.deepEqual(current,{upload_kib_s,download_kib_s,version:current.version});
    return current;
  }
  const initial=await readLimits('token',0,0);
  await $('#limits').press('Enter');
  const upload=page.getByLabel('Upload (KiB/s)',{exact:true});
  const download=page.getByLabel('Download (KiB/s)',{exact:true});
  assert.equal(await upload.inputValue(),'0');
  assert.equal(await download.inputValue(),'0');
  assert.match(await $('#limit-range').innerText(),/0 in either field/);
  await upload.fill('128');
  const saved=page.waitForResponse(endpoint);
  await upload.press('Enter');
  const reply=await saved;
  assert.equal(reply.status(),200);
  assert.deepEqual(reply.request().postDataJSON(),{...initial,upload_kib_s:128});
  assert.deepEqual(await reply.json(),{ok:true});
  await confirmed('Session speed limits saved.');
  const applied=await readLimits('token',128,0);
  assert.notEqual(applied.version,initial.version);
  await $('#limits .up').waitFor();
  await $('#limits').click();
  await $('#speed [data-write]:enabled').waitFor();
  assert.equal(await upload.inputValue(),'128');
  assert.deepEqual(await $('#current-limits b').allTextContents(),['128 KiB/s','Unlimited']);
  await upload.fill('256');
  // Let a second operator win after submission, before the real POST reaches
  // the daemon. Both writes and the conflict response go over private loopback.
  let competingStatus;
  await page.route(endpoint,async route=>{
    const other=await fetch(endpoint,{method:'POST',headers:{...auth('token'),'Content-Type':'application/json'},
      body:JSON.stringify({version:applied.version,upload_kib_s:0,download_kib_s:2048})});
    competingStatus=other.status;
    await route.continue();
  },{times:1});
  const conflict=page.waitForResponse(endpoint);
  await $('#speed [data-write]').click();
  const rejected=await conflict;
  assert.equal(competingStatus,200);
  assert.equal(rejected.status(),409);
  assert.deepEqual(rejected.request().postDataJSON(),{...applied,upload_kib_s:256});
  await $('#speed [role=alert]').filter({hasText:'Limits not saved'}).waitFor();
  await $('#speed [role=status]').filter({hasText:'Reopen'}).waitFor();
  assert.deepEqual(await $('#current-limits b').allTextContents(),['Unlimited','2,048 KiB/s']);
  assert.equal(await upload.inputValue(),'256');
  assert.equal(await download.inputValue(),'0');
  assert.ok(await $('#speed [data-write]').isDisabled());
  if(process.env.REVIEW)await $('#dialog').screenshot({path:'build/web-live/limits-conflict.png'});
  await page.keyboard.press('Escape');
  await $('#limits:focus').waitFor();
  await $('#session').click();
  await connect('viewer-token');
  await $('#viewer').waitFor();
  await $('#rows .status.seed').waitFor();
  await $('#q').fill('label:Archive');
  await $('.labels bdi').filter({hasText:'Archive'}).waitFor();
  assert.equal(await $('#edit-labels').count(),0);
  await $('#q').fill('label:');
  assert.equal(await $('#matches').innerText(),'0');
  await $('#q').fill('');
  await $('#rows .status.seed').waitFor();
  assert.ok(await $('#act').isDisabled()&&await $('#add').isDisabled());
  await $('#more').click();
  assert.ok(await $('#recheck').isDisabled()&&await $('#remove').isDisabled());
  await page.keyboard.press('Escape');
  await $('#theme').click();
  const winning=await readLimits('viewer-token',0,2048);
  assert.notEqual(winning.version,applied.version);
  await $('#limits').click();
  assert.deepEqual(await $('#current-limits b').allTextContents(),['Unlimited','2,048 KiB/s']);
  assert.equal(await $('#speed input,#speed [data-write]').count(),0);
  if(process.env.REVIEW)await $('#dialog').screenshot({path:'build/web-live/limits-viewer.png'});
  await $('#speed [data-close]').click();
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
  await $('.track.requests rect').first().waitFor({state:'attached'});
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
  const mirror=require('node:https').createServer({cert:fs.readFileSync(cert),key:fs.readFileSync(key)},(req,res)=>{
    served.push([req.method,req.url,req.headers.range]);
    res.writeHead(206,{'Content-Range':`bytes 0-${payload.length-1}/${payload.length}`,'Content-Length':payload.length});
    res.end(payload);
  });
  await new Promise((resolve,reject)=>mirror.once('error',reject).listen(0,'127.0.0.1',resolve));
  try{
    const name='Moon sample';
    const info={name,length:payload.length,'piece length':32768,pieces:createHash('sha1').update(payload).digest()};
    const endpoint=`https://127.0.0.1:${mirror.address().port}/sample`;
    fs.writeFileSync(`${root}/sample.torrent`,encode({info,'url-list':endpoint}));
    await $('#add').click();
    await $('[name=metadata]').fill(`${root}/sample.torrent`);
    await $('[name=root]').fill(root);
    await $('[name=mode]').selectOption('download');
    await $('[name=web_seed]').check();
    assert.ok(!await $('#start-paused').isChecked());
    await $('#start-paused').check();
    await $('#import .primary').click();
    await confirmed('Torrent added paused');
    await $('#rows .status.stop').waitFor();
    assert.deepEqual(served,[]);
    await $('#rows button').click();
    await $('#tab3').click();
    await $('.file-rows li').waitFor();
    assert.equal(await $('.file-rows select').count(),0);
    await $('#act').click();
    await confirmed('Resume accepted');
    await $('#rows .status.seed').waitFor();
    await $('#rows button').click();
    await $('#tab2').click();
    await page.getByText(/Download complete ·/).waitFor();
    await page.getByText('1 HTTPS · 0 HTTP',{exact:true}).waitFor();
    assert.deepEqual(served,[['GET','/sample',`bytes=0-${payload.length-1}`]]);
    assert.ok(fs.readFileSync(`${root}/${name}`).equals(payload));
    assert.ok(!(await $('#panel').innerText()).includes(endpoint));
    await capture('web-seed');
  }finally{await new Promise(resolve=>mirror.close(resolve))}
  assert.deepEqual(posts,['transfers','pause','resume','recheck','labels','labels','limits','limits','remove','paused','resume']);
  assert.equal(issues,0);
  source.verify();
});

test('real daemon: cancel a pending magnet, then select and publish a subset',async t=>{
  const root=fs.realpathSync(fs.mkdtempSync('/tmp/typebt-magnet-'));
  const original=`${root}/original`,copy=`${root}/copy`;
  for(const path of [original,copy])fs.mkdirSync(path);
  const hooks=[];
  t.after(async()=>{
    try{for(const stop of hooks.reverse())await stop()}
    finally{fs.rmSync(root,{recursive:true,force:true})}
  });
  const source=fixture(original);
  const seed=await start(original,hooks);
  const receiver=await start(copy,hooks);
  const auth=dir=>({Authorization:`Bearer ${fs.readFileSync(`${dir}/state/token`,'utf8').trim()}`});
  const added=await fetch(`${seed.origin}/v1/transfers`,{
    method:'POST',headers:{...auth(original),'Content-Type':'application/json'},
    body:JSON.stringify({metadata:source.metadata,root:original,mode:'seed'})
  });
  assert.equal(added.status,200);
  const browser=await chromium.launch();
  hooks.push(()=>browser.close());
  const page=await browser.newPage({viewport:{width:1080,height:800}});
  const $=selector=>page.locator(selector);
  page.setDefaultTimeout(7500);
  let issues=0,writes=0;
  page.on('pageerror',()=>issues++);
  page.on('request',req=>{
    const url=new URL(req.url());
    if(url.origin!==receiver.origin||url.hash||
      (url.search&&!(url.pathname.endsWith('/files')&&/^\?offset=\d+$/.test(url.search))&&
        !(url.pathname==='/v1/snapshot'&&/^\?since=[a-f0-9]{16}$/.test(url.search))))issues++;
    if(req.method()==='POST')writes++;
  });
  await page.goto(receiver.origin);
  try{
    await $('#auth input').fill(fs.readFileSync(`${copy}/state/token`,'utf8').trim());
    await $('#auth .primary').click();
    await $('#add:enabled').waitFor();
  }catch{throw Error('Local credential entry failed')}
  async function submit(peer,paused=false){
    await $('#add:enabled').click();
    await $('[name=metadata]').fill(source.magnet);
    await $('[name=root]').fill(copy);
    await $('[name=mode]').selectOption('download');
    await $('[name=connect]').fill(peer);
    if(paused)await $('#start-paused').check();
    await $('#import .primary').click();
  }
  const silent=require('node:net').createServer();
  const sockets=new Set();
  const hello=new Promise(resolve=>silent.on('connection',socket=>{
    sockets.add(socket);
    socket.on('error',()=>{});
    socket.on('close',()=>sockets.delete(socket));
    socket.once('data',()=>resolve(socket));
  }));
  await new Promise((resolve,reject)=>silent.once('error',reject).listen(0,'127.0.0.1',resolve));
  try{
    await submit(`127.0.0.1:${silent.address().port}`);
    await $('#import .primary:disabled').waitFor();
    assert.equal(await $('#import .primary').innerText(),'Resolving…');
    assert.ok(await $('[name=metadata]').isDisabled());
    await page.getByText(/Fetching and verifying metadata/).waitFor();
    const peer=await Promise.race([hello,require('node:timers/promises').setTimeout(2000,null,{ref:false})]);
    assert.ok(peer,'no magnet handshake');
    const closed=new Promise(resolve=>peer.once('close',()=>resolve(true)));
    await page.keyboard.press('Escape');
    await $('#dialog').waitFor({state:'hidden'});
    assert.ok(await Promise.race([closed,require('node:timers/promises').setTimeout(1400,false,{ref:false})]),
      'cancelling the POST did not promptly close the metadata peer');
    await $('#notice').filter({hasText:'Stopped waiting'}).waitFor();
    await $('#notice button').click();
    await page.getByText('No transfers yet').waitFor();
    assert.equal(fs.existsSync(`${copy}/state/session.json`),false);
  }finally{
    for(const socket of sockets)socket.destroy();
    await new Promise(resolve=>silent.close(resolve));
  }
  const snapshot=await fetch(`${seed.origin}/v1/snapshot`,{headers:auth(original)});
  assert.equal((await snapshot.json()).transfers[0].state,'seeding');
  await submit(seed.peer,true);
  await $('#notice').filter({hasText:'Torrent added paused'}).waitFor();
  await $('#rows .status.stop').waitFor();
  await $('#rows button').click();
  await $('#tab3').click();
  await page.getByRole('button',{name:'Next',exact:true}).click();
  const last=$('[data-priority="129"]');
  await last.waitFor();
  const version=await last.getAttribute('data-version');
  assert.match(version,/^[a-f0-9]{16}$/);
  await last.selectOption('high');
  await $('#notice').filter({hasText:'File 130 priority set to high'}).waitFor();
  await $('[data-priority="129"][data-value=high][aria-disabled=false]').waitFor();
  assert.notEqual(await last.getAttribute('data-version'),version);
  assert.equal(await last.inputValue(),'high');
  assert.equal(await $('.file-rows li').count(),2);
  assert.ok(await $('#rows .status.stop').isVisible());
  if(process.env.REVIEW){
    await $('#panel').evaluate(panel=>panel.scrollTop=panel.scrollHeight);
    await $('#inspector').screenshot({path:'build/web-live/paused-priority.png'});
  }
  // The final two files make up the entire last piece. Omitting both
  // must leave eight whole pieces, with the original 130-file list intact.
  for(const index of [129,128]){
    const field=$(`[data-priority="${index}"]`);
    await field.selectOption('skip');
    await $(`[data-priority="${index}"][data-value=skip][aria-disabled=false]`).waitFor();
  }
  const choice=await last.getAttribute('data-version');
  const activation=page.waitForRequest(req=>req.url().endsWith('/resume'));
  await $('#act').click();
  assert.deepEqual((await activation).postDataJSON(),{version:choice});
  await $('#rows .status').filter({hasText:'Sharing'}).waitFor();
  await $('.file-rows .skipped').nth(1).waitFor();
  assert.equal(await $('.file-rows select').count(),0);
  assert.match(await $('.piece-meta').innerText(),/8 of 8 required pieces verified/);
  assert.match(await $('.files').innerText(),/128 KiB of 130 KiB selected · 2 skipped/);
  if(process.env.REVIEW)await $('#inspector').screenshot({path:'build/web-live/sharing.png'});
  assert.equal(writes,6);
  assert.equal(issues,0);
  assert.ok(!fs.readFileSync(`${copy}/state/session.json`,'utf8').includes('magnet:'));
  assert.ok(!await page.evaluate(()=>JSON.stringify(sessionStorage).includes('magnet:')));
  source.verify();
  source.verify(copy,['tile-129.bin','tile-130.bin']);
  const viewer=await browser.newPage({viewport:{width:1280,height:800}});
  viewer.setDefaultTimeout(7500);
  await viewer.goto(seed.origin);
  try{
    await viewer.locator('#auth input').fill(fs.readFileSync(`${original}/state/viewer-token`,'utf8').trim());
    await viewer.locator('#auth .primary').click();
    await viewer.locator('#viewer').waitFor();
  }catch{throw Error('Local viewer credential entry failed')}
  await viewer.locator('#rows button').first().click();
  const details=viewer.locator('.io-observation');
  await details.getByText(/verified read .* ago/).waitFor();
  await viewer.locator('.finding h3').filter({hasText:/No interested peers|Peer discovery/}).waitFor();
  assert.match(await details.innerText(),/upload .* ago/);
  assert.equal((await viewer.locator('.finding').innerText()).match(/request [^·\n]*? ago/gi)?.length,1);
  assert.ok(await viewer.locator('#act').isDisabled());
  if(process.env.REVIEW)await viewer.locator('#inspector').screenshot({path:'build/web-live/served.png'});
});

test('real daemon: verified location relink and move file stay paused and preserve the original copy',async t=>{
  const root=fs.realpathSync(fs.mkdtempSync('/tmp/typebt-location-'));
  const hooks=[];
  t.after(async()=>{
    try{await hooks[1]?.()}
    finally{
      try{await hooks[0]?.()}
      finally{fs.rmSync(root,{recursive:true,force:true})}
    }
  });
  const name='Survey.bin',copy=`${root}/copy`,destination=`${root}/archive`;
  const payload=Buffer.alloc(16384,71);
  const info={name,length:payload.length,'piece length':16384,pieces:createHash('sha1').update(payload).digest()};
  fs.writeFileSync(`${root}/survey.torrent`,encode({info}));
  fs.mkdirSync(copy);fs.mkdirSync(destination);
  for(const parent of [root,copy])fs.writeFileSync(`${parent}/${name}`,payload);
  const {origin}=await start(root,hooks);
  const browser=await chromium.launch();
  hooks.push(()=>browser.close());
  const page=await browser.newPage();
  const $=selector=>page.locator(selector);
  page.setDefaultTimeout(10000);
  await page.goto(origin);
  try{
    await $('#auth input').fill(fs.readFileSync(`${root}/state/token`,'utf8').trim());
    await $('#auth .primary').click();
  }catch{throw Error('Local credential entry failed')}
  await $('#add').click();
  await $('[name=metadata]').fill(`${root}/survey.torrent`);
  await $('[name=root]').fill(root);
  await $('#import .primary').click();
  await $('#rows .status.seed').waitFor();
  await $('#rows button').click();
  await $('#act').click();
  await $('#rows .status.stop').waitFor();
  for(const [operation,parent,success] of [['relink',copy,'Data verified and relinked'],['move',destination,'File moved']]){
    await $('#location').click();
    if(operation==='move')await $('#location-change').click();
    await $('#location-draft select').selectOption(operation);
    await $('#location-draft textarea').fill(parent);
    await $('#location-editor .primary').click();
    assert.ok(await $('#location-message').isHidden());
    assert.ok(!(await $('#location-editor').innerText()).includes('Location updated.'));
    assert.equal(await $('#proposed-path').textContent(),`${parent}/${name}`);
    if(operation==='move')await $('#location-editor input').check();
    await $('#location-editor .primary').click();
    await $('#location-editor [role=status]').filter({hasText:success}).waitFor();
    assert.equal(await $('#current-path').textContent(),`${parent}/${name}`);
    await page.keyboard.press('Escape');
    assert.ok(await $('#rows .status.stop').isVisible());
    assert.ok(fs.readFileSync(`${root}/${name}`).equals(payload));
    assert.ok(fs.readFileSync(`${parent}/${name}`).equals(payload));
    assert.equal(fs.existsSync(`${copy}/${name}`),operation==='relink');
  }
  await $('#act').click();
  await $('#rows .status.seed').waitFor();
});

test('real daemon: cancel a running check and resolve a different interrupted move',async t=>{
  const root=fs.realpathSync(fs.mkdtempSync('/tmp/typebt-location-recovery-'));
  const hooks=[];
  t.after(async()=>{
    try{await hooks[1]?.()}
    finally{
      try{await hooks[0]?.()}
      finally{fs.rmSync(root,{recursive:true,force:true})}
    }
  });
  const state=`${root}/state`,source=`${root}/original`,target=`${root}/destination`;
  for(const path of [state,source,target])fs.mkdirSync(path,{mode:0o700});
  const sha=(algorithm,bytes)=>createHash(algorithm).update(bytes).digest('hex');
  function paused(info){
    const meta=encode({info}),digest=sha('sha256',meta);
    fs.writeFileSync(`${state}/${digest}.torrent`,meta);
    return {id:sha('sha1',encode(info)),digest,root:source,mode:'seed',connect:'',announce:false,
      paused:true,publishing:false};
  }
  // Model an interrupted rename with the expected inode at the destination
  // and a different file obstructing the original name. Keep mtime exact.
  const payload=Buffer.alloc(16384,71),name='Survey.bin';
  const info={name,length:payload.length,'piece length':16384,pieces:createHash('sha1').update(payload).digest()};
  const held=paused(info);
  const moved=`${target}/${name}`,old=`${source}/${name}`;
  fs.writeFileSync(moved,payload);fs.utimesSync(moved,1,1);
  fs.writeFileSync(old,'retain');
  const stat=fs.statSync(moved);
  const identity={dev:stat.dev,source:fs.statSync(source).ino,source_hi:0,target:fs.statSync(target).ino,
    target_hi:0,leaf:stat.ino,leaf_hi:0,length:payload.length,modified:1000000000,
    commitment:sha('sha256',`${sha('sha256',encode(info))}:${name}`)};
  const intent={identity,ticket:'1234567890abcdef',digest:held.digest,source,target};
  // A sparse file leaves enough work for an actual cancellation over HTTP.
  const width=1<<20,count=16384,large='Contour data.bin';
  const hash=createHash('sha1').update(Buffer.alloc(width)).digest();
  const other=paused({name:large,length:width*count,'piece length':width,pieces:Buffer.alloc(count*20,hash)});
  fs.writeFileSync(`${source}/${large}`,'');fs.truncateSync(`${source}/${large}`,width*count);
  const session=`${state}/session.json`;
  fs.writeFileSync(session,JSON.stringify({version:9,limits:{upload_kib_s:0,download_kib_s:0},
    transfers:[other,held],pending_moves:{[held.id]:intent}}));
  const {origin}=await start(root,hooks);
  const browser=await chromium.launch();
  hooks.push(()=>browser.close());
  const page=await browser.newPage();
  page.setDefaultTimeout(7500);
  const $=selector=>page.locator(selector);
  const writes=[];
  page.on('request',req=>{
    if(req.method()==='POST')writes.push(req.postDataJSON().operation);
  });
  await page.goto(origin);
  try{
    await $('#auth input').fill(fs.readFileSync(`${state}/token`,'utf8').trim());
    await $('#auth .primary').click();
  }catch{throw Error('Local credential entry failed')}
  await $('#rows button').filter({hasText:large}).click();
  await $('#location').click();
  const submit=$('#location-editor .primary');
  await $('#location-draft select').selectOption('move');
  await $('#location-draft textarea').fill(target);
  await submit.click();await $('#location-editor input').check();await submit.click();
  await submit.filter({hasText:'Cancel check'}).click();
  await $('#location-editor [role=status]').filter({hasText:'cancelled'}).waitFor();
  assert.equal(fs.statSync(`${source}/${large}`).size,width*count);
  assert.ok(!fs.existsSync(`${target}/${large}`));
  await page.keyboard.press('Escape');
  await $('#rows button').filter({hasText:name}).click();
  await $('#location').click();
  await submit.filter({hasText:'Check again'}).waitFor();
  assert.equal(await $('#current-path').textContent(),old);
  assert.equal(await $('#location-target').textContent(),moved);
  assert.match(await $('#location-editor').innerText(),/may already have moved/);
  fs.renameSync(old,`${source}/retained`);
  await submit.click();
  await $('#location-editor [role=status]').filter({hasText:'File moved'}).waitFor();
  assert.equal(await $('#current-path').textContent(),moved);
  assert.equal(fs.statSync(moved).ino,stat.ino);
  assert.equal(fs.readFileSync(`${source}/retained`,'utf8'),'retain');
  const saved=JSON.parse(fs.readFileSync(session));
  assert.ok(!saved.pending_moves);
  assert.equal(saved.transfers.find(t=>t.id===held.id).root,target);
  assert.ok(saved.transfers.every(t=>t.paused));
  assert.deepEqual(writes,['move','cancel','recover']);
});
