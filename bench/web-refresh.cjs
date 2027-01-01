'use strict';
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');
const html = fs.readFileSync('build/index.html','utf8');

async function run(browser,sort,changes){
  const page=await browser.newPage({offline:true,viewport:{width:1280,height:800}});
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  const origin='http://127.0.0.1:8000/';
  await page.route('**/*',route=>{
    if(route.request().url()===origin)return route.fulfill({contentType:'text/html',body:html});
    errors.push('Unexpected request');
    return route.abort();
  });
  await page.goto(origin);
  const ticks=30;
  await page.evaluate(async({sort,changes,ticks})=>{
    const hex=n=>n.toString(16).padStart(16,'0');
    const size=104857600,total=10000;
    // Coprime stride: daemon order differs from natural title order.
    const rows=Array.from({length:total},(_,i)=>({
      id:(i+1).toString(16).padStart(40,'0'),action_version:hex(i+1),
      name:`Archive ${i*7919%total}.iso`,state:'seeding',reason:'',private_torrent:true,
      file_count:1,files:[],files_deferred:true,piece_length:1048576,size,verified_bytes:size,
      verified_pieces:100,pieces:100,requests:0,canceled:0,seed_read_bytes:0,hash_failures:0,
      tracker_success:0,tracker_failure:0,connecting:0,unchoked:0,outstanding:0,
      uploaded:0,downloaded:size,up_rate:0,down_rate:0,peers:0,interested:0,pending:0,
      read_bytes:0,cache_hits:0,cache_misses:0,listen_port:6881,tracker_count:0,
      tracker_status:'Disabled',peer_list:[]
    }));
    const response=(n,transfers)=>JSON.stringify({
      sequence:n,observed_ms:1700000000000+n*1000,read_only:false,paused_import:true,
      transfer_count:total,cursor:hex(n),transfers,...(n>1?{base_cursor:hex(n-1),elapsed_ms:1000}:{})
    });
    let payload;
    sessionStorage.setItem('typebt.token','ab'.repeat(32));
    dialog.close();
    window.fetch=async(path,options)=>{
      if(path!==(cursor?`/v1/snapshot?since=${cursor}`:'/v1/snapshot')||options.method!=='GET')
        throw Error('Unexpected fetch');
      return new Response(payload);
    };
    async function refresh(body){
      payload=body;
      await poll();
      stopReading();
      void port.scrollHeight;
    }
    await refresh(response(1,rows));
    if(sort)$('[data-sort=title]').click();
    port.scrollTop=5000*rowHeight();
    renderWindow(true);
    const target=shown[5002];
    choose(target.id);
    const row=rows.find(t=>t.id===target.id);
    function body(n){
      const changed=[];
      for(let j=0;j<changes;j++){
        const source=j?rows[j*271]:row;
        changed.push({...source,up_rate:n*1024,uploaded:n*n*1024});
      }
      return response(n,changed);
    }
    for(let n=2;n<=61;n++)await refresh(body(n));
    const frames=Array.from({length:ticks},(_,i)=>body(i+62));
    const focus=changes?$('#q'):rowTarget();
    focus.focus({preventScroll:true});
    const top=port.scrollTop;
    const frame=()=>new Promise(resolve=>requestAnimationFrame(resolve));
    await frame();
    // Time only the running application; generate responses and verify outside the loop.
    const totals={};
    const order=window.libraryRows?'libraryRows':'visible';
    for(const key of ['accept',order,'renderWindow','renderFilters','renderInspector']){
      const fn=window[key];
      totals[key]=0;
      window[key]=(...args)=>{
        const start=performance.now();
        const result=fn(...args);
        totals[key]+=performance.now()-start;
        return result;
      };
    }
    window.measure=async()=>{
      const times=[];
      for(const body of frames){
        await frame();
        const start=performance.now();
        await refresh(body);
        times.push(performance.now()-start);
      }
      await frame();
      return {times,totals};
    };
    window.verify=async()=>{
      const last=61+ticks;
      if(!online||sequence!==last||cursor!==hex(last)||shown.length!==total||
        document.activeElement!==focus||!top||port.scrollTop!==top||selected!==row.id||
        !rowTarget()?.closest('tr').classList.contains('selected')||$('#name').textContent!==row.name||
        $('#age').textContent!=='60/60 s'||$('#inspector').hidden||
        $('[data-read=up]').textContent!==rate(changes?last*1024:0)||
        samples(null).at(-1).up!==changes*last*1024||
        shown.some((t,i)=>t.name!==(sort?`Archive ${i}.iso`:rows[i].name)))
        throw Error('Refresh lost data, order, history, focus or position');
      if(changes&&rowTarget().closest('tr').querySelector('.c-up').textContent!==rate(last*1024))
        throw Error('Stale visible rate');
      await refresh(response(last+1,[{...row,name:'A.iso',state:'paused'}]));
      if(shown[sort?0:5002].title!=='A.iso'||$('#name').textContent!=='A.iso'||
        $('[data-filter=stop] .count').textContent!=='1')throw Error('Stale title or filter');
      $('[data-filter=stop]').click();
      if(shown.length!==1||shown[0].id!==row.id)throw Error('Wrong paused transfer');
      // Exercise invalidation, including transitions away from the fast path.
      $('[data-filter=all]').click();
      const input=$('#q');
      input.focus();
      input.value='A.iso';
      input.dispatchEvent(new Event('input'));
      await refresh(response(last+2,[]));
      if(shown.length!==1||document.activeElement!==input||input.value!=='A.iso')
        throw Error('Search changed during refresh');
      input.value='';
      input.dispatchEvent(new Event('input'));
      $('[data-sort=title]').click();
      await refresh(response(last+3,[]));
      if(shown[sort?total-1:0].id!==row.id)throw Error('Incorrect sort direction');
      focusSelection();
      const next=shown[sort?total-2:1];
      rowTarget().dispatchEvent(new KeyboardEvent('keydown',{key:sort?'ArrowUp':'ArrowDown',bubbles:true}));
      await refresh(response(last+4,[]));
      if(selected!==next.id||rowTarget()!==document.activeElement||$('#name').textContent!==next.name)
        throw Error('Lost keyboard selection');
    };
  },{sort,changes,ticks});
  const cdp=await page.context().newCDPSession(page);
  await cdp.send('Performance.enable');
  const cpu=async()=>{
    const {metrics}=await cdp.send('Performance.getMetrics');
    return metrics.find(m=>m.name==='ThreadTime').value*1000;
  };
  const start=await cpu();
  const {times,totals}=await page.evaluate(()=>window.measure());
  const cpuMs=((await cpu())-start)/ticks;
  await page.evaluate(()=>window.verify());
  await page.close();
  if(errors.length)throw Error(errors.join('; '));
  times.sort((a,b)=>a-b);
  const round=x=>Number(x.toFixed(2));
  console.log(JSON.stringify({chromium:browser.version(),sort:sort?'title':'daemon',changes,ticks,
    median_ms:round((times[ticks/2-1]+times[ticks/2])/2),p95_ms:round(times[Math.ceil(ticks*0.95)-1]),cpu_ms:round(cpuMs),
    mean_ms:Object.fromEntries(Object.entries(totals).map(([k,v])=>[k,round(v/ticks)]))}));
}

(async()=>{
  const browser=await chromium.launch();
  try{
    for(const sort of [false,true])for(const changes of [0,10])await run(browser,sort,changes);
  }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
