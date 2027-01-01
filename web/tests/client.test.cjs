// From the repository root, after node web/build.cjs:
// PLAYWRIGHT_PATH=/path/to/playwright-core node --test web/tests/client.test.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');
const html = fs.readFileSync('build/index.html','utf8');
const origin = 'http://127.0.0.1:8000';
const token = 'ab'.repeat(32);
const viewer='ca'.repeat(32);
const hostile = '"><img id=x src=x onerror=alert(1)> & "';
function fixture(i){
  const state=['seeding','downloading','paused','checking','queued','error','complete'][i%7];
  const active=['seeding','downloading'].includes(state);
  return {
    id:(i+1).toString(16).padStart(40,'0'),name:`Lab ${i} · disk image.iso`,
    file_count:1,piece_length:1048576,requests:0,canceled:0,seed_read_bytes:0,hash_failures:0,
    tracker_success:0,tracker_failure:0,connecting:0,unchoked:0,outstanding:0,
    size:104857600,verified_bytes:state==='seeding'||state==='complete'?104857600:52428800,
    verified_pieces:state==='seeding'||state==='complete'?100:50,pieces:100,
    uploaded:123456,downloaded:100000,up_rate:active?12345:0,down_rate:state==='downloading'?1200000:0,
    state,reason:state==='error'?'Metadata unavailable':'',private_torrent:true,
    peers:active?1:0,interested:active?1:0,pending:0,read_bytes:90000,cache_hits:1,cache_misses:2,
    listen_port:6881,tracker_count:0,tracker_status:'Disabled',
    peer_list:active?[{address:'127.0.0.1:6882',direction:'inbound',interested:true,unchoked:true,pending:0,
      up_rate:12345,down_rate:0,uploaded:123456,downloaded:100000}]:[],
    files:[{path:'disk.iso',length:104857600,offset:0,padding:false}]
  };
}
const MiB=1048576;
const subset={id:'ab12'.repeat(16),selected_bytes:39.5*MiB,required_bytes:40*MiB,required_pieces:40,skipped_files:1};
function selectable(){
  return {...fixture(2),name:'Elevation survey',verified_bytes:0,verified_pieces:0,
    can_select_files:true,priority_version:'1'.repeat(16),file_count:3,files:[
      {path:'terrain.tif',length:39.5*MiB,offset:0,padding:false,priority:'normal'},
      {path:'imagery.tif',length:60.5*MiB,offset:39.5*MiB,padding:false,priority:'normal'},
      {path:'empty',length:0,offset:100*MiB,padding:false}
    ]};
}
test('TypeBT local lab',async t=>{
  const browser=await chromium.launch();
  t.after(()=>browser.close());
  async function example(name,run,{width=1280,height=800,auth=true,n=12}={}){
    await t.test(name,async t=>{
      const page=await browser.newPage({viewport:{width,height},offline:true,colorScheme:'light'});
      t.after(()=>page.close());
      page.setDefaultTimeout(4500);
      const issues=[];
      page.on('pageerror',e=>issues.push(e.message));
      page.on('console',e=>{if(e.text().includes(token)||e.text().includes('Content Security Policy'))issues.push('credential or CSP issue')});
      const api={items:Array.from({length:n},(_,i)=>fixture(i)),writes:[],seq:0,time:Date.now(),step:1000};
      await page.route('**/*',async route=>{
        const req=route.request(),url=new URL(req.url());
        const incremental=api.snapshot&&url.pathname==='/v1/snapshot'&&/^\?since=[a-f0-9]{16}$/.test(url.search);
        if(url.origin!==origin||(url.search&&!incremental&&!(api.page&&/^\?offset=\d+$/.test(url.search)&&url.pathname.endsWith('/files')))||req.url().includes(token)||req.postData()?.includes(token)){
          issues.push('unexpected destination or exposed token');return route.abort();
        }
        if(url.pathname==='/')return route.fulfill({contentType:'text/html',body:html});
        const readOnly=req.headers().authorization===`Bearer ${viewer}`;
        if(readOnly&&req.method()==='POST')issues.push('viewer attempted write');
        if(readOnly?api.revoke:req.headers().authorization!==`Bearer ${token}`){
          if(!api.reject)issues.push('missing bearer token');
          return route.fulfill({status:401,json:{ok:false,error:'Denied'}});
        }
        if(req.method()==='GET'&&url.pathname==='/v1/snapshot'){
          api.since=url.searchParams.get('since');
          if(api.offline)return route.abort();
          api.time+=api.step;
          return route.fulfill({json:{...api.swarm,paused_import:api.paused,read_only:readOnly,sequence:++api.seq,observed_ms:api.time,
            elapsed_ms:api.snapshot?.base_cursor?api.step:undefined,transfers:api.items,...api.snapshot}});
        }
        if(req.method()==='GET'&&api.page&&url.pathname.endsWith('/files'))
          return api.page(route,Number(url.searchParams.get('offset')));
        if(req.method()==='GET'&&api.history&&/^\/v1\/transfers\/(?:[a-f0-9]{40}|[a-f0-9]{64})\/history$/.test(url.pathname))
          return api.history(route,url.pathname.split('/')[3],readOnly);
        if(req.method()==='GET'&&api.location&&url.pathname.endsWith('/location')){
          if(readOnly)issues.push('viewer attempted location read');
          return api.location(route);
        }
        if(req.method()!=='POST'){issues.push('unexpected request');return route.abort()}
        api.writes.push([url.pathname,req.postDataJSON()]);
        if(url.pathname==='/v1/limits'&&api.limitWrite)return api.limitWrite(route);
        if(api.holdWrite)await api.holdWrite;
        if(url.pathname.endsWith('/priority')&&api.edit)return api.edit(route,req.postDataJSON());
        if(url.pathname.endsWith('/labels')&&api.labelWrite)return api.labelWrite(route);
        if(url.pathname.endsWith('/location')&&api.locationWrite)return api.locationWrite(route);
        if(api.error)return route.fulfill({status:400,json:{ok:false,error:api.error}});
        if(url.pathname.endsWith('/pause'))api.items[0].state='paused';
        if(url.pathname.endsWith('/resume')&&!api.delayResume)api.items[0].state='seeding';
        if(url.pathname.endsWith('/remove'))api.items.shift();
        return route.fulfill({json:{ok:true,error:''}});
      });
      await page.goto(origin+(auth?'#token='+token:''));
      assert.equal(page.url(),origin+'/');
      if(auth)await page.waitForSelector('#add:enabled');
      assert.deepEqual(issues,[]);
      await run(page,s=>page.locator(s),api);
      assert.deepEqual(issues,[]);
      assert.equal(await page.evaluate(()=>document.documentElement.outerHTML.includes(sessionStorage.getItem('typebt.token')||'unused-token')),false);
    });
  }
  const a='0'.repeat(16),b='1'.repeat(16),c='2'.repeat(16);
  // Drive the real fetch/validation/render path without waiting a second per case.
  async function tick(p,api,since,fields){
    api.snapshot=fields;
    await p.evaluate(async()=>{stopReading();await poll();stopReading()});
    assert.equal(api.since,since);
  }
  const labelled={transfer_labels:true};
  async function locationFixture(p,api,kind='file'){
    const row={...fixture(2),action_version:a,labels:[],verified_bytes:100*MiB,verified_pieces:100,
      location:{kind,status:'ready',checked_bytes:0}};
    api.items=[row];
    api.root='/data/original';
    api.reads=0;
    api.location=route=>{
      api.reads++;
      const {id,action_version:version,name,location}=row;
      const ticket=location.status==='ready'?'':c;
      const target=['moving','relinking','held'].includes(location.status)?'/data/new':'';
      return route.fulfill({json:{id,version,name,location,ticket,target,root:api.root,message:'',...api.detail}});
    };
    api.locationWrite=route=>route.fulfill({json:{ok:true,ticket:c}});
    await tick(p,api,null,{locations:true,...labelled});
    if(await p.locator('#rows button').first().isVisible())await p.locator('#rows button').first().click();
    return row;
  }
  await example('Location review: move file at 320px, fixed name, explicit consent and delayed publication',async(p,$,api)=>{
    const row=await locationFixture(p,api);
    await $('.record').first().click();
    assert.equal(api.reads,0);
    await $('#location').click();
    const root='/data/'+('archive-'.repeat(12))+'2027';
    const field=$('#location-draft textarea'),button=$('#location-editor .primary');
    await field.waitFor();
    assert.equal(await $('#current-path').textContent(),api.root+'/'+row.name);
    assert.equal(await $('#location-draft select').inputValue(),'relink');
    await $('#location-draft select').selectOption('move');
    for(const bad of [root+' ','relative',root+'\nextra','/','/a/','/a//b','/a/.','/../b','/a/../b','/a\tbc','/a\ufeffb','/a\u202eb','/'+'é'.repeat(2040)]){
      await field.fill(bad);await button.click();
      assert.equal(await field.inputValue(),bad);
      assert.ok(await $('#location-editor [role=alert]').isVisible());
    }
    const limit='/é'+'x'.repeat(4095-Buffer.byteLength('/é/'+row.name));
    await field.fill(limit+'x');await button.click();
    assert.ok(await $('#location-editor [role=alert]').isVisible());
    await field.fill(limit);await button.click();
    assert.equal(Buffer.byteLength(await $('#proposed-path').textContent()),4095);
    await $('#location-back').click();
    await field.fill(root);await button.click();
    assert.equal(await $('#proposed-path').textContent(),root+'/'+row.name);
    assert.ok(await button.isDisabled());
    await $('#location-editor input').check();
    await $('#location-back').click();
    await button.click();
    assert.ok(await button.isDisabled());
    assert.equal(api.writes.length,0);
    assert.equal(await $('#dialog').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    if(process.env.REVIEW)await p.screenshot({path:'build/web-review/location-move.png'});
    await $('#location-editor input').check();
    await button.click();
    await $('#location-editor [role=status]').filter({hasText:'Accepted'}).waitFor();
    assert.deepEqual(api.writes,[[`/v1/transfers/${row.id}/location`,{operation:'move',root,version:a}]]);
    assert.ok(await $('#act').isDisabled());
    assert.ok(await button.isHidden());
    await p.keyboard.press('Escape');
    await $('#location').click();
    await $('#location-editor [role=status]').filter({hasText:'Accepted'}).waitFor();
    api.detail={message:'File moved. Resume to verify and share it.'};
    api.root=root;row.action_version=b;row.location.status='moved';
    await tick(p,api,null,api.snapshot);
    await $('#location-editor [role=status]').filter({hasText:'File moved'}).waitFor();
    assert.equal(await $('#current-path').textContent(),root+'/'+row.name);
    assert.ok(await $('#location-effect').isHidden());
    await $('#location-change').click();
    assert.ok(await $('#location-message').isHidden());
    assert.ok(!(await $('#location-editor').innerText()).includes('File moved'));
    assert.match(await $('#location-effect').innerText(),/won’t move, copy or delete/);
    await p.keyboard.press('Escape');
    await $('#location-editor').waitFor({state:'detached'});
    assert.ok(!(await p.content()).includes(root));
  },{width:320,height:680});
  await example('Relink folder: conflict with unchanged version, progress, locked controls and cancellation',async(p,$,api)=>{
    const row=await locationFixture(p,api,'folder');
    const button=$('#location-editor .primary');
    for(const conflict of [true,false]){
      await $('#location').click();
      await $('#location-draft textarea').fill('/data/new');
      assert.equal(await $('#location-editor option').count(),1);
      await button.click();
      assert.equal(await button.innerText(),'Relink');
      if(process.env.REVIEW)await $('#dialog').screenshot({path:'build/web-review/location-relink.png'});
      api.locationWrite=route=>conflict?route.fulfill({status:409,body:'/private/path'}):route.fulfill({json:{ok:true,ticket:c}});
      await button.click();
      if(conflict){
        await $('#location-editor [role=alert]').filter({hasText:'conflict'}).waitFor();
        await p.keyboard.press('Escape');
      }
    }
    await $('#location-editor [role=status]').filter({hasText:'Accepted'}).waitFor();
    row.action_version=b;row.location.status='relinking';row.location.checked_bytes=32*MiB;
    await tick(p,api,null,api.snapshot);
    await button.filter({hasText:'Cancel check'}).waitFor();
    assert.match(await $('#location-editor').innerText(),/32.0 MiB of 100 MiB/);
    if(process.env.REVIEW)await $('#dialog').screenshot({path:'build/web-review/location-progress.png'});
    await p.keyboard.press('Escape');
    assert.ok(await $('#act').isDisabled());
    assert.equal(await $('#edit-labels').getAttribute('aria-disabled'),'true');
    await $('#more').click();
    assert.ok(await $('#remove').isDisabled()&&await $('#recheck').isDisabled());
    await p.keyboard.press('Escape');
    await $('#location').click();
    await button.filter({hasText:'Cancel check'}).click();
    await $('#location-editor [role=status]').filter({hasText:'Accepted'}).waitFor();
    assert.deepEqual(api.writes.at(-1)[1],{operation:'cancel',root:'',version:row.action_version});
    row.location.status='cancelled';row.action_version='3'.repeat(16);
    api.detail={message:hostile};
    await tick(p,api,null,api.snapshot);
    await $('#location-message').filter({hasText:hostile}).waitFor();
    assert.equal(await $('#x').count(),0);
    await $('#location-change').click();
    assert.ok(await $('#location-message').isHidden());
    assert.ok(!(await $('#location-editor').innerText()).includes('cancelled'));
    await p.keyboard.press('Escape');
    assert.match(await $('.location-line').innerText(),/cancelled/);
    assert.ok(await $('#act').isEnabled());
    row.location.status='held';
    await tick(p,api,null,api.snapshot);
    assert.ok(await $('#location').isDisabled());
  });
  await example('Location recovery observes the final file at the destination without a second move',async(p,$,api)=>{
    const row=await locationFixture(p,api);
    row.location.status='held';row.action_version=b;
    await tick(p,api,null,api.snapshot);
    assert.ok(await $('#act').isDisabled());
    await $('#location').click();
    await $('#location-editor .primary').filter({hasText:'Check again'}).click();
    await $('#location-editor [role=status]').filter({hasText:'Accepted'}).waitFor();
    assert.deepEqual(api.writes.at(-1)[1],{operation:'recover',root:'',version:row.action_version});
    api.root='/data/new';row.location.status='moved';row.action_version='3'.repeat(16);
    await tick(p,api,null,api.snapshot);
    await $('#location-editor [role=status]').filter({hasText:'File moved'}).waitFor();
    assert.equal(await $('#current-path').textContent(),api.root+'/'+row.name);
    assert.equal(api.writes.length,1);
  });
  await example('Location recovery keeps the resolved path visible during an independent listener error',async(p,$,api)=>{
    const row=await locationFixture(p,api);
    row.state='error';row.location.status='held';row.action_version=b;
    for(const status of ['cancelled','moved']){
      const original=api.root;
      await tick(p,api,null,api.snapshot);
      await $('#location').click();
      await $('#location-editor .primary').filter({hasText:'Check again'}).click();
      await $('#location-editor [role=status]').filter({hasText:'Accepted'}).waitFor();
      api.root=status==='moved'?'/data/new':original;
      api.detail={message:'Resolve the listener conflict before resuming.'};
      row.location.status=status;row.action_version='4'.repeat(16);
      await tick(p,api,null,api.snapshot);
      await $('#location-message').filter({hasText:'listener conflict'}).waitFor();
      assert.equal(await $('#current-path').textContent(),api.root+'/'+row.name);
      for(const field of ['#location-change','#location-draft','#location-editor .primary'])
        assert.ok(await $(field).isHidden());
      await p.keyboard.press('Escape');
      row.location.status='held';row.action_version=b;api.detail={};
    }
    assert.deepEqual(api.writes.map(([,body])=>body.operation),['recover','recover']);
  });
  await example('Location moving and held show both full paths at 320px even after rename',async(p,$,api)=>{
    const row=await locationFixture(p,api);
    api.root='/data/old/'+('archive-'.repeat(7))+'2025';
    api.detail={target:'/data/new/'+('transfer-'.repeat(7))+'2027'};
    row.location.status='moving';
    await tick(p,api,null,api.snapshot);
    await $('.record').first().click();
    await $('#location').click();
    for(const held of [false,true]){
      if(held){
        row.location.status='held';row.action_version=b;row.state='error';
        await tick(p,api,null,api.snapshot);
      }
      await $('#location-editor .primary').filter({hasText:held?'Check again':'Cancel check'}).waitFor();
      const text=await $('#location-editor').innerText();
      assert.match(text,/Original path/);assert.match(text,/Destination path/);
      assert.match(text,held?/may already have moved/:/rename the original/);
      assert.equal(await $('#current-path').textContent(),api.root+'/'+row.name);
      assert.equal(await $('#location-target').textContent(),api.detail.target+'/'+row.name);
      assert.equal(await $('#dialog').evaluate(el=>el.scrollWidth-el.clientWidth),0);
      if(process.env.REVIEW)await p.screenshot({path:`build/web-review/location-${held?'held':'moving'}.png`});
    }
  },{width:320,height:680});
  await example('Location stale draft remains read-only until dismissal or loss of authenticated observations',async(p,$,api)=>{
    const row=await locationFixture(p,api);
    const full={...api.snapshot,cursor:a,transfer_count:1,paused_import:true};
    await $('#location').click();
    await $('#location-draft textarea').fill('/private/draft');
    row.action_version=b;
    await tick(p,api,null,full);
    assert.ok(await $('#location-stale').isVisible());
    assert.match(await $('#location-stale').innerText(),/private\/draft/);
    assert.ok(!(await p.content()).includes(api.root));
    await p.evaluate(()=>$('#location-editor').requestSubmit());
    assert.deepEqual(api.writes,[]);
    await tick(p,api,a,{...full,read_only:true,base_cursor:a,cursor:b});
    assert.equal(await $('#location-editor').count(),0);
    assert.ok(!(await p.content()).includes('/private/draft'));
    await tick(p,api,null,{locations:true,...labelled});
    await $('#location').click();
    await $('#location-draft textarea').fill('/private/second');
    api.offline=true;
    await tick(p,api,null,api.snapshot);
    assert.equal(await $('#location-editor').count(),0);
    assert.ok(!(await p.content()).includes(api.root));
    api.offline=false;
    await tick(p,api,null,api.snapshot);
    let release;
    const read=api.location;
    api.location=route=>new Promise(resolve=>{release=async()=>resolve(await read(route))});
    const waiting=p.waitForRequest(r=>r.url().endsWith('/location'));
    await $('#location').click();await waiting;
    await tick(p,api,null,{...api.snapshot,transfers:[{...row,location:null}]});
    await release();
    await tick(p,api,null,{locations:true,...labelled});
    assert.equal(await $('#location-editor').count(),0);
    assert.ok(!(await p.content()).includes(api.root));
  });
  await example('Location conflict code, replacement ticket and inconsistent result do not claim success',async(p,$,api)=>{
    const row=await locationFixture(p,api);
    const button=$('#location-editor .primary');
    for(const result of ['busy','ticket','kind','root']){
      api.locationWrite=route=>result==='busy'?
        route.fulfill({status:409,json:{ok:false,code:'location_busy',error:'/secret/error'}}):
        route.fulfill({json:{ok:true,ticket:c}});
      await $('#location').click();
      await $('#location-draft textarea').fill('/data/new');
      await button.click();await button.click();
      if(result==='busy'){
        await $('#location-editor [role=alert]').filter({hasText:'Another location change'}).waitFor();
        assert.ok(!(await p.content()).includes('/secret/error'));
        assert.ok(await $('#location-stale').isVisible());
      }else{
        await $('#location-editor [role=status]').filter({hasText:'Accepted'}).waitFor();
        if(result==='ticket')await p.keyboard.press('Escape');
        api.detail={root:result==='root'?'/data/unrelated':'/data/new',ticket:result==='ticket'?a:c};
        row.action_version=b;row.location.status=result==='kind'?'moved':'relinked';
        await tick(p,api,null,api.snapshot);
        if(result==='ticket')await $('#location').click();
        await $('#location-editor [role=alert]').filter({hasText:'different operation'}).waitFor();
        assert.ok(await button.isHidden());
        assert.ok(!(await $('#location-editor').innerText()).includes('Data verified'));
      }
      await p.keyboard.press('Escape');
      row.action_version=a;row.location.status='ready';api.detail={};
      await tick(p,api,null,api.snapshot);
    }
  });
  await example('Location detail ahead of a busy delta waits for the matching terminal snapshot',async(p,$,api)=>{
    const row=await locationFixture(p,api);
    row.location.status='relinking';row.action_version=b;
    const full={...api.snapshot,cursor:a,transfer_count:1,paused_import:true};
    await tick(p,api,null,full);
    api.detail={version:c,root:'/data/latest',location:{...row.location,status:'relinked'},target:''};
    await $('#location').click();
    await $('#location-editor [role=status]').filter({hasText:'Waiting for an updated snapshot'}).waitFor();
    assert.ok(!(await p.content()).includes(api.detail.root));
    assert.ok(await $('#location-editor .primary').isHidden());
    row.action_version=c;
    row.location.status='relinked';
    await tick(p,api,a,{...full,cursor:b,base_cursor:a});
    await $('#location-editor [role=status]').filter({hasText:'Data verified and relinked'}).waitFor();
    assert.equal(await $('#current-path').textContent(),api.detail.root+'/'+row.name);
    assert.deepEqual(api.writes,[]);
  });
  await example('Location stale draft, malformed detail, atomic delta and credential change',async(p,$,api)=>{
    assert.equal(await $('#location').count(),0);
    const row=await locationFixture(p,api);
    api.detail={ticket:'bad'};
    await $('#location').click();
    await $('#location-editor [role=alert]').filter({hasText:'unavailable'}).waitFor();
    assert.ok(!(await p.content()).includes(api.root));
    await p.keyboard.press('Escape');
    api.detail={};
    await $('#location').click();
    await $('#location-draft textarea').fill('/new');
    await $('#location-editor .primary').click();
    row.action_version=b;
    const full={...api.snapshot,cursor:a,transfer_count:1,paused_import:true};
    await tick(p,api,null,full);
    assert.ok(await $('#location-editor .primary').isHidden());
    assert.equal(await $('#location-stale code').textContent(),'/new/'+row.name);
    await p.keyboard.press('Escape');
    await tick(p,api,a,{...full,base_cursor:a,cursor:b,transfers:[{...row,location:{...row.location,checked_bytes:-1}}]});
    assert.ok(await $('#location').isDisabled());
    await tick(p,api,null,{locations:true,...labelled});
    let release;
    const read=api.location;
    api.location=route=>new Promise(resolve=>{release=async()=>resolve(await read(route))});
    const waiting=p.waitForRequest(r=>r.url().endsWith('/location'));
    await $('#location').click();await waiting;
    await p.evaluate(v=>{location.hash='token='+v},viewer);
    await $('#viewer').waitFor();
    await release();
    assert.equal(await $('#location').count(),0);
    assert.ok(!(await p.content()).includes(api.root));
    assert.deepEqual(api.writes,[]);
  });

  await example('labels validate capabilities, Unicode and delta rows atomically; legacy search remains literal',async(p,$,api)=>{
    const row=api.items[0];
    row.name='label:home';
    await tick(p,api,null,{});
    await $('#q').fill('label:home');
    assert.equal(await $('#matches').innerText(),'1');
    assert.equal(await $('.labels').count(),0);
    await $('#q').fill('');
    const good={...row,action_version:a,labels:['日本語','😎'.repeat(12),'A','a']};
    const full={...labelled,cursor:a,transfer_count:1,paused_import:true,transfers:[good]};
    const delta={...full,base_cursor:a,cursor:b};
    for(const invalid of [
      {transfer_labels:undefined},{transfer_labels:false},{transfer_labels:'true'},
      {transfers:[row]},{transfers:[{...good,action_version:undefined}]},
      ...[null,'x',[0],[''],['a','a'],['a,b'],['😎'.repeat(13)],['\u2000x'],['x\u00a0'],['\ud800'],
        ...['\x00','\x1f','\x7f','\x9f','\u061c','\u200e','\u200f','\u2028','\u202e','\u2066','\u2069','\ufeff']
          .map(c=>['x'+c+'y'])].map(labels=>({transfers:[{...good,labels}]}))
    ]){
      await tick(p,api,null,full);
      await tick(p,api,a,{...delta,...invalid});
      assert.ok(await $('#add').isDisabled());
      assert.equal(await $('.labels bdi').first().innerText(),'日本語');
    }
    await tick(p,api,null,{transfers:[good]});
    assert.ok(await $('#add').isDisabled());
    await tick(p,api,null,{});
    assert.equal(await $('.labels').count(),0);
    assert.ok(await $('#add').isEnabled());
  },{n:1});
  await example('label search preserves exact case, unlabelled, sort, scroll, focus and viewer access',async(p,$,api)=>{
    api.items.forEach((row,i)=>Object.assign(row,{action_version:a,labels:i%2?['Work notes']:['work']}));
    api.items[0].labels=[];
    await tick(p,api,null,labelled);
    await $('[data-sort=title]').click();
    for(const [text,total] of [['  label:  Work notes ',50],['label:WORK',0],['label: work',49],
      ['LABEL:work',0],['label: ',1],['NoTe',50],['Lab 0',1],['OrK',99]]){
      await $('#q').fill(text);
      assert.equal(await $('#matches').innerText(),String(total));
    }
    await p.evaluate(()=>{port.scrollTop=42*50;renderWindow(true);choose(data[54].id)});
    const before=await p.evaluate(()=>[selected,port.scrollTop,document.activeElement.title]);
    const full={...labelled,cursor:a,paused_import:true,transfer_count:100};
    await tick(p,api,null,full);
    await p.evaluate(()=>window.previousWindow=lastWindow);
    const changed={...api.items[54],labels:['Workshop'],action_version:b};
    await tick(p,api,a,{...full,cursor:b,base_cursor:a,transfers:[changed]});
    assert.equal(await p.evaluate(()=>lastWindow===window.previousWindow),true);
    assert.deepEqual(await p.evaluate(()=>[selected,port.scrollTop,document.activeElement.title]),before);
    assert.equal(await $('.labels bdi').innerText(),'Workshop');
    await $('#edit-labels').click();
    api.snapshot=labelled;
    await p.evaluate(hash=>location.hash=hash,'token='+viewer);
    await $('#viewer').waitFor();
    assert.equal(await $('#label-editor').count(),0);
    await $('#q').fill('label:Work notes');
    assert.equal(await $('#matches').innerText(),'50');
    assert.equal(await $('.labels bdi').innerText(),'Work notes');
    assert.equal(await $('#edit-labels').count(),0);
    assert.deepEqual(api.writes,[]);
  },{n:100});
  for(const width of [320,1280])await example(`labels editor: keyboard, layout and clear at ${width}`,async(p,$,api)=>{
    const row=api.items[0],small=width===320;
    const target=small?'.record':'#rows tr';
    const height=async()=>(await $(target).first().boundingBox()).height;
    const before=await height();
    Object.assign(row,{action_version:a,labels:['Research','À vérifier','2026 archive']});
    await tick(p,api,null,labelled);
    assert.equal(await height(),before);
    if(small)await $('.record').first().press('Enter');
    const edit=$('#edit-labels'),field=$('#label-editor textarea');
    const capture=async name=>{
      assert.equal(await p.evaluate(()=>[document.documentElement,$('#panel'),dialog].every(e=>e.scrollWidth<=e.clientWidth)),true);
      if(process.env.REVIEW)await p.screenshot({path:`build/web-review/labels-${name}-${width}.png`});
    };
    assert.equal(await $('.labels>span').evaluate(e=>e.clientHeight<=parseFloat(getComputedStyle(e).lineHeight)+1),true);
    await capture('activity');
    await edit.press('Enter');
    assert.equal(await field.evaluate(e=>e===document.activeElement),true);
    assert.equal(await field.inputValue(),row.labels.join(', '));
    await capture('edit');
    await field.press('Escape');
    assert.equal(await edit.evaluate(e=>e===document.activeElement),true);
    await edit.press('Enter');
    await field.press('Enter');
    assert.deepEqual(api.writes,[]);
    await edit.press('Enter');
    for(const value of ['a,,b','x, x','x,'.repeat(8)+'z','🤔'.repeat(13),'a\nb','x\u2067',' x','x\u2000']){
      await field.fill(value);
      await field.press('Enter');
      assert.ok(await $('#label-editor [role=alert]').innerText());
    }
    assert.deepEqual(api.writes,[]);
    const labels=[hostile,'X','x','é'.repeat(24),'Z'.repeat(48)];
    await field.fill(labels.join(', '));
    await field.press('Enter');
    await $('#notice').getByText(/Labels saved/).waitFor();
    await $('#add:enabled').waitFor({state:'attached'});
    assert.deepEqual(api.writes,[[`/v1/transfers/${row.id}/labels`,{labels,version:a}]]);
    assert.deepEqual(await $('.labels bdi').allTextContents(),row.labels);
    assert.equal(await edit.getAttribute('aria-disabled'),'true');
    assert.ok(await $('#act').isDisabled());
    Object.assign(row,{labels,action_version:b});
    await tick(p,api,null,labelled);
    assert.ok(await $('#act').isEnabled());
    assert.deepEqual(await $('.labels bdi').allTextContents(),labels);
    assert.equal(await $('#x').count(),0);
    await capture('long');
    await edit.press('Enter');
    await field.fill('');
    await $('#label-editor [data-write]').click();
    await $('#notice').getByText(/Labels cleared/).waitFor();
    assert.deepEqual(api.writes[1],[`/v1/transfers/${row.id}/labels`,{labels:[],version:b}]);
    await $('#add:enabled').waitFor({state:'attached'});
    Object.assign(row,{labels:[],action_version:c});
    await tick(p,api,null,labelled);
    assert.equal(await $('.labels em').innerText(),'No labels');
    assert.equal(await $('.labels bdi').count(),0);
    await capture('empty');
  },{width,height:width===320?640:800,n:1});
  await example('label removal from exact results keeps search and restores keyboard focus',async(p,$,api)=>{
    for(const row of api.items)Object.assign(row,{action_version:a,labels:['Work']});
    await tick(p,api,null,labelled);
    await $('#q').fill('label:Work');
    await $('#edit-labels').press('Enter');
    api.labelWrite=route=>{
      Object.assign(api.items[0],{action_version:b,labels:[]});
      return route.fulfill({json:{ok:true}});
    };
    await $('#label-editor textarea').fill('');
    await $('#label-editor textarea').press('Enter');
    await $('#inspector').waitFor({state:'hidden'});
    assert.equal(await $('#q').inputValue(),'label:Work');
    assert.equal(await $('#matches').innerText(),'1');
    assert.equal(await p.evaluate(()=>document.activeElement.closest('[data-row]')?.dataset.row),api.items[1].id);
    assert.deepEqual(api.writes,[[`/v1/transfers/${api.items[0].id}/labels`,{version:a,labels:[]}]]);
  },{n:2});
  await example('label draft survives failures; stale retries and replacement selections are blocked',async(p,$,api)=>{
    const row=api.items[0];
    Object.assign(row,{action_version:a,labels:['Old']});
    Object.assign(api.items[1],{action_version:a,labels:['Other']});
    await tick(p,api,null,labelled);
    const edit=$('#edit-labels'),field=$('#label-editor textarea'),save=$('#label-editor [data-write]');
    await edit.click();
    await field.fill('Keep me');
    api.offline=true;
    await tick(p,api,null,labelled);
    assert.ok(await save.isDisabled());
    assert.equal(await field.inputValue(),'Keep me');
    api.offline=false;
    await tick(p,api,null,labelled);
    api.error='Try later';
    await save.click();
    await $('#label-editor [role=alert]').getByText('Try later').waitFor();
    await $('#label-editor [data-write]:enabled').waitFor();
    assert.equal(await field.inputValue(),'Keep me');
    assert.ok(await field.evaluate(e=>e===document.activeElement));
    api.error=null;
    api.labelWrite=route=>route.fulfill({status:409,body:''});
    await field.press('Enter');
    await $('#label-editor [role=alert]').getByText(/not saved/).waitFor();
    await $('#add:enabled').waitFor();
    await field.press('Enter');
    assert.ok(await save.isDisabled());
    assert.equal(await field.inputValue(),'Keep me');
    await field.press('Escape');
    assert.equal(await edit.getAttribute('aria-disabled'),'true');
    assert.ok(await $('#act').isDisabled());
    row.action_version=b;
    await tick(p,api,null,labelled);
    assert.ok(await $('#act').isEnabled());
    await edit.click();
    row.action_version=c;
    await tick(p,api,null,labelled);
    assert.ok(await save.isDisabled());
    await field.press('Escape');
    await edit.click();
    api.items.shift();
    await tick(p,api,null,labelled);
    assert.ok(await save.isDisabled());
    await field.press('Enter');
    await field.press('Escape');
    assert.ok(await $('#inspector').isHidden());
    await $('#rows button').first().press('Enter');
    assert.equal(await $('.labels bdi').innerText(),'Other');
    assert.equal(api.writes.length,2);
  },{n:2});
  await example('label separators, literal empty hints, Unicode search and a 202 keep the full draft',async(p,$,api)=>{
    const row=api.items[0];
    Object.assign(row,{action_version:a,labels:['None','No labels','Été à Tokyo']});
    await tick(p,api,null,labelled);
    for(const text of ['label:None','label:No labels','TÉ À tO']){
      await $('#q').fill(text);
      assert.equal(await $('#matches').innerText(),'1');
      assert.deepEqual(await $('.labels bdi').allTextContents(),row.labels);
      assert.equal(await $('.labels em').count(),0);
    }
    await $('#q').fill('label:');
    assert.equal(await $('#matches').innerText(),'0');
    await $('#q').fill('');
    await $('#edit-labels').click();
    const field=$('#label-editor textarea');
    const labels=Array.from({length:8},(_,i)=>'é'.repeat(23)+'0'+i);
    const limit=labels.join(', ');
    assert.equal(Buffer.byteLength(limit),398);
    for(const invalid of [' left , right','left , right ','left\u00a0, right','left ,\u2000right',limit.replace(', ',' , ')]){
      await field.fill(invalid);
      await field.press('Enter');
      assert.ok(await $('#label-editor [role=alert]').innerText());
    }
    assert.deepEqual(api.writes,[]);
    api.labelWrite=route=>route.fulfill({status:202,json:{ok:true}});
    for(const [text,expected] of [['one , two,three ,four',['one','two','three','four']],[limit,labels]]){
      await field.fill(text);
      await field.press('Enter');
      await $('#label-editor [role=alert]').getByText(/No confirmation/).waitFor();
      await $('#label-editor [data-write]:enabled').waitFor();
      assert.equal(await field.inputValue(),text);
      assert.ok(await field.evaluate(e=>document.activeElement===e));
      assert.ok(await $('#notice').isHidden());
      assert.deepEqual(await $('.labels bdi').allTextContents(),row.labels);
      assert.deepEqual(api.writes.at(-1),[`/v1/transfers/${row.id}/labels`,{version:a,labels:expected}]);
    }
    assert.equal(api.writes.length,2);
  },{n:1});
  await example('label draft stays stale through A → B → A and recovers focus when a filter loses its last match',async(p,$,api)=>{
    const row=api.items[0];
    Object.assign(row,{action_version:a,labels:['Keep']});
    await tick(p,api,null,labelled);
    await $('#q').fill('label:Keep');
    const edit=$('#edit-labels'),field=$('#label-editor textarea'),save=$('#label-editor [data-write]');
    await edit.click();
    await field.fill('Draft');
    for(const version of [b,a]){
      row.action_version=version;
      await tick(p,api,null,labelled);
      assert.ok(await save.isDisabled());
      assert.equal(await field.inputValue(),'Draft');
      await field.press('Enter');
    }
    await field.press('Escape');
    await edit.click();
    await field.fill('Another draft');
    Object.assign(row,{action_version:c,labels:[]});
    await tick(p,api,null,labelled);
    assert.ok(await save.isDisabled());
    assert.equal(await field.inputValue(),'Another draft');
    await field.press('Escape');
    await $('#clear:focus').waitFor();
    assert.equal(await $('#q').inputValue(),'label:Keep');
    await p.keyboard.press('Enter');
    await $('#rows button:focus').waitFor();
    assert.deepEqual(api.writes,[]);
  },{n:1});
  await example('10k transfers with eight 48-byte labels: search, idle, filtered scroll and edit delta',async(p)=>{
    const result=await p.evaluate(row=>{
      stopReading();
      const key=i=>i.toString(16).padStart(16,'0');
      const transfers=Array.from({length:10000},(_,i)=>({
        ...row,id:(i+1).toString(16).padStart(40,'0'),name:`Image ${i}`,action_version:key(0),
        labels:Array.from({length:8},(_,j)=>{
          const suffix=j<7?'Index':i%2?'Archive':'Current';
          return `É${i}-${j}`.padEnd(47-suffix.length,'x')+suffix;
        })
      }));
      const full={read_only:false,paused_import:true,transfer_labels:true,transfer_count:transfers.length};
      const times={};
      // Browser CPU plus synchronous layout; exclude fixture generation, wire and paint.
      function measure(name,fn){
        const start=performance.now();
        fn();
        void document.body.offsetHeight;
        (times[name]??=[]).push(Math.round((performance.now()-start)*10)/10);
      }
      measure('full',()=>{
        accept({...full,sequence:1,observed_ms:1000,cursor:key(1),transfers},null);
        render();
      });
      const search=value=>{
        $('#q').value=value;
        $('#q').dispatchEvent(new Event('input'));
        return shown.length;
      };
      const counts=[];
      for(let i=0;i<5;i++){
        measure('miss',()=>counts.push(search('missing')));
        measure('last',()=>counts.push(search('ARCHIVE')));
      }
      const delta=rows=>{
        accept({...full,sequence:sequence+1,observed_ms:observed+1000,base_cursor:cursor,
          cursor:key(sequence+1),elapsed_ms:1000,transfers:rows},cursor);
        render();
      };
      // A miss hides the inspector; settle the restored viewport before polling.
      renderWindow(true);
      const initial=lastWindow;
      for(let i=0;i<5;i++)measure('idle',()=>delta([]));
      const idleStable=initial===lastWindow;
      for(let i=1;i<=5;i++)measure('scroll',()=>{
        port.scrollTop=800*i*rowHeight();
        renderWindow();
      });
      const target=shown[4001];
      choose(target.id);
      const top=port.scrollTop;
      renderWindow(true);
      const before=lastWindow;
      const labels=target.labels.slice();
      labels[0]='Revised'.padEnd(48,'x');
      measure('edit',()=>delta([{...target,labels,action_version:key(1)}]));
      return {counts,times,idleStable,editStable:lastWindow===before,top,after:port.scrollTop,
        rows:$$('#rows [data-row]').length,selected,focus:document.activeElement.closest('[data-row]')?.dataset.row,
        label:$('.labels bdi').textContent,bytes:data[0].labels.map(s=>utf8.encode(s).length)};
    },fixture(2));
    console.log('10k labels, ms:',JSON.stringify(result.times));
    assert.deepEqual(result.bytes,Array(8).fill(48));
    assert.deepEqual(result.counts,Array(5).fill([0,5000]).flat());
    assert.ok(result.idleStable);
    assert.ok(result.editStable);
    assert.ok(result.top>160000&&result.top===result.after);
    assert.ok(result.rows>0&&result.rows<60);
    assert.equal(result.selected,(8004).toString(16).padStart(40,'0'));
    assert.equal(result.focus,result.selected);
    assert.equal(result.label,'Revised'.padEnd(48,'x'));
  },{n:0});
  const caps={upload_kib_s:64,download_kib_s:4096,version:'0123456789abcdef'};
  const point=(age_ms,values={})=>({age_ms,elapsed_ms:1000,peers:0,interested:0,unchoked:0,
    requests:0,uploaded:0,downloaded:0,up_rate:0,down_rate:0,pending:0,pending_bytes:0,
    reads:0,unread_bytes:0,upload_limited:false,interface_held:false,...values});
  const log=(t,samples)=>({id:t.id,action_version:t.action_version,observed_ms:Date.now(),samples});
  await example('daemon history uses earlier demand, queue evidence, measured zero and gaps',async(p,$,api)=>{
    const row=api.items[0];
    Object.assign(row,{action_version:a,up_rate:0,heading:'Upload limit',inspect:'peers',
      reason:'Waiting for upload credit before serving the next request.',upload_limited:true});
    const full={cursor:a,transfer_count:1,paused_import:true,activity_history:true,limits:caps};
    const points=[point(59999,{elapsed_ms:55}),point(5025,{interface_held:true}),point(2050,{elapsed_ms:2975,
      peers:4,interested:1,unchoked:1,requests:12,uploaded:30464,up_rate:10240,reads:2,unread_bytes:16384}),
      point(1025),point(25,{peers:1,interested:1,unchoked:1,pending:2,pending_bytes:32768,upload_limited:true})];
    const calls=[];
    api.history=(route,id,viewer)=>{
      calls.push([id,viewer]);
      return route.fulfill({json:log(row,points)});
    };
    await tick(p,api,null,full);
    await $('#age').getByText('5 samples').waitFor();
    assert.deepEqual(calls,[[row.id,false]]);
    assert.equal(await p.evaluate(()=>traces.size),0);
    assert.equal(await $('.track.requests rect').count(),5);
    assert.equal(await $('.track.requests rect.zero').count(),4);
    assert.equal(await $('.track.want rect').nth(2).getAttribute('height'),'6');
    assert.equal(await $('[data-read=requests]').innerText(),'0');
    assert.match(await $('#sample-note').innerText(),/^25 ms ago · 1,000 ms interval .*32\.0 KiB queued · Upload limited/);
    await $('#scrub').fill('57');
    assert.equal(await $('[data-read=up]').innerText(),'10.0 KiB/s');
    assert.equal(await $('[data-read=requests]').innerText(),'12');
    assert.match(await $('#scrub').getAttribute('aria-valuetext'),/2,050 ms ago, 4 connected, 1 interested, 12 new upload requests/);
    assert.match(await $('#sample-note').innerText(),/2,975 ms interval · 1 unchoked · 0 B queued · 2 reads \(16.0 KiB left\)/);
    await $('#scrub').press('ArrowLeft');
    assert.equal(await $('[data-read=up]').innerText(),'—');
    assert.match(await $('#sample-note').innerText(),/No sample/);
    await $('#scrub').fill('54');
    assert.match(await $('#sample-note').innerText(),/Interface held/);
    await $('#scrub').press('Home');
    assert.match(await $('#sample-note').innerText(),/55 ms interval/);
    await $('#scrub').press('End');
    points.push(point(0)); // invalid: 25 ms between samples
    await tick(p,api,a,{...full,cursor:b,base_cursor:a,transfers:[]});
    await $('#sample-note').getByText(/Stale/).waitFor();
    assert.ok(await $('#act').isEnabled());
    assert.equal(await $('#age').textContent(),'5 samples');
    points.splice(0,points.length);
    await tick(p,api,b,{...full,cursor:c,base_cursor:b,transfers:[]});
    await $('#sample-note').getByText(/No samples in the last minute/).waitFor();
    assert.equal(await $('[data-read=requests]').innerText(),'—');
    assert.equal(await p.evaluate(()=>document.activeElement.id),'scrub');
    await $('#tab1').click();
    await tick(p,api,c,{...full,cursor:a,base_cursor:c,transfers:[]});
    assert.equal(calls.length,3);
    await $('#collapse').click();
    await tick(p,api,a,{...full,cursor:b,base_cursor:a,transfers:[]});
    assert.equal(calls.length,3);
  },{n:1});
  await example('daemon history rejects stale selections, actions and credentials',async(p,$,api)=>{
    const [first,second]=api.items;
    first.action_version=a;
    second.action_version=b;
    second.id='f'.repeat(64);
    const full={cursor:a,transfer_count:2,paused_import:true,activity_history:true};
    const delayed=[];
    const calls=[];
    api.history=(route,id,viewer)=>{
      calls.push([id,viewer]);
      if(!viewer&&calls.length<=3)return new Promise(done=>delayed.push(async()=>{
        await route.fulfill({status:401,json:{ok:false,error:'Denied'}}).catch(()=>{});
        done();
      }));
      const current=id===first.id?first:second;
      return route.fulfill({json:log(current,[point(1,{requests:viewer?12:5})])});
    };
    await tick(p,api,null,full);
    await p.waitForFunction(()=>activityPage?.controller);
    await $('#rows button').nth(1).click();
    await p.waitForFunction(id=>activityPage?.controller&&activityPage.id===id,second.id);
    second.action_version=c;
    await tick(p,api,a,{...full,cursor:b,base_cursor:a,transfers:[second]});
    await p.waitForFunction(version=>activityPage?.controller&&activityPage.version===version,c);
    api.snapshot=full;
    await p.evaluate(hash=>location.hash=hash,'token='+viewer);
    await $('#viewer').waitFor();
    await $('[data-read=requests]').getByText('12').waitFor();
    await p.evaluate(()=>stopReading());
    assert.equal(delayed.length,3);
    for(const release of delayed)await release();
    assert.deepEqual(calls,[[first.id,false],[second.id,false],[second.id,false],[first.id,true]]);
    assert.equal(await $('[data-read=requests]').innerText(),'12');
    assert.equal(await $('#name').textContent(),first.name);
    assert.ok(await $('#viewer').isVisible());
    assert.ok(await $('#act').isDisabled());
  },{n:2});
  await example('history failures are local and recovery requires another snapshot',async(p,$,api)=>{
    const row=api.items[0];
    row.action_version=a;
    const full={activity_history:true};
    let response={...log(row,[point(3)]),id:fixture(1).id};
    let reads=0;
    api.history=route=>{reads++;return response?route.fulfill({json:response}):route.abort()};
    await tick(p,api,null,full);
    await $('#sample-note').getByText(/unavailable/).waitFor();
    for(const bad of [{action_version:b},{samples:[point(60000)]},{samples:[point(55,{elapsed_ms:0})]},
      {samples:[point(600,{peers:1,interested:2})]},{samples:[point(0,{unchoked:1})]},
      {samples:[point(100,{reads:-1})]},{samples:[point(1,{upload_limited:1})]},
      {samples:[point(0),point(1500)]},{samples:[point(2050),point(1000,{elapsed_ms:1100})]},
      {samples:[point(2050),point(1000,{elapsed_ms:999})]},
      {samples:[point(0,{up_rate:50})]},{samples:[point(0,{downloaded:100})]},
      {samples:[point(58,{pending_bytes:'0'})]},{samples:[point(10,{up_rate:undefined})]},
      {observed_ms:-1},{samples:Array(61).fill(point(0))},null]){
      response=bad&&{...log(row,[point(0)]),...bad};
      const before=reads;
      await tick(p,api,null,full);
      await p.waitForFunction(()=>!activityPage?.controller);
      assert.equal(reads,before+1);
      assert.ok(await $('#act').isEnabled());
      assert.equal(await $('.track.requests rect').count(),0);
      assert.match(await $('#sample-note').innerText(),/unavailable/);
    }
    response=log(row,[point(1100,{requests:7})]);
    await tick(p,api,null,full);
    await $('#age').getByText('1 sample',{exact:true}).waitFor();
    assert.equal(await $('[data-read=requests]').innerText(),'—');
    assert.match(await $('#sample-note').innerText(),/Latest: 1,100 ms ago/);
    await $('#scrub').fill('58');
    assert.equal(await $('[data-read=requests]').innerText(),'7');
    api.offline=true;
    await tick(p,api,null,full);
    assert.match(await $('#sample-note').innerText(),/Stale/);
    assert.ok(await $('#act').isDisabled());
    api.offline=false;
    const last=reads;
    await tick(p,api,null,{activity_history:'true'});
    assert.ok(await $('#act').isDisabled());
    await tick(p,api,null,{});
    assert.ok(await $('#act').isEnabled());
    assert.equal(await $('.track.requests').count(),0);
    assert.equal(reads,last);
  },{n:1});
  await example('a newer snapshot supersedes delayed history and preserves tiny transfers',async(p,$,api)=>{
    const row=api.items[0];
    row.action_version=a;
    const full={activity_history:true};
    let release,started;
    const holding=new Promise(done=>started=done);
    api.history=route=>new Promise(done=>{
      release=async()=>{
        await route.fulfill({status:401,json:{error:'No longer current'}}).catch(()=>{});
        done();
      };
      started();
    });
    await tick(p,api,null,full);
    await holding;
    await $('#sample-note').getByText(/Loading activity/).waitFor();
    const sample=point(120,{elapsed_ms:1100,uploaded:1,downloaded:1,requests:1});
    let calls=0;
    api.history=route=>{calls++;return route.fulfill({json:log(row,[sample])})};
    await tick(p,api,null,full);
    await $('[data-read=up]').getByText('<1 B/s').waitFor();
    await release();
    assert.ok(await $('#act').isEnabled());
    assert.equal(await $('[data-read=down]').innerText(),'<1 B/s');
    assert.equal(await $('.track.up rect.zero,.track.down rect.zero').count(),0);
    assert.match(await $('.trace-head').innerText(),/Peak <1 B\/s/);
    await p.evaluate(()=>Object.defineProperty(document,'hidden',{value:true,configurable:true}));
    await tick(p,api,null,full);
    assert.equal(calls,1);
    await p.evaluate(()=>{delete document.hidden;document.dispatchEvent(new Event('visibilitychange'))});
    await p.waitForFunction(()=>activityPage?.status==='ready');
    assert.equal(calls,2);
    await $('#act').click();
    await p.waitForFunction(()=>!pending&&online&&activityPage?.status==='ready');
    assert.equal(calls,3);
    assert.deepEqual(api.writes,[[`/v1/transfers/${row.id}/pause`,{version:a}]]);
  },{n:1});
  for(const [width,height] of [[1280,800],[761,660],[320,640]])await example(`daemon history at ${width}`,async(p,$,api)=>{
    const row=api.items[0];
    Object.assign(row,{action_version:a,up_rate:0,heading:'Waiting for requests',inspect:'peers',
      reason:'One interested peer has an upload slot. No new requests are queued.'});
    const samples=Array.from({length:60},(_,i)=>{
      const peers=i<12?1:i<38?4:2;
      const interested=i<8?0:i<15?1:i<33?3:1;
      const requests=i>10&&i<50?(i*7%11+2)*(i<14?1:interested):0;
      const up=requests*16384,down=i<30?((i*3)%10)*8192:0;
      return point((59-i)*1000+120,{peers,interested,unchoked:interested,requests,
        uploaded:up,up_rate:up,downloaded:down,down_rate:down});
    }).filter((_,i)=>i<38||i>40);
    api.history=route=>route.fulfill({json:log(row,samples)});
    await tick(p,api,null,{activity_history:true});
    if(width===320){
      await $('#menu').click();
      await $('#theme').click();
      await p.keyboard.press('Escape');
      await $('.record').first().click();
    }
    await $('#age').getByText('57 samples').waitFor();
    assert.equal(await $('#panel').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    assert.equal(await p.evaluate(()=>document.body.scrollWidth),width);
    if(process.env.REVIEW)await $('#inspector').screenshot({path:`build/web-review/history-${width}.png`});
    await $('#scrub').press('Home');
    assert.equal(await $('#panel').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    await $('#scrub').press('ArrowRight');
    assert.ok(await $('#sample-note').isVisible());
    await $('#scrub').press('Escape');
    assert.ok(await $('#inspector').isHidden());
    assert.ok(await p.evaluate(()=>document.activeElement===rowTarget()));
    await p.keyboard.press('Enter');
    await $('#age').getByText('57 samples').waitFor();
    assert.equal(await $('#scrub').inputValue(),'59');
  },{width,height,n:1});
  await example('session limits validate with the entire snapshot, including peer flags',async(p,$,api)=>{
    assert.ok(await $('#limits').isHidden());
    const row={...api.items[0],action_version:a};
    const full={cursor:a,transfer_count:1,paused_import:true,transfers:[row],limits:caps};
    await tick(p,api,null,full);
    await $('#limits').click();
    const delta={...full,base_cursor:a,cursor:b,transfers:[{...row,name:'Rejected'}]};
    await tick(p,api,a,{...delta,limits:{...caps,download_kib_s:4194305}});
    assert.ok(await $('#add').isDisabled());
    for(const limits of [null,{}, {...caps,version:'F'.repeat(16)},{...caps,version:1234567890123456},
      {...caps,upload_kib_s:-1},{...caps,upload_kib_s:1.5},{...caps,download_kib_s:'0'}]){
      await tick(p,api,null,{limits,transfers:delta.transfers});
      assert.ok(await $('#add').isDisabled());
    }
    for(const fields of [{download_limited:'yes'},{peer_list:[{...row.peer_list[0],upload_limited:1}]},
      ...[0,-1,'150'].map(n=>({peer_list:[{...row.peer_list[0],transport:'utp',utp_payload_limit:n}]})),
      ...['waiting_for_buffer','waiting_for_slot','waiting_for_unchoke'].map(k=>({peer_list:[{...row.peer_list[0],[k]:'yes'}]}))]){
      await tick(p,api,null,{limits:{...caps,upload_kib_s:42,version:b},transfers:[{...delta.transfers[0],...fields}]});
      assert.ok(await $('#add').isDisabled());
    }
    assert.equal(await $('#rows button span').innerText(),row.name);
    assert.match(await $('#current-limits').innerText(),/64 KiB/);
    await tick(p,api,null,{});
    assert.ok(await $('#limits').isHidden());
    assert.ok(await $('#speed [data-write]').isDisabled());
  },{n:1});
  await example('limit edits preserve keyboard focus, draft, scope and version across polls and saves',async(p,$,api)=>{
    const row={...api.items[0],action_version:a};
    const full={cursor:a,transfer_count:1,paused_import:true,transfers:[row],limits:caps};
    await tick(p,api,null,full);
    await $('[data-filter=seed]').click();
    await $('#q').fill('Lab');
    await $('#limits').press('Enter');
    await $('#upload-limit:focus').waitFor();
    for(const value of ['','1.2','1e3','-1','4194305']){
      await $('#upload-limit').fill(value);
      await p.keyboard.press('Enter');
      assert.match(await $('#speed [role=alert]').innerText(),/whole number/);
    }
    await $('#upload-limit').fill('0');
    await p.keyboard.press('Tab');
    await $('#download-limit:focus').waitFor();
    await $('#download-limit').fill('4194304');
    const delta={...full,cursor:b,base_cursor:a,transfers:[]};
    await tick(p,api,a,delta);
    await $('#download-limit:focus').waitFor();
    const changed={...caps,upload_kib_s:128,version:b};
    await tick(p,api,b,{...delta,cursor:c,base_cursor:b,limits:changed});
    assert.match(await $('#current-limits').innerText(),/128 KiB/);
    assert.equal(await $('#upload-limit').inputValue(),'0');
    assert.equal(await $('#download-limit').inputValue(),'4194304');
    assert.ok(await $('#speed [data-write]').isDisabled());
    await p.keyboard.press('Enter');
    assert.deepEqual(api.writes,[]);
    await p.keyboard.press('Escape');
    await $('#limits:focus').waitFor();
    await p.keyboard.press('Enter');
    assert.equal(await $('#upload-limit').inputValue(),'128');
    await $('#upload-limit').fill('0');
    await $('#download-limit').fill('4194304');
    let release;
    api.holdWrite=new Promise(resolve=>release=resolve);
    api.snapshot={limits:changed};
    await p.keyboard.press('Enter');
    await $('#upload-limit[readonly]').waitFor();
    assert.equal(await $('#speed [data-close]').innerText(),'Close');
    assert.match(await $('#speed [role=status]').innerText(),/won’t cancel the change/);
    await p.keyboard.press('Enter');
    await $('#speed [data-close]').click();
    assert.ok(await $('#speed').isHidden());
    release();
    await $('#notice').waitFor();
    await $('#add:enabled').waitFor();
    assert.deepEqual(api.writes,[['/v1/limits',{upload_kib_s:0,download_kib_s:4194304,version:b}]]);
    assert.equal(api.since,null);
    assert.equal(await $('#q').inputValue(),'Lab');
    assert.equal(await $('[aria-current=true]').getAttribute('data-filter'),'seed');
    await $('#limits').click();
    assert.ok(await $('#speed [data-write]').isDisabled());
    await tick(p,api,null,{limits:{...api.writes[0][1],version:c}});
    assert.match(await $('#current-limits').innerText(),/Unlimited.*4,194,304/s);
  },{n:1});
  await example('limits recover from offline and failed writes; conflicts require a fresh edit',async(p,$,api)=>{
    await tick(p,api,null,{limits:caps});
    await $('#limits').click();
    await $('#upload-limit').fill('512');
    api.offline=true;
    await tick(p,api,null,{limits:caps});
    const save=$('#speed [data-write]');
    assert.ok(await save.isDisabled());
    api.offline=false;
    await tick(p,api,null,{limits:caps});
    for(const status of [400,403,503,409]){
      api.limitWrite=route=>{
        if(status===409)api.snapshot={limits:{...caps,version:b,download_kib_s:80}};
        return route.fulfill({status,json:{ok:false,error:`Error ${status}`}});
      };
      await save.click();
      await $('#add:enabled').waitFor();
      assert.equal(await $('#speed [data-close]').innerText(),'Cancel');
      assert.match(await $('#speed [role=alert]').innerText(),status===409?/not saved/:new RegExp(`Error ${status}`));
      assert.equal(await $('#upload-limit').inputValue(),'512');
      assert.equal(await save.isDisabled(),status===409);
    }
    assert.equal(api.writes.length,4);
    assert.match(await $('#current-limits').innerText(),/80 KiB/);
    await p.keyboard.press('Escape');
    await $('#limits').click();
    assert.equal(await $('#download-limit').inputValue(),'80');
  });
  for(const [width,height] of [[1280,800],[761,1024],[320,640]])await example(`session limits and peer pacing at ${width}`,async(p,$,api)=>{
    const row=api.items[0];
    Object.assign(row,{upload_limited:true,upload_state:'rate_limit',heading:'Upload limit reached',
      reason:'Waiting to start the next block.',inspect:'peers'});
    Object.assign(row,{state:'downloading',verified_bytes:MiB,verified_pieces:1,peers:2,interested:1});
    Object.assign(row.peer_list[0],{upload_limited:true,waiting_for_slot:true,unchoked:false,waiting_for_buffer:true});
    row.peer_list.push({...fixture(1).peer_list[0],address:'[::1]:49101',interested:false,unchoked:false,
      up_rate:0,waiting_for_unchoke:true});
    const capture=async name=>{
      if(process.env.REVIEW)await p.screenshot({path:`build/web-review/limits-${name}-${width}.png`});
    };
    await tick(p,api,null,{limits:caps});
    if(width===320){
      await $('#menu').click();
      await $('#theme').click();
    }
    assert.ok(await $('#limits').isVisible());
    assert.ok(await $('#rates').evaluate(el=>el.scrollWidth<=el.clientWidth));
    await capture('rates');
    await $('#limits').click();
    assert.ok(await $('#dialog').evaluate(el=>el.scrollWidth<=el.clientWidth));
    await capture('edit');
    await p.keyboard.press('Escape');
    if(width===320){
      await p.keyboard.press('Escape');
      await $('.record').first().click();
    }
    assert.equal(await $('.finding h3').innerText(),row.heading);
    assert.match(await $('.finding').innerText(),/Session limit: upload/);
    await $('.finding button').click();
    const peers=await $(width===320?'.peer-list':'.subtable').innerText();
    assert.match(peers,/Limited/);
    assert.match(peers,/queued/i);
    assert.match(peers,/Waiting for a buffer/);
    assert.match(peers,/Waiting for unchoke/);
    assert.ok(await $('#panel').evaluate(el=>el.scrollWidth<=el.clientWidth));
    await capture('peers');
    api.snapshot={limits:{...caps,download_kib_s:0,version:b}};
    await p.evaluate(hash=>location.hash=hash,'token='+viewer);
    await $('#viewer').waitFor();
    if(width===320)await $('#menu').click();
    await $('#limits').click();
    assert.match(await $('#current-limits').innerText(),/Unlimited/);
    assert.equal(await $('#speed input,#speed [data-write]').count(),0);
    await capture('viewer');
  },{width,height});
  await example('incremental snapshots keep order, history, sort and filter across replacements',async(p,$,api)=>{
    const [first,second]=api.items;
    first.action_version=a;
    second.action_version=b;
    const full={cursor:a,transfer_count:2,paused_import:true};
    await tick(p,api,null,full);
    api.step=4000;
    api.seq+=5;
    await tick(p,api,a,{...full,base_cursor:a,cursor:b,transfers:[],interface:'lo',interface_status:'held'});
    assert.match(await $('#swarm').innerText(),/closed/);
    await $('[data-sort=title]').click();
    api.step=1000;
    await tick(p,api,b,{...full,base_cursor:b,cursor:c,paused_import:false,
      transfers:[{...second,name:'A',up_rate:512},{...first,name:'Z'}]});
    assert.deepEqual(await $('#rows button span').allTextContents(),['A','Z']);
    assert.deepEqual(await p.evaluate(()=>data.map(t=>t.title)),['Z','A']);
    assert.equal(await $('#swarm').innerText(),'');
    await $(`#rows [data-row="${second.id}"] button`).click();
    assert.equal(await $('[data-read=up]').innerText(),'512 B/s');
    await $('#scrub').fill('58');
    assert.equal(await $('[data-read=up]').innerText(),'12.1 KiB/s');
    await $('#scrub').fill('57');
    assert.equal(await $('[data-read=up]').innerText(),'—');
    await $('[data-filter=get]').click();
    await tick(p,api,c,{...full,base_cursor:c,cursor:a,transfers:[{...second,state:'paused'}]});
    assert.equal(await $('#matches').innerText(),'0');
    // A restart or role change can send a full replacement, including a lower sequence.
    await tick(p,api,a,{...full,sequence:1,cursor:b,transfer_count:1,transfers:[first],read_only:true});
    assert.ok(await $('#viewer').isVisible());
    assert.ok(await $('#add').isDisabled());
    await tick(p,api,b,{});
    await tick(p,api,null,{});
    assert.ok(await $('#add').isEnabled());
    await tick(p,api,null,full);
    api.snapshot={};
    await p.evaluate(hash=>location.hash=hash,'token='+viewer);
    await $('#viewer').waitFor();
    assert.equal(api.since,null);
  },{n:2});
  await example('title ties follow a reordered full snapshot and show fresh values after a delta',async(p,$,api)=>{
    const [first,second,third]=api.items;
    for(const row of api.items)Object.assign(row,{action_version:c,name:'Same title'});
    const full={cursor:a,transfer_count:3,paused_import:true};
    await tick(p,api,null,full);
    await $('[data-sort=title]').click();
    const ids=()=>$('#rows [data-row]').evaluateAll(rows=>rows.map(r=>r.dataset.row));
    assert.deepEqual(await ids(),[first.id,second.id,third.id]);
    const order=[second,third,first];
    await tick(p,api,a,{...full,cursor:b,transfers:order});
    assert.deepEqual(await ids(),order.map(r=>r.id));
    await tick(p,api,b,{...full,cursor:c,base_cursor:b,transfers:[{...first,up_rate:17},{...second,up_rate:42}]});
    assert.deepEqual(await ids(),order.map(r=>r.id));
    assert.deepEqual(await $('#rows .c-up').allTextContents(),['42 B/s','—','17 B/s']);
  },{n:3});
  await example('row focus follows its ID across a title change, empty refresh and mobile layout',async(p,$,api)=>{
    const [first,second,third]=api.items;
    for(const row of api.items)row.action_version=c;
    const full={cursor:a,transfer_count:3,paused_import:true};
    await tick(p,api,null,full);
    await $('[data-sort=title]').click();
    await $(`#rows [data-row="${second.id}"] button`).click();
    const check=async small=>{
      const root=small?'#records':'#rows';
      await $(`${root} [data-row="${second.id}"]${small?'':' button'}:focus`).waitFor();
      assert.equal(await $(`${root} button[tabindex="0"]`).count(),1);
      assert.equal(await p.evaluate(()=>selected),second.id);
      assert.equal(await $(`${root} button:focus`).getAttribute('tabindex'),'0');
    };
    await check(false);
    await tick(p,api,a,{...full,cursor:b,base_cursor:a,transfers:[{...second,name:'A.iso',up_rate:17}]});
    await check(false);
    assert.deepEqual(await $('#rows button span').allTextContents(),['A.iso',first.name,third.name]);
    await tick(p,api,b,{...full,cursor:c,base_cursor:b,transfers:[]});
    await check(false);
    await p.setViewportSize({width:320,height:640});
    await check(true);
    await tick(p,api,c,{...full,cursor:a,base_cursor:c,transfers:[]});
    await check(true);
    await p.setViewportSize({width:1280,height:800});
    await check(false);
    assert.equal(await $('#name').textContent(),'A.iso');
  },{n:3});
  await example('invalid incremental responses leave the last observation intact and force full reads',async(p,$,api)=>{
    for(const row of api.items)row.action_version=b;
    const full={cursor:a,transfer_count:2,paused_import:true};
    const changed={...api.items[0],name:'Not committed',up_rate:9};
    const delta={...full,base_cursor:a,cursor:b,transfers:[changed]};
    for(const bad of [
      {base_cursor:c},{base_cursor:null},{cursor:a},{cursor:'A'.repeat(16)},{cursor:undefined},
      {transfer_count:undefined},{transfer_count:1},{transfer_count:10001},{sequence:0},
      {read_only:true},{paused_import:undefined},{interface_status:'bound'},{observed_ms:-1},
      {elapsed_ms:undefined},{elapsed_ms:null},{elapsed_ms:-1},{elapsed_ms:2**53},
      {transfers:[changed,{...fixture(4),action_version:a}]},{transfers:[changed,changed]},
      {transfers:[changed,{...api.items[1],action_version:undefined}]},
      {base_cursor:undefined,transfers:[changed,{...api.items[1],action_version:undefined}]},
      {base_cursor:undefined,transfers:[changed,{...api.items[1],id:'abcdef'}]},
      {transfers:[changed,{...api.items[1],files:[]}]},{transfers:null},
      {transfers:[{...changed,files_deferred:'false'}]},
      {base_cursor:undefined,transfer_count:2},{base_cursor:undefined,cursor:undefined}
    ]){
      await tick(p,api,null,full);
      const before=await p.evaluate(()=>[sequence,observed,timeline.length]);
      await tick(p,api,a,{...delta,...bad});
      assert.ok(await $('#connection').isVisible(),JSON.stringify(bad));
      assert.ok(await $('#act').isDisabled());
      assert.equal(await $('#name').textContent(),api.items[0].name);
      assert.deepEqual(await p.evaluate(()=>[sequence,observed,timeline.length]),before);
    }
    await tick(p,api,null,delta);
    assert.ok(await $('#add').isDisabled());
    await tick(p,api,null,full);
    api.offline=true;
    await tick(p,api,a,delta);
    api.offline=false;
    await tick(p,api,null,full);
    assert.ok(await $('#add').isEnabled());
  },{n:2});
  await example('idle I/O ages use monotonic elapsed time and replacement rows already have current ages',async(p,$,api)=>{
    const io={pending_bytes:0,buffered_bytes:0,pending_proofs:0,reads:0,unread_bytes:0,writes:0,uncommitted_bytes:0,
      request_age_ms:1200,upload_age_ms:13,read_age_ms:0};
    const row={...fixture(2),io,action_version:c};
    const full={cursor:a,transfer_count:1,paused_import:true,transfers:[row]};
    await tick(p,api,null,full);
    await $('#rows button').click();
    await tick(p,api,a,{...full,base_cursor:a,cursor:b,transfers:[],elapsed_ms:2222,observed_ms:10});
    assert.deepEqual(await p.evaluate(()=>data[0].io),{...io,request_age_ms:3422,upload_age_ms:2235,read_age_ms:2222});
    assert.match(await $('.io-observation').innerText(),/upload 2 s ago/);
    await tick(p,api,b,{...full,base_cursor:b,cursor:c,elapsed_ms:500});
    assert.deepEqual(await p.evaluate(()=>data[0].io),io);
    await tick(p,api,c,{...full,base_cursor:c,transfers:[],elapsed_ms:18446744073709});
    assert.ok(await $('#act').isDisabled());
    assert.deepEqual(await p.evaluate(()=>data[0].io),io);
    await tick(p,api,null,{...full,transfers:[{...row,io:undefined}]});
    assert.equal(await p.evaluate(()=>aging.size),0);
  },{n:1});
  await example('an invalid omitted age leaves every row and replacement untouched',async(p,$,api)=>{
    const io={pending_bytes:0,buffered_bytes:0,pending_proofs:0,reads:0,unread_bytes:0,writes:0,uncommitted_bytes:0,upload_age_ms:5};
    for(const row of api.items)Object.assign(row,{io:{...io},action_version:c});
    api.items[2].io.upload_age_ms=18446744073708;
    const full={cursor:a,transfer_count:3,paused_import:true};
    await tick(p,api,null,full);
    const before=await p.evaluate(()=>[sequence,observed,data]);
    await tick(p,api,a,{...full,cursor:b,base_cursor:a,transfers:[{...api.items[0],name:'Changed'}]});
    assert.deepEqual(await p.evaluate(()=>[sequence,observed,data]),before);
    assert.equal(await p.evaluate(()=>cursor),null);
    assert.ok(await $('#add').isDisabled());
    await tick(p,api,null,full);
    assert.ok(await $('#add').isEnabled());
  },{n:3});
  await example('empty deltas keep acknowledged priorities locked until publication',async(p,$,api)=>{
    const row=selectable();
    row.action_version=row.priority_version;
    const full={cursor:a,transfer_count:1,paused_import:true,transfers:[row]};
    await tick(p,api,null,full);
    await $('#rows button').click();
    await $('#tab3').click();
    api.snapshot={...full,base_cursor:a,cursor:b,transfers:[]};
    await $('[data-priority="0"]').selectOption('high');
    await p.waitForFunction(()=>cursor==='1'.repeat(16)&&online);
    await p.evaluate(()=>stopReading());
    assert.equal(api.since,a);
    assert.ok(await $('#act').isDisabled());
    assert.equal(await $('[data-priority="0"]').getAttribute('aria-disabled'),'true');
    row.priority_version=row.action_version=c;
    row.files[0].priority='high';
    await tick(p,api,b,{...full,base_cursor:b,cursor:c});
    assert.ok(await $('#act').isEnabled());
    assert.equal(await $('[data-priority="0"]').inputValue(),'high');
    assert.equal(api.writes.length,1);
    api.error='Write rejected';
    api.snapshot=full;
    await $('#act').click();
    await $('#notice').filter({hasText:api.error}).waitFor();
    await $('#act:enabled').waitFor();
    await p.evaluate(()=>stopReading());
    assert.equal(api.since,null);
    await tick(p,api,a,{...full,base_cursor:a,cursor:b,transfers:[]});
    assert.equal(api.writes.length,2);
  },{n:1});
  await example('10k quiet rows share the minute of observation times',async(p)=>{
    const result=await p.evaluate(row=>{
      stopReading();
      const transfers=Array.from({length:10000},(_,i)=>({...row,id:(i+1).toString(16).padStart(40,'0'),action_version:'0'.repeat(16)}));
      const full={read_only:false,paused_import:true,transfer_count:transfers.length};
      const key=i=>i.toString(16).padStart(16,'0');
      accept({...full,sequence:0,observed_ms:0,cursor:key(0),transfers},null);
      const last=data.at(-1);
      for(let i=1;i<=70;i++)accept({...full,sequence:i,observed_ms:i*1000,
        base_cursor:key(i-1),cursor:key(i),elapsed_ms:1000,transfers:[]},key(i-1));
      const points=samples(last.id);
      return [data.at(-1)===last,timeline.length,points.filter(Boolean).length,points[0].at,points[59].at,
        [...traces.values()].reduce((n,s)=>n+s.length,0)];
    },fixture(2));
    assert.deepEqual(result,[true,60,60,11000,70000,10000]);
  },{n:0});
  await example('manual authorization, rejection, empty session, add, disconnect',async(p,$,api)=>{
    assert.equal(api.seq,0);
    api.reject=true;
    await $('#auth input').fill('d'.repeat(64));
    await $('#auth button.primary').click();
    await $('#auth [role=alert]').waitFor();
    await $('#auth input').fill(token);
    await $('#auth button.primary').click();
    await p.getByText('No transfers yet').waitFor();
    await $('#add').click();
    const body={metadata:'/tmp/test.torrent',root:'/tmp/data',connect:'127.0.0.1:42',mode:'download',announce:false,pex:false,web_seed:false,dht:''};
    assert.ok(await $('#start-paused').isHidden());
    assert.equal(await $('[name=pex]').isChecked(),false);
    assert.equal(await $('[name=announce]').isChecked(),false);
    for(const field of ['metadata','root','connect'])await $(`[name=${field}]`).fill(body[field]);
    await $('select').selectOption(body.mode);
    assert.ok(await $('#start-paused').isHidden());
    await $('[name=connect]').fill('127.0.0.1:65536');
    await $('#import .primary').click();
    assert.equal(api.writes.length,0);
    await $('[name=connect]').fill(body.connect);
    await $('#import .primary').click();
    await $('#notice').waitFor();
    assert.deepEqual(api.writes,[['/v1/transfers',body]]);
    await p.reload();
    await $('#add:enabled').waitFor();
    await $('#session').click();
    await $('#forget').click();
    assert.equal(await p.evaluate(()=>sessionStorage.length),0);
    assert.ok(await $('#add').isDisabled());
  },{auth:false,n:0});
  await example('paused file and magnet imports never fall back when capability disappears',async(p,$,api)=>{
    api.paused=true;
    const body={metadata:'/tmp/test.torrent',root:'/tmp/data',connect:'',mode:'download',announce:false,pex:false,web_seed:false,dht:''};
    for(const magnet of [false,true]){
      await $('#add:enabled').click();
      assert.ok(await $('#start-paused').isHidden());
      await $('[name=mode]').selectOption('download');
      await $('#start-paused').waitFor();
      assert.ok(!await $('#start-paused').isChecked());
      await $('#start-paused').check();
      if(magnet){
        body.metadata='magnet:?xt=urn:btih:'+'1b'.repeat(20);
        body.connect='127.0.0.1:42';
      }
      await $('[name=metadata]').fill(body.metadata);
      await $('[name=root]').fill(body.root);
      await $('[name=connect]').fill(body.connect);
      if(magnet)await $('#pause-hint').filter({hasText:'Fetch metadata'}).waitFor();
      else{
        api.paused=false;
        await $('#pause-hint').filter({hasText:'unavailable'}).waitFor();
        await $('#import .primary').click();
        await $('#start-paused:focus').waitFor();
        assert.equal(api.writes.length,0);
        api.paused=true;
        await $('#pause-hint').filter({hasText:'Resume'}).waitFor();
      }
      await $('#import .primary').click();
      await $('#dialog').waitFor({state:'hidden'});
      assert.deepEqual(api.writes.at(-1),['/v1/transfers/paused',body]);
    }
    assert.equal(api.writes.length,2);
  },{width:320,height:640});
  await example('select files before resume, restore priority and keep skipped files locked',async(p,$,api)=>{
    const row=api.items[0]=selectable();
    const first=$('[data-priority="0"]'),second=$('[data-priority="1"]');
    let version=1;
    api.edit=(route,body)=>{
      if(body.priority==='skip'&&body.index===0)
        return route.fulfill({status:409,json:{ok:false,error:'Keep one non-empty file.'}});
      const file=row.files[body.index];
      file.priority=body.priority;
      file.skipped=body.priority==='skip';
      row.selection=row.files[1].skipped?subset:undefined;
      row.priority_version=String(++version).repeat(16);
      return route.fulfill({json:{ok:true}});
    };
    await $('.record .status.stop').waitFor();
    await $('.record').click();
    await $('#tab3').click();
    assert.equal(await $('.file-rows select').count(),2);
    await second.selectOption('skip');
    await $('[data-value=skip][aria-disabled=false]').waitFor();
    assert.deepEqual(api.writes[0],[`/v1/transfers/${row.id}/priority`,{index:1,version:'1'.repeat(16),priority:'skip'}]);
    assert.match(await $('.files').innerText(),/39\.5 MiB of 100 MiB selected · 1 skipped/);
    assert.match(await $('.files').innerText(),/whole pieces shared with skipped files/);
    assert.equal(await $('#panel').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    if(process.env.REVIEW)await p.screenshot({path:'build/web-review/select-320.png'});
    await first.selectOption('skip');
    await $('#notice').filter({hasText:'Keep one non-empty file.'}).waitFor();
    await $('[data-value=skip][aria-disabled=false]').waitFor();
    assert.equal(await first.inputValue(),'normal');
    await second.selectOption('high');
    await $('[data-value=high][aria-disabled=false]').waitFor();
    assert.doesNotMatch(await $('.files').innerText(),/skipped/);
    await second.selectOption('skip');
    await $('[data-value=skip][aria-disabled=false]').waitFor();
    api.delayResume=true;
    await $('#act').click();
    await $('.files').filter({hasText:'Refreshing files'}).waitFor();
    assert.deepEqual(api.writes.at(-1),[`/v1/transfers/${row.id}/resume`,{version:row.priority_version}]);
    await second.evaluate(el=>{el.value='normal';el.dispatchEvent(new Event('change',{bubbles:true}))});
    assert.equal(api.writes.length,5);
    Object.assign(row,{state:'downloading',can_select_files:undefined,priority_version:String(++version).repeat(16)});
    await $('.skipped').waitFor();
    assert.equal(await second.count(),0);
    assert.equal(await $('option[value=skip]').count(),0);
    assert.match(await $('.files').innerText(),/Selection locked/);
    await first.selectOption('low');
    await $('[data-value=low][aria-disabled=false]').waitFor();
    assert.equal(api.writes.at(-1)[1].priority,'low');
    await $('#act').click();
    await $('#act').filter({hasText:'Resume'}).waitFor();
    assert.ok(await $('.skipped').isVisible());
    assert.equal(await $('option[value=skip]').count(),0);
    assert.equal(await $('#panel').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    if(process.env.REVIEW)await p.screenshot({path:'build/web-review/locked-320.png'});
  },{width:320,height:640,n:1});
  await example('removal stays bodyless when the daemon only versions activation',async(p,$,api)=>{
    api.items[0]=selectable();
    await $('#rows .status.stop').waitFor();
    await $('#rows button').click();
    await $('#more').click();
    await $('#remove').click();
    await $('#confirm').click();
    await $('#dialog').waitFor({state:'hidden'});
    assert.equal(api.writes.length,1);
    assert.equal(api.writes[0][1],null);
  },{n:1});
  await example('versioned actions guard a replacement even when selection is locked',async(p,$,api)=>{
    const row=api.items[0]=selectable(),version=row.priority_version;
    Object.assign(row,{can_select_files:undefined,action_version:version,selection:subset});
    Object.assign(row.files[1],{priority:'skip',skipped:true});
    await $('#rows .status.stop').waitFor();
    await $('#rows button').click();
    await $('#more').click();
    await $('#recheck').click();
    await $('#dialog').waitFor({state:'hidden'});
    assert.deepEqual(api.writes.at(-1),[`/v1/transfers/${row.id}/recheck`,{version}]);
    api.delayResume=true;
    await $('#act').click();
    await $('#notice').filter({hasText:'Resume accepted'}).waitFor();
    assert.deepEqual(api.writes.at(-1),[`/v1/transfers/${row.id}/resume`,{version}]);
    await $('#more').click();
    await $('#remove').click();
    row.action_version=row.priority_version='a'.repeat(16);
    row.can_select_files=true;
    row.name='Replacement import';
    await $('#rows').filter({hasText:row.name}).waitFor();
    await $('#confirm').click();
    await $('#dialog [role=alert]').filter({hasText:'Transfer changed'}).waitFor();
    assert.equal(api.writes.length,2);
  },{n:1});
  await example('required piece progress, sharing and the Complete filter',async(p,$,api)=>{
    const row=selectable();
    Object.assign(row,{state:'downloading',can_select_files:undefined,selection:subset,verified_bytes:30*MiB,verified_pieces:30});
    Object.assign(row.files[1],{skipped:true,priority:'skip'});
    api.items=[fixture(1),row];
    await $('#rows .c-progress').filter({hasText:'75%'}).waitFor();
    await $('[data-sort=size]').click();
    assert.equal(await $('#rows button').last().innerText(),row.name);
    await $('[data-sort=size]').click();
    assert.equal(await $('#rows button').first().innerText(),row.name);
    await $('[data-sort=progress]').click();
    assert.equal(await $('#rows button').first().innerText(),row.name);
    await $('#rows button').first().click();
    await $('#tab3').click();
    assert.match(await $('.piece-meta').innerText(),/30 of 40 required pieces verified/);
    assert.equal(await $('#rows .c-size').first().innerText(),'39.5 MiB');
    assert.match(await $('#rows .c-size').first().getAttribute('title'),/bytes selected of /);
    Object.assign(row,{state:'sharing',priority_version:undefined,verified_bytes:40*MiB,verified_pieces:40,up_rate:2048});
    for(const f of row.files)delete f.priority;
    await $('#rows .status').filter({hasText:'Sharing'}).waitFor();
    assert.equal(await $('.file-rows select').count(),0);
    assert.ok(await $('.skipped').isVisible());
    assert.match(await $('.piece-meta').innerText(),/40\.0 MiB of 40\.0 MiB · 100%/);
    if(process.env.REVIEW)await p.screenshot({path:'build/web-review/sharing-wide.png'});
    await $('[data-filter=complete]').click();
    assert.equal(await $('#rows .status').innerText(),'Sharing');
    assert.equal(await $('[data-filter=seed] .count').innerText(),'0');
    assert.ok(await $('#act').isEnabled());
    await $('#more').click();
    assert.ok(await $('#recheck').isEnabled());
  },{n:1});
  await example('deferred file pages follow selection identity and edit capability',async(p,$,api)=>{
    const row=api.items[0]=selectable(),files=row.files;
    Object.assign(files[1],{priority:'skip',skipped:true});
    Object.assign(row,{selection:subset,files:[],files_deferred:true});
    const reply={offset:0,file_count:3,files,priority_version:row.priority_version,selection:subset};
    api.page=route=>route.fulfill({json:reply});
    await $('#rows .status.stop').waitFor();
    await $('#rows button').click();
    await $('#tab3').click();
    await $('.files [role=alert]').waitFor();
    assert.equal(await $('.file-rows select').count(),0);
    reply.can_select_files=true;
    await $('.files [data-offset]').click();
    await $('[data-value=skip]').waitFor();
    await $('#more').click();
    assert.match(await $('#dialog').innerText(),/permanently locks/);
    row.selection={...subset,id:'c'.repeat(64)};
    await $('.files [role=alert]').waitFor();
    assert.equal(await $('.file-rows select').count(),0);
    await $('#recheck').click();
    await $('#dialog [role=alert]').filter({hasText:'Transfer changed'}).waitFor();
    await p.keyboard.press('Escape');
    reply.selection=row.selection;
    reply.can_select_files=row.can_select_files=undefined;
    await $('.skipped').waitFor();
    assert.equal(await $('.file-rows select').count(),1);
    await p.evaluate(hash=>location.hash=hash,'token='+viewer);
    await $('#viewer').waitFor();
    await $('#tab3').click();
    await $('.skipped').waitFor();
    assert.ok(await $('.file-rows select').isDisabled());
    assert.equal(api.writes.length,0);
  },{n:1});
  await example('invalid selections leave the last snapshot read-only',async(p,$,api)=>{
    const row=api.items[0]=selectable();
    row.selection={...subset};
    Object.assign(row.files[1],{skipped:true,priority:'skip'});
    await $('#rows .status.stop').waitFor();
    await $('#rows button').click();
    await $('#tab3').click();
    await $('[data-value=skip]').waitFor();
    for(const [target,key,value] of [[row.selection,'id','A'.repeat(64)],[row,'verified_bytes',41*MiB],
      [row.selection,'required_pieces',101],[row.files[1],'priority','normal'],[row.files[1],'padding',true]]){
      const previous=target[key];
      target[key]=value;
      await $('#connection').filter({hasText:'Cannot read'}).waitFor();
      assert.ok(await $('#act').isDisabled());
      assert.ok(await $('[data-value=skip]').isDisabled());
      target[key]=previous;
      await $('#connection').waitFor({state:'hidden'});
    }
  },{n:1});
  await example('paused file priority: keyboard, stale edits, page races and viewer access',async(p,$,api)=>{
    const files=Array.from({length:180},(_,i)=>({path:i===3?hostile:`tile-${i}.bin`,length:i===0?0:1,
      offset:i,padding:i===1,priority:i<2?undefined:'normal'}));
    const row=api.items[0];
    const v=n=>String(n).padStart(16,'a');
    Object.assign(row,{state:'paused',file_count:files.length,files:files.slice(0,128),priority_version:v(1)});
    let wrong=false;
    api.page=(route,offset)=>route.fulfill({json:{offset,file_count:files.length,files:files.slice(offset,offset+128),
      priority_version:wrong?v(9):row.priority_version}});
    await $('.record .status.stop').first().waitFor();
    await $('.record').first().click();
    await $('#tab3').click();
    assert.equal(await $('.file-rows select').count(),126);
    assert.equal(await $('#x').count(),0);
    assert.equal(await $('#panel').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    if(process.env.REVIEW)await $('#inspector').screenshot({path:'build/web-review/priority-320.png'});
    const focus=async index=>{
      const field=$(`[data-priority="${index}"]`);
      await field.scrollIntoViewIfNeeded();
      await field.focus();
      return $('#panel').evaluate(el=>el.scrollTop);
    };
    const position=async(index,top)=>{
      assert.equal(await p.evaluate(()=>document.activeElement.dataset.priority),String(index));
      assert.equal(await $('#panel').evaluate(el=>el.scrollTop),top);
    };
    const first=await focus(83);
    row.files_deferred=true;row.files=[];row.priority_version=v(2);
    files[83].priority='high';
    await $('[data-priority="83"][data-value=high][aria-disabled=false]').waitFor();
    await position(83,first);
    row.files_deferred=false;row.files=files.slice(0,128);row.priority_version=v(3);
    await $(`[data-version="${v(3)}"]`).first().waitFor();
    await position(83,first);
    wrong=true;
    await $('[data-offset="128"]').click();
    await $('.files [role=alert]').waitFor();
    assert.equal(await $('[data-priority]').count(),0);
    wrong=false;row.priority_version=v(4);
    await $('[data-priority="162"]').waitFor();
    const top=await focus(162);
    let release,started;
    const writing=new Promise(resolve=>started=resolve);
    api.edit=async(route,body)=>{
      await new Promise(resolve=>{release=resolve;started()});
      files[body.index].priority=body.priority;
      row.priority_version=v(5);
      await route.fulfill({json:{ok:true}});
    };
    await p.keyboard.press('ArrowDown');
    await $('#act:disabled').waitFor();
    await p.keyboard.press('ArrowUp');
    await writing;
    assert.equal(api.writes.length,1);
    release();
    await $('[data-priority="162"][data-value=high][aria-disabled=false]').waitFor();
    await position(162,top);
    assert.deepEqual(api.writes[0],[`/v1/transfers/${row.id}/priority`,{index:162,priority:'high',version:v(4)}]);
    // An error and recheck between polls can restore the same editable version.
    const servePage=api.page,sequence=api.seq;
    const refresh=new Promise(resolve=>release=resolve);
    let requestedAt;
    api.page=async(route,offset)=>{
      requestedAt=api.seq;
      await refresh;
      return servePage(route,offset);
    };
    const conflict=route=>route.fulfill({status:409,json:{ok:false,error:'Conflict'}});
    api.edit=route=>route.fulfill({status:409,json:{ok:false,error:'Session metadata budget reached.'}});
    await p.keyboard.press('ArrowUp');
    await $('#notice').filter({hasText:'Priority not saved. Session metadata budget reached.'}).waitFor();
    await $('#act:enabled').waitFor();
    await $('[data-priority="162"][aria-disabled=true]').waitFor();
    await p.keyboard.press('ArrowUp');
    release();
    await $('[data-priority="162"][aria-disabled=false]').waitFor();
    assert.ok(requestedAt>sequence);
    assert.equal(await $('[data-priority="162"]').inputValue(),'high');
    await position(162,top);
    assert.equal(api.writes.length,2);
    api.page=servePage;
    api.edit=route=>{
      files[162].priority='low';row.priority_version=v(6);
      return conflict(route);
    };
    await p.keyboard.press('ArrowUp');
    await $('[data-priority="162"][data-value=low][aria-disabled=false]').waitFor();
    assert.equal(await $('[data-priority="162"]').inputValue(),'low');
    await position(162,top);
    assert.equal(api.writes.length,3);
    await p.evaluate(hash=>location.hash=hash,'token='+viewer);
    await $('#viewer').waitFor();
    await $('.record').first().click();
    await $('#tab3').click();
    assert.ok(await $('.file-rows select').first().isDisabled());
  },{width:320,height:640,n:1});
  await example('deferred pages cannot replace inline files or survive credential expiry',async(p,$,api)=>{
    const row=api.items[0];
    const files=['one','two'].map(path=>({path,length:1,offset:0,padding:false,priority:'normal'}));
    Object.assign(row,{state:'downloading',file_count:2,files:[],files_deferred:true,priority_version:'b'.repeat(16)});
    // Let the response reach fetch before the page is superseded. Aborting
    // network I/O alone cannot suppress a response already in the client.
    await p.evaluate(()=>{
      const send=window.fetch;
      window.fetch=async(...args)=>{
        const response=await send(...args);
        if(response.status===401&&response.url.includes('/files?'))
          await new Promise(resolve=>{window.releasePage=resolve});
        return response;
      };
    });
    api.page=route=>route.fulfill({status:401,json:{ok:false,error:'Denied'}});
    await $('#rows .status.get').waitFor();
    await $('#tab3').click();
    await p.waitForFunction(()=>!!window.releasePage);
    row.files=files;row.files_deferred=false;row.priority_version='c'.repeat(16);
    await $('[data-priority="1"]').waitFor();
    await p.evaluate(()=>window.releasePage());
    await p.waitForResponse(r=>r.url().endsWith('/v1/snapshot')&&r.status()===200);
    assert.ok(await $('[data-priority="1"]').isEnabled());
    assert.ok(await $('#dialog').isHidden());
    if(process.env.REVIEW)await $('#inspector').screenshot({path:'build/web-review/priority-wide.png'});
    row.priority_version='D'.repeat(16);
    await $('#connection').filter({hasText:'Cannot read'}).waitFor();
    assert.ok(await $('[data-priority="1"]').isDisabled());
    row.priority_version='d'.repeat(16);
    await $('[data-priority="1"]:enabled').waitFor();
    api.edit=route=>route.fulfill({status:401,json:{ok:false,error:'Denied'}});
    await $('[data-priority="1"]').selectOption('low');
    await $('#auth [role=alert]').waitFor();
    assert.equal(await $('[data-priority]').count(),0);
    assert.equal(await p.evaluate(()=>sessionStorage.length),0);
    assert.equal(api.writes.length,1);
  },{n:1});
  for(const width of [320,1280])await example(`swarm hold, stale snapshot and recovery at ${width}`,async(p,$,api)=>{
    const bar=$('#swarm');
    assert.ok(await bar.isHidden());
    api.swarm={interface:'lo',interface_status:'held'};
    await $('#swarm strong').waitFor();
    assert.match(await bar.innerText(),/Retrying lo automatically on the same port/);
    assert.ok(await $('#connection').isHidden());
    assert.ok(await $('#empty').isVisible());
    assert.ok(await $('#add').isEnabled());
    await p.evaluate(hash=>location.hash=hash,'token='+viewer);
    await $('#viewer').waitFor();
    assert.ok(await $('#add').isHidden());
    assert.ok(await bar.evaluate(el=>el.scrollWidth<=el.clientWidth&&el.scrollHeight<=el.clientHeight&&el.getBoundingClientRect().bottom<=innerHeight));
    if(process.env.REVIEW)await p.screenshot({path:`build/web-review/swarm-empty-${width}.png`});

    api.items=[{...fixture(0),peers:0,interested:0,peer_list:[],up_rate:0,upload_state:'interface',
      heading:'Waiting for interface',reason:'Peer sockets are closed.',inspect:'sources'},fixture(5)];
    await $(width===320?'.record .status.issue':'#rows .status.issue').waitFor();
    await $(width===320?'.record':'#rows button').first().click();
    await $('.finding').getByText('Waiting for interface').waitFor();
    assert.ok(await bar.isVisible());
    assert.ok(await $('#act').isHidden());
    if(process.env.REVIEW)await p.screenshot({path:`build/web-review/swarm-held-${width}.png`});
    await $('.finding button').click();
    await $('#tab2[aria-selected=true]').waitFor();
    await $('#tab3').click();
    await $('#panel').getByText('disk.iso').first().waitFor();
    api.step=0;
    await $('#connection').getByText(/Snapshot unchanged/).waitFor({timeout:8500});
    assert.equal(await bar.textContent(),'');
    api.swarm.interface_status='bound';
    api.items[0]=fixture(0);
    api.step=1000;
    await bar.filter({hasText:'Swarm bound'}).waitFor();
    assert.equal(await bar.innerText(),'Swarm bound to lo');
    assert.ok(await $('#connection').isHidden());
    assert.equal(await $('#tab3').getAttribute('aria-selected'),'true');
    assert.ok(await $('#viewer').isVisible());
    assert.equal(await p.evaluate(()=>document.body.scrollWidth),width);
    if(process.env.REVIEW)await p.screenshot({path:`build/web-review/swarm-bound-${width}.png`});
    if(width===1280){
      await p.setViewportSize({width:960,height:640});
      await $('.grip').press('End');
      assert.equal(await $('.grip').getAttribute('aria-valuenow'),'100');
      assert.ok(await $('#scroller').evaluate(el=>el.clientHeight>=
        el.querySelector('thead').offsetHeight+el.querySelector('tbody tr[data-row]').offsetHeight));
    }
    api.swarm=undefined;
    await bar.waitFor({state:'hidden'});
  },{width,height:width===320?640:800,n:0});
  await example('observations, gaps, controls, escaped daemon data and stale recovery',async(p,$,api)=>{
    const t=api.items[0];
    api.step=4000;
    t.name=t.reason=t.tracker_status=t.files[0].path=t.peer_list[0].address=hostile;
    t.up_rate=512;
    await p.getByText(hostile,{exact:true}).first().waitFor();
    assert.equal(await $('#x').count(),0);
    assert.equal(await $('.track.up rect').count(),2);
    assert.equal(await $('#age').textContent(),'2/60 s');
    await $('#scrub').press('ArrowLeft');
    assert.equal(await $('[data-read=up]').innerText(),'—');
    await $('#scrub').fill('55');
    assert.equal(await $('[data-read=up]').innerText(),'12.1 KiB/s');
    await $('#scrub').press('End');
    assert.equal(await $('[data-read=up]').innerText(),'512 B/s');
    for(const i of [1,2,3]){
      await $(`#tab${i}`).click();
      assert.ok((await $('#panel').innerText()).includes(hostile));
      assert.equal(await $('#x').count(),0);
    }
    api.offline=true;
    await $('#connection').waitFor();
    assert.ok(await $('#act').isDisabled());
    api.offline=false;
    await $('#connection').waitFor({state:'hidden'});
    assert.equal(await $('#tab3').getAttribute('aria-selected'),'true');
  });
  await example('writes target the selected hash; error and confirmation paths',async(p,$,api)=>{
    const id=api.items[0].id;
    const prefix=`/v1/transfers/${id}/`;
    await $('#act').click();
    await p.getByRole('button',{name:'Resume',exact:true}).waitFor();
    await $('#act').click();
    await p.getByRole('button',{name:'Pause',exact:true}).waitFor();
    await $('#more').click();
    await p.evaluate(()=>Object.defineProperty(navigator,'clipboard',{value:{writeText:s=>window.copied=s}}));
    await $('#copy').click();
    assert.equal(await p.evaluate(()=>window.copied),id);
    api.error=hostile+token;
    await $('#recheck').click();
    await $('#dialog [role=alert]').waitFor();
    assert.equal(await $('#dialog [role=alert]').innerText(),hostile+'[redacted]');
    assert.equal(await $('#x').count(),0);
    api.error=null;
    await $('#recheck:enabled').click();
    await $('#more').click();
    await $('#remove:enabled').click();
    await p.getByText('Cancel').click();
    assert.equal(api.writes.length,4);
    await $('#more').click();
    await $('#remove').click();
    await $('#confirm').click();
    await $('#inspector').waitFor({state:'hidden'});
    assert.deepEqual(api.writes.map(([path])=>path),['pause','resume','recheck','recheck','remove'].map(a=>prefix+a));
  });
  await example('virtual list, sorting, keyboard, themes and mobile navigation',async(p,$,api)=>{
    assert.ok(await $('#rows tr').count()<50);
    await $('[data-sort=title]').click();
    await $('#rows button').first().press('End');
    assert.equal(await $('#name').textContent(),api.items.at(-1).name);
    await p.keyboard.press('ArrowUp');
    assert.equal(await $('#name').textContent(),api.items.at(-2).name);
    await p.keyboard.press('/');
    await $('#q').fill('Lab 10 ·');
    assert.equal(await $('#matches').textContent(),'1');
    await $('#q').press('Escape');
    await $('#theme').click();
    assert.equal(await $('html').getAttribute('data-theme'),'dark');
    await p.setViewportSize({width:320,height:640});
    await $('.record').first().press('ArrowDown');
    await p.keyboard.press('Enter');
    await $('#tab0').press('End');
    assert.equal(await $('#tab3').getAttribute('aria-selected'),'true');
    await $('#back').click();
    await $('#menu').click();
    await $('[data-filter=stop]').click();
    assert.match(await $('.record').first().innerText(),/Paused/);
    assert.equal(await p.evaluate(()=>document.body.scrollWidth),320);
  },{n:1000});
  await example('mobile details, no demand, scoped pause and drawer storage totals',async(p,$,api)=>{
    api.items[0].interested=0;
    api.items[0].peer_list[0].interested=false;
    api.items[0].up_rate=0;
    await $('#menu').click();
    await $('#storage').click();
    assert.match(await $('#dialog').innerText(),/Cache misses/);
    await p.keyboard.press('Escape');
    await $('[data-filter=seed]').click();
    await $('.record').first().click();
    await p.getByText('No interested peers').waitFor();
    await $('[data-jump="1"]').click();
    assert.match(await $('.peer-list').innerText(),/Not interested/);
    await $('#act').click();
    await p.getByText('No matching transfers').waitFor();
    await $('#clear').click();
    await $('.record').first().click();
    await $('#more').click();
    assert.equal(await $('#dialog').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    await p.keyboard.press('Escape');
    await $('#back').click();
    await $('#add').click();
    assert.equal(await $('#dialog').evaluate(el=>el.scrollWidth-el.clientWidth),0);
  },{width:320,height:640,n:2});
  await example('web seeds follow the selected torrent and download mode',async(p,$,api)=>{
    await $('#add').click();
    await $('[name=metadata]').fill('/tmp/volcanic-glass.torrent');
    await $('[name=root]').fill('/tmp/slides');
    const mirror=$('[name=web_seed]');
    assert.ok(await mirror.isDisabled()&&await mirror.isHidden());
    await $('[name=mode]').selectOption('download');
    assert.ok(await mirror.isVisible()&&!await mirror.isChecked());
    await mirror.check();
    await $('[name=mode]').selectOption('seed');
    assert.ok(await mirror.isDisabled()&&!await mirror.isChecked());
    await $('[name=mode]').selectOption('download');
    await mirror.check();
    await $('[name=metadata]').fill('/tmp/survey.torrent');
    assert.ok(!await mirror.isChecked());
    await mirror.check();
    if(process.env.REVIEW)await $('#dialog').screenshot({path:'build/web-review/download.png'});
    await $('#import .primary').click();
    await $('#notice').waitFor();
    assert.equal(api.writes[0][1].web_seed,true);
    Object.assign(api.items[0],{private_torrent:false,web_seed:true,web_seed_bytes:524288,web_seed_requests:4,
      web_seed_failures:1,web_seed_mirrors:2,web_seed_https:1,web_seed_status:hostile,peers:0,peer_list:[],state:'downloading',
      reason:'Fetching a byte range from a web seed.'});
    await p.getByText('Inspect sources',{exact:true}).click();
    await p.getByText('Web seeds',{exact:true}).waitFor();
    assert.equal(await $('#x').count(),0);
    assert.ok((await $('.tracker').innerText()).includes(hostile));
    assert.match(await $('.tracker').innerText(),/1 HTTPS · 1 HTTP/);
    assert.match(await $('.tracker').innerText(),/Mirrors: 2 · Requests: 4 · Failures: 1/);
    await $('#add').click();
    await $('[name=mode]').selectOption('download');
    assert.ok(!await mirror.isChecked());
  });
  await example('a magnet requires a peer and resets every file-specific source',async(p,$,api)=>{
    const magnet='magnet:?xt=urn:btih:'+'1b'.repeat(20)+'&dn=Elevation%20survey&tr=http%3A%2F%2F127.0.0.1%3A2';
    const meta=$('[name=metadata]'),peer=$('[name=connect]'),node=$('[name=dht]');
    const mirror=$('[name=web_seed]'),tracker=$('[name=announce]'),pex=$('[name=pex]');
    await $('#add').click();
    await meta.fill('/tmp/old.torrent');
    await $('[name=root]').fill('/tmp/receiver');
    await $('[name=mode]').selectOption('download');
    await mirror.check();
    await tracker.check();
    await pex.check();
    await peer.fill('127.0.0.1:6888');
    await node.fill('127.0.0.1:7444');
    await meta.fill(magnet);
    for(const field of [mirror,tracker]){
      assert.ok(await field.isHidden()&&await field.isDisabled());
      assert.equal(await field.isChecked(),false);
    }
    assert.equal(await pex.isChecked(),false);
    assert.equal(await node.inputValue(),'');
    assert.equal(await peer.inputValue(),'');
    await $('#import .primary').click();
    assert.ok(await peer.evaluate(el=>el.required&&el===document.activeElement));
    assert.equal(api.writes.length,0);
    await $('[name=mode]').selectOption('seed');
    await $('[name=mode]').selectOption('download');
    assert.ok(await mirror.isDisabled());
    await meta.fill('/tmp/new.torrent');
    assert.ok(await tracker.isEnabled()&&await mirror.isEnabled());
    assert.ok(!await peer.evaluate(el=>el.required));
    await meta.fill(magnet+'&dn='+'ø'.repeat(16400));
    await peer.fill('127.0.0.1:4444');
    await $('#import .primary').click();
    assert.match(await $('#import [role=alert]').innerText(),/32 KiB/);
    assert.equal(api.writes.length,0);
    await meta.fill('  '+magnet+'  ');
    await peer.fill('[::1]:49160');
    await node.fill('[::1]:6881');
    await pex.check();
    assert.equal(await $('#dialog').evaluate(el=>el.scrollWidth-el.clientWidth),0);
    if(process.env.REVIEW){
      await meta.evaluate(el=>el.scrollLeft=0);
      await $('#dialog').screenshot({path:'build/web-review/magnet-narrow.png'});
    }
    api.error='The peer did not supply valid public metadata for this magnet link.';
    api.swarm={interface:'lo',interface_status:'bound'};
    await $('#swarm').waitFor();
    let release;
    api.holdWrite=new Promise(resolve=>release=resolve);
    await $('#import .primary').click();
    try{
      await $('#import .primary').filter({hasText:'Resolving'}).waitFor();
      assert.equal(await $('#swarm').textContent(),'');
      assert.ok(await $('#connection').isHidden());
    }finally{release()}
    api.swarm.interface_status='held';
    await $('#swarm strong').waitFor();
    assert.equal(await $('#import [role=alert]').innerText(),api.error);
    assert.ok(await peer.isEnabled()&&await meta.isEnabled());
    assert.ok(await tracker.isDisabled()&&await mirror.isDisabled());
    assert.equal(await peer.inputValue(),'[::1]:49160');
    assert.equal(await pex.isChecked(),true);
    assert.deepEqual(api.writes,[['/v1/transfers',{
      metadata:magnet.split('&')[0],root:'/tmp/receiver',mode:'download',connect:'[::1]:49160',
      dht:'[::1]:6881',pex:true,announce:false,web_seed:false
    }]]);
    api.error=null;
    await $('#import .primary:enabled').click();
    await $('#notice').waitFor();
    assert.equal(api.writes.length,2);
    assert.ok(!await p.evaluate(()=>JSON.stringify(sessionStorage).includes('magnet:')));
    assert.equal(p.url(),origin+'/');
  },{width:320,height:680,n:0});
  await example('only magnet identities reach the daemon, including conflicting and encoded topics',async(p,$,api)=>{
    const topic='xt=urn:btih:'+'ab'.repeat(20);
    const v2='xt=urn:btmh:1220'+'cd'.repeat(32);
    const other='xt=urn:btih:'+'ef'.repeat(20);
    await $('#add').click();
    await $('[name=root]').fill('/tmp/data');
    const submit=async uri=>{
      await $('[name=metadata]').fill(uri);
      await $('[name=connect]').fill('127.0.0.1:4444');
      await $('#import .primary').click();
    };
    for(const bad of ['tr=ignored','%78t=urn%3Abtmh%3A1220abcd&'+topic,topic+'#ignored',
                       topic+'&xt=%zz',topic+'&a=b'.repeat(128)]){
      await submit('magnet:?'+bad);
      assert.match(await $('#import [role=alert]').innerText(),/BTIH or BTMH/);
      assert.equal(api.writes.length,0);
    }
    const encoded=v2.replace('xt=','%78%74=').replaceAll(':','%3a');
    await submit(`magnet:?tr=&${topic}&${encoded}&dn=ignored&%74r=${'a'.repeat(4097)}&${other}&xt=urn:other:x`);
    await $('#notice').waitFor();
    assert.equal(api.writes.length,1);
    assert.equal(api.writes[0][1].metadata,`magnet:?${topic}&${v2}&${other}`);
  });
  await example('DHT requires a specific, valid node and displays verified observations',async(p,$,api)=>{
    await $('#add').click();
    const node=$('[name=dht]');
    assert.equal(await node.inputValue(),'');
    await $('[name=metadata]').fill('/tmp/source.torrent');
    await $('[name=root]').fill('/tmp/root');
    for(const bad of ['localhost:5123','[::1]:65536','127.0.0.1:0','127.0.0.1:001']){
      await node.fill(bad);
      await $('#import .primary').click();
      assert.equal(api.writes.length,0);
      assert.match(await $('#import [role=alert]').innerText(),/DHT node/);
      assert.equal(await node.evaluate(el=>document.activeElement===el),true);
    }
    await node.fill('127.0.0.1:6881');
    await $('[name=metadata]').fill('/tmp/other.torrent');
    assert.equal(await node.inputValue(),'');
    await node.fill('[::1]:60123');
    await $('#import .primary').click();
    await $('#notice').waitFor();
    assert.equal(api.writes[0][1].dht,'[::1]:60123');
    Object.assign(api.items[0],{private_torrent:false,tracker_status:'Discovery off',pex:false,dht:true,dht_queries:5,dht_replies:3,
      dht_timeouts:2,dht_dials:1,dht_status:hostile});
    await $('.record').first().click();
    await $('#tab2').click();
    await p.getByText('DHT',{exact:true}).waitFor();
    assert.equal(await $('#x').count(),0);
    const detail=await $('.tracker').innerText();
    assert.ok(detail.includes(hostile));
    assert.match(detail,/Queries: 5 · Replies: 3/);
    assert.doesNotMatch(detail,/Discovery off/);
    assert.equal(await $('.tracker h3+p').first().textContent(),'Off');
    assert.match(detail,/Timeouts: 2 · Connection attempts: 1/);
    assert.ok(!detail.includes('[::1]:60123'));
    assert.equal(await $('#panel').evaluate(el=>el.scrollWidth-el.clientWidth),0);
  },{width:320,height:640,n:1});
  await example('IPv6 peer, tracker opt-in and viewer credential changes',async(p,$,api)=>{
    await $('#add').click();
    await $('[name=metadata]').fill('/tmp/source.torrent');
    await $('[name=root]').fill('/tmp/root');
    await $('[name=connect]').fill('[::1]:65001');
    await $('[name=dht]').fill('[::1]:49001');
    await $('[name=announce]').check();
    await $('[name=pex]').check();
    if(process.env.REVIEW)await $('#dialog').screenshot({path:'build/web-review/add.png'});
    await $('#import .primary').click();
    await $('#notice').waitFor();
    assert.equal(api.writes[0][1].announce,true);
    assert.equal(api.writes[0][1].pex,true);
    Object.assign(api.items[0],{private_torrent:false,pex:true,pex_received:4,pex_sent:3,pex_dials:2,
      dht:true,dht_queries:5,dht_replies:4,dht_dials:1,dht_timeouts:1,dht_status:'Announce confirmed',
      web_seed:true,web_seed_bytes:524288,web_seed_requests:4,web_seed_mirrors:2,web_seed_failures:0,web_seed_status:'Download complete'});
    await $('#tab2').click();
    await p.getByText('Peer exchange · On').waitFor();
    assert.match(await $('.tracker').innerText(),/4 updates received · 3 sent/);
    assert.match(await $('.tracker').innerText(),/2 connection attempts/);
    if(process.env.REVIEW)await $('#inspector').screenshot({path:'build/web-review/pex.png'});
    assert.equal(api.writes[0][1].connect,'[::1]:65001');
    await $('#session').click();
    await $('#auth input').fill(viewer);
    await $('#auth .primary').click();
    await $('#viewer').waitFor();
    assert.ok(await $('#add').isDisabled());
    await $('#more').click();
    assert.ok(await $('#remove').isDisabled());
    await p.keyboard.press('Escape');
    await p.evaluate(()=>document.querySelector('#act').onclick());
    assert.equal(api.writes.length,1);
    api.reject=true;
    api.revoke=true;
    await $('#auth [role=alert]').waitFor();
    assert.equal(await p.evaluate(()=>sessionStorage.length),0);
    assert.equal(await $('#rows [data-row]').count(),0);
    await $('#auth input').fill(token);
    await $('#auth .primary').click();
    await $('#add:enabled').waitFor();
    assert.ok(await $('#viewer').isHidden());
  });
  await example('download waiting for an unchoke is independent of upload interest',async(p,$,api)=>{
    Object.assign(api.items[1],{down_rate:0,up_rate:1024,interested:0,reason:'Waiting for a peer with a missing piece to unchoke us.'});
    await $('#rows button').nth(1).click();
    await p.getByText('Waiting to download',{exact:true}).waitFor();
    assert.equal(await $('.finding p').innerText(),api.items[1].reason);
    assert.equal(await $('.finding p').count(),1);
    Object.assign(api.items[1],{reason:'Uploading verified pieces while waiting for more data.',
      io:{pending_bytes:0,buffered_bytes:0,pending_proofs:0,reads:0,unread_bytes:0,writes:0,uncommitted_bytes:0}});
    await p.getByText('Uploading verified pieces',{exact:true}).waitFor();
  });
  await example('a late viewer rejection cannot clear the new operator session',async(p,$,api)=>{
    // Delay the old response even if the request has been canceled. The session
    // guard must also work when a transport has already received the response.
    await p.evaluate(()=>{
      const send=window.fetch;
      window.fetch=async(...args)=>{
        const response=await send(...args);
        if(response.status===401){
          await new Promise(resolve=>{window.releaseRejectedRead=resolve});
        }
        return response;
      };
    });
    await $('#session').click();
    await $('#auth input').fill(viewer);
    await $('#auth .primary').click();
    await $('#viewer').waitFor();
    api.reject=api.revoke=true;
    await p.waitForFunction(()=>!!window.releaseRejectedRead);
    await $('#viewer button').click();
    await $('#auth input').fill(token);
    await $('#auth .primary').click();
    await $('#add:enabled').waitFor();
    await p.evaluate(()=>window.releaseRejectedRead());
    await p.waitForResponse(r=>r.url().endsWith('/v1/snapshot')&&r.status()===200);
    assert.ok(await $('#viewer').isHidden());
    assert.ok(await $('#add').isEnabled());
    assert.ok(await $('#dialog').isHidden());
  });
  await example('daemon selects the finding and a local inspection target for duplex traffic',async(p,$,api)=>{
    const row=api.items[1];
    Object.assign(row,{heading:'Receiving data',inspect:'peers',upload_state:'reading',up_rate:0,
      reason:'Receiving blocks and verifying each finished piece. Reading and checking data for upload.',
      io:{pending_bytes:16384,buffered_bytes:0,pending_proofs:0,reads:1,unread_bytes:32768,writes:0,uncommitted_bytes:0}});
    await $('#rows button').nth(1).click();
    await p.getByText('Receiving data',{exact:true}).waitFor();
    await p.getByText(row.reason,{exact:true}).waitFor();
    assert.equal(await $('.finding button').getAttribute('data-jump'),'1');
    assert.match(await $('.io-observation').innerText(),/1 read, 32.0 KiB left/);
    row.heading=hostile;
    row.inspect='files';
    await p.getByText(hostile,{exact:true}).waitFor();
    assert.equal(await $('#x').count(),0);
    assert.equal(await $('.finding button').getAttribute('data-jump'),'3');
    row.inspect='other';
    await $('#connection').getByText(/Cannot read daemon snapshot/).waitFor();
    assert.ok(await $('#act').isDisabled());
  });
  await example('upload demand, storage waits and transport progress across widths',async(p,$,api)=>{
    const row=api.items[0];
    assert.ok(await $('.io-observation').isHidden());
    const io={pending_bytes:49152,buffered_bytes:0,pending_proofs:1,reads:1,unread_bytes:262144,
      writes:0,uncommitted_bytes:0,request_age_ms:0,oldest_read_ms:57,upload_age_ms:null};
    Object.assign(row,{io,pending:3,up_rate:0,reason:'Reading and checking data for upload.'});
    Object.assign(row.peer_list[0],{pending:3,pending_bytes:49152,up_rate:0});
    const details=$('.io-observation');
    await p.getByText('Reading for upload',{exact:true}).waitFor();
    assert.match(await details.innerText(),/1 read, 256 KiB left · 48.0 KiB queued · 1 proof/);
    assert.match(await details.innerText(),/oldest read 57 ms ago · request 0 ms ago/);
    assert.doesNotMatch(await details.innerText(),/upload .* ago|verified read/);
    await $('#storage').click();
    assert.match(await $('#dialog').innerText(),/Upload queue\s+48.0 KiB/);
    assert.match(await $('#dialog').innerText(),/Pending reads\s+1 · 256 KiB left/);
    await p.keyboard.press('Escape');
    for(const [width,height] of [[1280,800],[820,1180],[761,740],[320,640]]){
      await p.setViewportSize({width,height});
      if(width===320){
        await $('#theme').evaluate(b=>b.click());
        await $('.record').first().click();
      }
      await details.waitFor();
      assert.ok(await $('#panel').evaluate(el=>el.scrollWidth===el.clientWidth));
      if(process.env.REVIEW)await $('#inspector').screenshot({path:`build/web-review/io-${width}.png`});
    }
    const jump=$('.finding button');
    await jump.focus();
    Object.assign(io,{buffered_bytes:8192,reads:0,unread_bytes:0,read_age_ms:72234,upload_age_ms:2500});
    row.reason='Waiting for the local transport to accept more upload data.';
    await p.getByText('Waiting for transport',{exact:true}).waitFor();
    assert.match(await details.innerText(),/48.0 KiB queued \(8.0 KiB buffered\)/);
    assert.match(await details.innerText(),/upload 2 s ago · verified read 1 min ago/);
    assert.doesNotMatch(await details.innerText(),/oldest read/);
    assert.ok(await jump.evaluate(el=>el===document.activeElement));
    await p.keyboard.press('Enter');
    await $('.peer-list').getByText(/3 pending \(48.0 KiB\)/).waitFor();
    await $('#tab0').click();
    Object.assign(row,{state:'downloading',pending:0,peers:0,peer_list:[],private_torrent:false,web_seed:true,
      web_seed_status:'All mirrors failed verification',web_seed_requests:1,web_seed_failures:1,web_seed_mirrors:1,web_seed_bytes:0,
      reason:'Checking and saving received pieces before sharing them.'});
    Object.assign(io,{writes:2,uncommitted_bytes:2097152,oldest_write_ms:918,buffered_bytes:0,pending_bytes:0,pending_proofs:0});
    await p.getByText('Saving pieces',{exact:true}).waitFor();
    assert.equal(await jump.getAttribute('data-jump'),'3');
    assert.match(await details.innerText(),/2 writes, 2.0 MiB to commit/);
    assert.match(await details.innerText(),/oldest write 918 ms/);
    io.buffered_bytes=49;
    await $('#connection').getByText(/Cannot read daemon snapshot/).waitFor();
    assert.ok(await $('#act').isDisabled());
  });
  await example('peer transports, observations and missing samples across widths',async(p,$,api)=>{
    const row=api.items[0],older=row.peer_list[0];
    const utp={...older,transport:'utp',protocol:'v2',utp_rtt_us:18700,utp_window:24576,
      retransmissions:1,utp_payload_limit:600,address:'[::1]:49101',pending:3,pending_bytes:49152,up_rate:7654321};
    const tcp={...older,transport:'tcp',protocol:'v1',direction:'outbound',source:'dht',
      address:'127.0.0.1:49102',retransmissions:0,utp_rtt_us:0};
    row.private_torrent=false;
    row.peer_list=[utp,tcp,older];
    row.peers=row.interested=row.unchoked=3;
    row.pending=3;
    await $('#tab1').click();
    await $('.subtable').getByText('18.7 ms RTT · 1 retry').waitFor();
    assert.match(await $('.subtable tbody tr').first().innerText(),/µTP · v2 · DATA ≤ 600 B/);
    assert.match(await $('.subtable tbody tr').first().innerText(),/48.0 KiB/);
    assert.equal(await $('.subtable [title="Congestion window: 24.0 KiB"]').count(),1);
    assert.match(await $('.subtable tbody tr').nth(1).innerText(),/TCP · v1/);
    assert.match(await $('.subtable tbody tr').nth(1).innerText(),/outbound · DHT/);
    assert.doesNotMatch(await $('.subtable tbody tr').nth(1).innerText(),/RTT|retr|DATA/);
    assert.doesNotMatch(await $('.subtable tbody tr').last().innerText(),/TCP|µTP|RTT|retry/);
    for(const [width,height] of [[1280,800],[761,740],[320,640]]){
      await p.setViewportSize({width,height});
      if(width===320){
        await $('#theme').evaluate(b=>b.click());
        await $('#inspector').waitFor({state:'hidden'});
        await $('.record').first().click();
        await $('#tab1').click();
        await $('.peer-list').getByText(/18.7 ms RTT/).waitFor();
        assert.match(await $('.peer-list').innerText(),/DATA ≤ 600 B/);
        assert.match(await $('.peer-list').innerText(),/Congestion window: 24.0 KiB/);
        assert.match(await $('.peer-list').innerText(),/outbound · DHT/);
      }
      assert.ok(await $('#panel').evaluate(el=>el.scrollWidth<=el.clientWidth));
      if(process.env.REVIEW)await $('#inspector').screenshot({path:`build/web-review/peers-${width}.png`});
    }
  });
  if(process.env.REVIEW)await example('render review',async(p,$,api)=>{
    for(const [width,height] of [[1280,800],[320,640]]){
      await p.setViewportSize({width,height});
      if(width===320){await $('#theme').evaluate(b=>b.click());await $('.record').first().click()}
      await p.screenshot({path:`build/web-review/${width}.png`});
    }
  });
});
