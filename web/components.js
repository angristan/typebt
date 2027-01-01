function setTheme(isDark){
  document.documentElement.dataset.theme=isDark?'dark':'light';
  $('#theme').innerHTML=icon(isDark?'sun':'moon');
  const label=isDark?'Switch to light mode':'Switch to dark mode';
  $('#theme').setAttribute('aria-label',label);
  $('#theme').title=label;
}
function renderFilters(){
  const totals={all:data.length};
  for(const t of data){
    const id=state(t);
    totals[id]=(totals[id]??0)+1;
  }
  const item=(id,title,symbol)=>{
    const total=observed===null?'—':count(totals[id]??0);
    return `<button data-filter="${id}"${filter===id?' aria-current="true"':''}>${icon(symbol,17)}<span>${title}</span><span class="count">${total}</span></button>`;
  };
  update($('#filters'),Object.entries(views).map(([k,[label,glyph]])=>item(k,k==='issue'?'Needs attention':label,glyph)).join(''));
}
// Patch matching nodes in place so polls don't interrupt keyboard, pointer,
// text selection, native scroll positions or a scrub in progress.
function update(element,html){
  const next=element.cloneNode(false);
  next.innerHTML=html;
  function patch(parent,source){
    for(let i=0;i<source.childNodes.length;i++){
      const child=parent.childNodes[i],fresh=source.childNodes[i];
      if(!child){parent.append(fresh.cloneNode(true));continue}
      if(child.isEqualNode(fresh))continue;
      if(child.nodeName!==fresh.nodeName){child.replaceWith(fresh.cloneNode(true));continue}
      if(child.nodeType===Node.TEXT_NODE){child.data=fresh.data;continue}
      for(const attr of child.getAttributeNames())if(!fresh.hasAttribute(attr))child.removeAttribute(attr);
      for(const attr of fresh.attributes)
        if(child.getAttribute(attr.name)!==attr.value)child.setAttribute(attr.name,attr.value);
      patch(child,fresh);
    }
    while(parent.childNodes.length>source.childNodes.length)parent.lastChild.remove();
  }
  patch(element,next);
}
function renderRates(){
  const points=samples(null);
  const peak=Math.max(1,...points.flatMap(p=>p?[p.up,p.down]:[]))*1.12;
  const shape=(key,sign)=>{
    let path='',line='';
    points.forEach((point,i)=>{
      if(!point)return;
      const x=3*i,y=(32+sign*point[key]/peak*30).toFixed(2);
      line+=`${points[i-1]?'L':'M'}${x} ${y}h1`;
      path+=`M${x} 32V${y}h3V32Z`;
    });
    return `<g class="${key}"><path d="${path}" fill="currentColor" fill-opacity=".09"/><path d="${line}" fill="none" stroke="currentColor" stroke-width="1.5" vector-effect="non-scaling-stroke"/></g>`;
  };
  const total=(key,label)=>`<div class="rate-line"><span class="${key}">${icon(key,15)}</span>${label}<b>${observed===null?'—':rate(points.at(-1)[key])}</b></div>`;
  update($('#rates'),`<div class="rate-key">All transfers<span title="Seconds observed in the last minute">${points.filter(Boolean).length}/60 s</span></div>
    <svg class="overview" width="100%" height="64" viewBox="0 0 180 64" preserveAspectRatio="none" role="img" aria-label="Session rates over 60 seconds. Upload above, download below. Shared peak scale."><path d="M0 32H180" stroke="currentColor" opacity=".25"/>${shape('up',-1)}${shape('down',1)}</svg>
    ${total('up','Up')}${total('down','Down')}
    <div class="rate-actions">
    <button id="limits" ${limits?'':'hidden'} aria-haspopup="dialog">Speed limits<span>${limits?.upload_kib_s?'<span class="up">'+icon('up',15)+'<span class="sr">Upload capped</span></span>':''}${limits?.download_kib_s?'<span class="down">'+icon('down',15)+'<span class="sr">Download capped</span></span>':''}${icon('chevron',14)}</span></button>
    <button id="storage" ${observed===null?'disabled':''} aria-label="Storage activity for all transfers" aria-haspopup="dialog">Storage activity ${icon('chevron',14)}</button></div>`);
  $('#limits').onclick=speedLimits;
  $('#storage').onclick=storageSummary;
}
const statusCell=t=>`<span class="status ${state(t)}">${icon(statusInfo(t)[1],15)}${statusInfo(t)[0]}</span>`;
const entryIcon=t=>icon(t.kind||'disc',16);
function meter(t) {
  return `<span class="meter ${state(t)}" aria-hidden="true"><i style="width:${t.progress}%"></i></span>`;
}
function speed(t,key){
  const v=t[key];
  return `<span class="${v?key:'inactive'}">${v?rate(v):running(t)?'0 B/s':'—'}</span>`;
}
function renderHeaders(){
  update($('#cols'),columns.map(([key,label])=>`<th scope="col" class="c-${key}"${key===sortKey?` aria-sort="${dir===1?'ascending':'descending'}"`:''}><button data-sort="${key}" aria-label="Sort by ${label}">${label}${key===sortKey?icon(dir===1?'up':'down',12):['up','down','title'].includes(key)?icon('sort',14):''}</button></th>`).join(''));
}
const port=$('#scroller');
const rowHeight=()=>narrow.matches?74:42;
const rowTarget=(id=selected)=>$(narrow.matches?`#records [data-row="${id}"]`:`#rows [data-row="${id}"] button`);
let firstRendered=0,endRendered=0;
let renderedNarrow=narrow.matches;
let topRecord=null,lastWindow=null;
function rememberPosition(){
  if(!port.clientHeight || renderedNarrow!==narrow.matches)return;
  const at=port.scrollTop/rowHeight();
  topRecord={id:shown[Math.floor(at)]?.id,fraction:at%1};
}
function restorePosition(record){
  if(!record || !port.clientHeight)return;
  const index=shown.findIndex(t=>t.id===record.id);
  if(index<0)return;
  port.scrollTop=Math.round((index+record.fraction)*rowHeight());
  renderWindow();
}

// A label or version change alone doesn't affect either library layout.
function sameCells(t,old){
  return t===old||(t.id===old.id&&t.title===old.title&&t.kind===old.kind&&t.state===old.state&&
    t.size===old.size&&selectedBytes(t)===selectedBytes(old)&&!!t.selection===!!old.selection&&
    t.progress===old.progress&&progress(t)===progress(old)&&t.peers===old.peers&&
    t.down===old.down&&t.up===old.up&&t.ratio===old.ratio);
}
// Render only the current range and a small buffer. A selected transfer stays
// in the inspector while the operator scrolls through a different part of the list.
function renderWindow(force=false,reveal=false){
  const small=narrow.matches;
  if(!force && small!==renderedNarrow)return;
  renderedNarrow=small;
  rememberPosition();
  const height=rowHeight();
  const windowSize=Math.ceil(port.clientHeight/height)+1;
  const index=reveal?shown.findIndex(t=>t.id===selected):-1;
  const first=reveal?Math.max(0,index-Math.floor(windowSize/2)):Math.max(0,Math.floor(port.scrollTop/height));
  if(!force && (!port.clientHeight || (
    (firstRendered===0 || first>=firstRendered+3) &&
    (endRendered===shown.length || first+windowSize<=endRendered-3)
  )))return;
  const start=Math.min(Math.max(0,shown.length-windowSize-12),Math.max(0,first-10));
  const end=Math.min(shown.length,start+windowSize+20);
  firstRendered=start;endRendered=end;
  const items=shown.slice(start,end);
  const current=items.some(t=>t.id===selected)?selected:shown[Math.min(first,shown.length-1)]?.id;
  // A poll can update history and the inspector without changing any list cells.
  if(!reveal&&lastWindow?.small===small&&lastWindow.start===start&&lastWindow.total===shown.length&&
    lastWindow.current===current&&lastWindow.selected===selected&&lastWindow.expanded===expanded&&
    items.length===lastWindow.items.length&&items.every((t,i)=>sameCells(t,lastWindow.items[i])))return;
  lastWindow={small,start,total:shown.length,current,selected,expanded,items};
  const old=port.querySelector('[data-row]:focus-within')?.dataset.row;
  const before=height*start,after=height*(shown.length-end);
  if(small){
    const records=$('#records');
    records.style.paddingBlock=`${before}px ${after}px`;
    update(records,items.map((t,i)=>`<div role="listitem" aria-posinset="${start+i+1}" aria-setsize="${shown.length}">
      <button class="record" tabindex="${current===t.id?0:-1}" data-row="${t.id}" aria-controls="inspector">
      <strong>${esc(t.title)}</strong><span>${state(t)==='get'?`<span class="status get">${icon('down',15)}<span class="sr">Downloading </span>${rate(t.down)}</span>`:statusCell(t)}<span>${progress(t)}</span><span class="rec-rate">${mobileRate(t)}</span></span>${icon('chevron',16)}
      </button></div>`).join(''));
  }else{
    const pressed=t=>t.id===selected&&expanded;
    const space=px=>px?`<tr class="spacer" aria-hidden="true"><td style="height:${px}px"></td></tr>`:'';
    $('.transfers').setAttribute('aria-rowcount',shown.length+1);
    update($('#rows'),space(before)+items.map((t,i)=>`<tr data-row="${t.id}" aria-rowindex="${start+i+2}" class="${pressed(t)?'selected':''}">
      <td class="c-title"><button title="${esc(t.title)}" aria-pressed="${pressed(t)}" aria-controls="inspector" tabindex="${current===t.id?0:-1}">${entryIcon(t)}<span>${esc(t.title)}</span></button></td>
      <td class="c-size" title="${count(selectedBytes(t))} bytes${t.selection?` selected of ${count(t.size)}`:''}">${bytes(selectedBytes(t))}</td><td class="c-progress"${t.selection?' title="Progress of required pieces"':''}><div>${meter(t)}<span>${progress(t)}</span></div></td>
      <td class="c-state">${statusCell(t)}</td><td class="c-peers">${t.peers}</td>
      <td class="c-down">${speed(t,'down')}</td><td class="c-up">${speed(t,'up')}</td><td class="c-ratio" title="Uploaded / downloaded: ${ratio(t)}">${ratio(t)}</td>
    </tr>`).join('')+space(after));
  }
  if(reveal){
    port.scrollTop=first*height;
    rememberPosition();
  }
  if(old) (rowTarget(old)||rowTarget(current))?.focus({preventScroll:true});
}
// Deltas replace rows in place and full snapshots replace the array. Reuse an
// unfiltered title order only while every name still matches its sorted slot.
let titleOrder=null;
function libraryRows(){
  const byTitle=sortKey==='title'&&filter==='all'&&!$('#q').value.trim();
  if(byTitle&&titleOrder?.source===data&&titleOrder.dir===dir&&
    titleOrder.indices.every((index,i)=>data[index].title===shown[i].title))
    return titleOrder.indices.map(index=>data[index]);
  const rows=visible();
  titleOrder=byTitle?{source:data,dir,indices:rows.map(t=>positions.get(t.id))}:null;
  return rows;
}
function renderLibrary(reveal=false){
  const key=document.activeElement.dataset?.sort;
  shown=libraryRows();
  if(!selectedItem())selected=shown[0]?.id??null;
  const title=filter==='all'?'Transfers':filter==='issue'?'Needs attention':views[filter]?.[0]??filter;
  $('#scope').textContent=title;
  $('#scope').title=title;
  const matches=observed===null?'':count(shown.length);
  if($('#matches').textContent!==matches)$('#matches').textContent=matches;
  $('#q').placeholder=filter==='all'?'Search transfers':`Search ${title.toLowerCase()}`;
  $('#q').setAttribute('aria-label',`Search ${title.toLowerCase()} by name${transferLabels?' or label':''}`);
  $('#q').title=transferLabels?'Use label:NAME for an exact match or label: for unlabelled transfers.':'';
  renderHeaders();
  if(key) $(`[data-sort="${key}"]`).focus({preventScroll:true});
  $('#empty').hidden=!!shown.length;
  const empty=!data.length;
  $('#empty strong').textContent=empty?(observed===null?'Local session':'No transfers yet'):'No matching transfers';
  $('#clear').hidden=empty;
  const hint=transferLabels?'Try another name or label. Use label: to find unlabelled transfers.':'Try another name or clear the search and filters.';
  $('#empty-copy').textContent=empty?(observed===null?'Connect to the local daemon to see transfers.':readOnly?'An operator can add a torrent from the local daemon.':'Add a torrent using paths on the local daemon.'):$('#q').value.trim()?hint:'There are no transfers in this view.';
  document.body.classList.toggle('empty',!shown.length);
  renderWindow(true,reveal);
}
port.addEventListener('scroll',()=>renderWindow(),{passive:true});
new ResizeObserver(()=>renderWindow()).observe(port);
function mobileRate(t){
  const active=running(t)||t.up>0;
  return `<span class="${active&&t.up?'up':'inactive'}">${icon('up',14)}<span class="sr">Upload </span>${active?rate(t.up||0):'—'}</span>`;
}
function elapsed(ms){
  if(ms<1000)return `${ms} ms`;
  if(ms<60000)return `${Math.floor(ms/1000)} s`;
  if(ms<3600000)return `${Math.floor(ms/60000)} min`;
  if(ms<86400000)return `${Math.floor(ms/3600000)} h`;
  return `${Math.floor(ms/86400000)} d`;
}
function workDetails(t){
  const io=t.io;
  if(!io)return '';
  const work=[],ages=[];
  if(io.reads)work.push(`${count(io.reads)} ${io.reads===1?'read':'reads'}, ${bytes(io.unread_bytes)} left`);
  if(io.writes)work.push(`${count(io.writes)} ${io.writes===1?'write':'writes'}, ${bytes(io.uncommitted_bytes)} to commit`);
  if(io.pending_bytes)work.push(`${bytes(io.pending_bytes)} queued${io.buffered_bytes?` (${bytes(io.buffered_bytes)} buffered)`:''}`);
  if(io.pending_proofs)work.push(`${count(io.pending_proofs)} ${io.pending_proofs===1?'proof':'proofs'}`);
  if(io.reads&&io.oldest_read_ms!=null&&!/oldest read/i.test(t.reason))ages.push(['Oldest read',io.oldest_read_ms]);
  if(io.writes&&io.oldest_write_ms!=null)ages.push(['Oldest write',io.oldest_write_ms]);
  if(io.request_age_ms!=null&&!/last upload request/i.test(t.reason))ages.push(['Request',io.request_age_ms]);
  if(io.upload_age_ms!=null)ages.push(['Upload',io.upload_age_ms]);
  if(io.read_age_ms!=null)ages.push(['Verified read',io.read_age_ms]);
  const queue=work.length?`<div>${work.map(item=>`<span>${item}</span>`).join(' · ')}</div>`:'';
  const times=ages.length?`<small>At last sample: ${ages.map(([label,ms])=>`<span>${label.toLowerCase()} ${elapsed(ms)} ago</span>`).join(' · ')}</small>`:'';
  return queue+times;
}
function labelsBody(t){
  if(!transferLabels)return '';
  const names=t.labels.map(name=>`<bdi>${esc(name)}</bdi>`).join(', ');
  return `<div class="labels"><span>Labels</span><div>${names||'<em>No labels</em>'}</div>
    ${readOnly?'':`<button class="link" id="edit-labels" aria-label="Edit labels" aria-haspopup="dialog" aria-disabled="${!canLabel(t)}">Edit</button>`}</div>`;
}
function reasonBody(t){
  const [title,action,target]=explain(t);
  return `<div class="finding"><h3>${esc(title)}</h3>
    <p>${esc(t.reason)||`${count(t.verified_pieces)} of ${count(requiredPieces(t))} ${t.selection?'required ':''}pieces verified.`}</p>
    ${t.can_select_files?'<p>File selection locks permanently on resume or recheck.</p>':''}
    <div class="io-observation">${t.upload_limited||t.download_limited?`<div>Session limit: ${[t.upload_limited&&'upload',t.download_limited&&'download'].filter(Boolean).join(' and ')}</div>`:''}${workDetails(t)}</div>
    <button class="link with-icon" data-jump="${target}">${action}${icon('right',15)}</button>${locationBody(t)}${labelsBody(t)}</div>`;
}
const priorityOptions=t=>t.can_select_files?[...priorities,'skip']:priorities;
function filePriority(f,index,t){
  if(f.skipped&&!t.can_select_files)return '<b class="skipped">Skipped</b>';
  if(!f.priority)return '';
  return `<select aria-label="Priority for ${esc(f.path)}" data-priority="${index}" data-version="${t.priority_version}" data-value="${f.priority}">
    ${priorityOptions(t).map(value=>`<option value="${value}">${value[0].toUpperCase()+value.slice(1)}</option>`).join('')}
  </select>`;
}
function selectionSummary(t){
  const s=t.selection;
  if(!s&&!t.can_select_files)return t.priority_version?
    '<p class="checkpoint">Priority changes download order. All files still download. Verified pieces and work in progress are kept.</p>':'';
  const picked=bytes(selectedBytes(t)),total=bytes(t.size);
  const amount=picked===total?picked:`${picked} of ${total}`;
  const totals=s?`<b>${amount} selected · ${count(s.skipped_files)} skipped</b><br>Progress includes whole pieces shared with skipped files. `:'';
  const hint=t.can_select_files?(readOnly?'':'Use Skip to omit files. Keep at least one non-empty file. ')+
    'Selection locks permanently on resume or recheck.':
    'Selection locked.'+(t.priority_version?' Priority changes download order only.':'');
  return `<p class="checkpoint">${totals}${hint}</p>`;
}
function filesBody(t){
  const {offset,files,error,ready}=filePage;
  const size=128;
  const end=Math.min(offset+size,t.file_count);
  const step=(title,index,disabled=false)=>`<button class="control" data-offset="${index}" ${disabled||!online?'disabled':''}>${title}</button>`;
  return `<div class="files">
    <div class="piece-meta"><b>${count(t.verified_pieces)} of ${count(requiredPieces(t))} ${t.selection?'required ':''}pieces verified</b>
      <span>${bytes(t.verified_bytes)} of ${bytes(requiredBytes(t))} · ${progress(t)}</span></div>
    ${meter(t)}
    ${t.reused_pieces===undefined?'':`<p class="checkpoint">Reused ${count(t.reused_pieces)} ${t.reused_pieces===1?'piece':'pieces'} (${bytes(t.reused_bytes)}) from checkpoint.</p>`}
    ${selectionSummary(t)}
    ${t.file_count>size?`<div class="file-nav"><span role="status">Files ${count(offset+1)}–${count(end)} of ${count(t.file_count)}</span>
      ${step('Previous',Math.max(0,offset-size),!offset)}
      ${step('Next',end,end>=t.file_count)}</div>`:''}
    <div role="status">${error?`<p role="alert">${esc(error)} ${step('Retry',offset)}</p>`:
      ready&&!staleTransfer(t.id)?'':`<p>${!online?'Reconnect to load files.':files?'Refreshing files…':'Loading files…'}</p>`}</div>
    ${!files?'':
      !files.length?'<p>No files reported.</p>':
      `<ul class="file-rows">${files.map((f,i)=>`<li><span><bdi>${esc(f.path)}</bdi>
        <small>${f.padding?'Padding · ':''}Offset ${count(f.offset)} B</small></span>
        <span title="${f.length} bytes">${bytes(f.length)}</span>${filePriority(f,offset+i,t)}</li>`).join('')}</ul>`}
  </div>`;
}
function peerTransport(p){
  const name={tcp:'TCP',utp:'µTP'}[p.transport];
  const version=p.protocol;
  if(!name)return version||'—';
  const limit=p.transport==='utp'&&p.utp_payload_limit?` · DATA ≤ ${count(p.utp_payload_limit)} B`:'';
  return (version?`${name} · ${version}`:name)+limit;
}
function peerTiming(p){
  if(p.transport!=='utp')return '';
  const parts=[];
  if(p.utp_rtt_us)parts.push(`${p.utp_rtt_us<1000?p.utp_rtt_us+' µs':(p.utp_rtt_us/1000).toFixed(1)+' ms'} RTT`);
  if(p.retransmissions!=null)parts.push(`${count(p.retransmissions)} ${p.retransmissions===1?'retry':'retries'}`);
  return parts.join(' · ');
}
function peerRoute(p){
  if(p.direction==='inbound'||!p.source)return p.direction;
  const via={direct:'direct',pex:'PEX',dht:'DHT',tracker:'tracker'}[p.source];
  return via?`${p.direction} · ${via}`:p.direction;
}
function peersBody(t){
  const peers=t.peer_list;
  if(!peers.length)return `<div class="blank"><h3>${t.peers?'No peer details':'No connected peers'}</h3><p>${esc(t.reason)}</p></div>`;
  const limited=flag=>flag?' · Limited':'';
  const slot=p=>p.waiting_for_slot?'Queued':p.unchoked?'Open':'Closed';
  const downloadWait=p=>p.waiting_for_buffer?'Waiting for a buffer':p.waiting_for_unchoke?'Waiting for unchoke':'';
  const headers=['Peer','Transport','Interested','Slot','Pending','Download','Upload'];
  const windowText=p=>p.transport==='utp'&&p.utp_window?`Congestion window: ${bytes(p.utp_window)}`:'';
  return `<table class="subtable"><caption class="sr">Connected peers</caption><thead><tr>${headers.map(h=>`<th scope="col">${h}</th>`).join('')}</tr></thead><tbody>${peers.map(p=>`<tr>
    <td><bdi>${esc(p.address)}</bdi><small>${peerRoute(p)}</small></td>
    <td title="${windowText(p)}">${peerTransport(p)}<small>${peerTiming(p)}</small></td>
    <td>${p.interested?'Yes':'No'}</td><td>${slot(p)}</td><td>${count(p.pending)}${p.pending_bytes?`<small>${bytes(p.pending_bytes)}</small>`:''}</td>
    <td>${rate(p.down_rate)}${limited(p.download_limited)}<small>${bytes(p.downloaded)} total</small>${downloadWait(p)?`<small>${downloadWait(p)}</small>`:''}</td>
    <td>${rate(p.up_rate)}${limited(p.upload_limited)}<small>${bytes(p.uploaded)} total</small></td></tr>`).join('')}</tbody></table>
    <div class="peer-list">${peers.map(p=>`<div>
      <bdi>${esc(p.address)}</bdi> · ${peerRoute(p)}<br>${peerTransport(p)}${peerTiming(p)?` · ${peerTiming(p)}`:''}
      ${windowText(p)?`<br>${windowText(p)}`:''}
      <br>${p.interested?'Interested':'Not interested'} · Slot ${slot(p).toLowerCase()} · ${count(p.pending)} pending${p.pending_bytes?` (${bytes(p.pending_bytes)})`:''}
      <br>↓ ${rate(p.down_rate)}${limited(p.download_limited)} · ${bytes(p.downloaded)} downloaded
      ${downloadWait(p)?`<br>${downloadWait(p)}`:''}
      <br>↑ ${rate(p.up_rate)}${limited(p.upload_limited)} · ${bytes(p.uploaded)} uploaded</div>`).join('')}</div>`;
}
function sourcesBody(t){
  const pex=t.pex===undefined?'Not reported':t.pex?'On':'Off';
  return `<div class="tracker"><div>
    <h3>Tracker status</h3><p>${t.tracker_status==='Discovery off'?'Off':esc(t.tracker_status)||'No status reported.'}</p>
    <dl><dt>Trackers</dt><dd>${t.tracker_count}</dd>
    <dt>Successes / failures</dt><dd>${count(t.tracker_success)} / ${count(t.tracker_failure)}</dd>
    <dt>Private torrent</dt><dd>${t.private_torrent?'Yes':'No'}</dd>
    <dt>Listen port</dt><dd>${t.listen_port||'—'}</dd></dl></div>
    <div><h3>Peer exchange · ${pex}</h3>
    ${t.pex?`<p>${count(t.pex_received)} updates received · ${count(t.pex_sent)} sent<br>${count(t.pex_dials)} connection attempts</p>`:''}
    ${t.dht?`<h3>DHT</h3><p>${esc(t.dht_status)}</p>
      <p>Queries: ${count(t.dht_queries)} · Replies: ${count(t.dht_replies)}<br>Timeouts: ${count(t.dht_timeouts)} · Connection attempts: ${count(t.dht_dials)}</p>`:''}
    </div>
    ${t.web_seed?`<div><h3>Web seeds</h3><p>${esc(t.web_seed_status)} · ${bytes(t.web_seed_bytes)} received</p>
      ${t.web_seed_https===undefined?'':`<p>${count(t.web_seed_https)} HTTPS · ${count(t.web_seed_mirrors-t.web_seed_https)} HTTP</p>`}
      <p>Mirrors: ${count(t.web_seed_mirrors)} · Requests: ${count(t.web_seed_requests)} · Failures: ${count(t.web_seed_failures)}</p></div>`:''}
    </div>`;
}
function activityChart(t){
  const points=chartPoints(t);
  const coverage=points.filter(Boolean).length;
  const tracks=[
    ['peers','Connected',v=>v],['want','Interested',v=>v],
    ...(daemonHistory?[['requests','Requests',count]]:[]),
    ['down','Download',rate],['up','Upload',rate]
  ];
  const row=([key,label,fmt])=>{
    const values=points.map(p=>p?.[key]);
    const peak=Math.max(...points.map(p=>p?.[key==='want'?'peers':key]??0));
    const traffic=key==='up'||key==='down';
    const nonzero=(v,i)=>v>0||(traffic&&points[i]?.[key==='up'?'uploaded':'downloaded']>0);
    const bars=values.map((v,i)=>{
      if(v===undefined)return '';
      const active=nonzero(v,i);
      const h=active?Math.max(2,Math.round(v/Math.max(1,peak)*25)):1;
      const gap=key==='peers'||key==='want'||narrow.matches?0:1.6;
      return `<rect class="${active?'':'zero'}" x="${i*10+gap/2}" y="${26-h}" width="${10-gap}" height="${h}"/>`;
    }).join('');
    const title=key==='requests'?'Accepted upload requests per interval. ':'';
    const scale=coverage?(traffic&&peak===0&&values.some(nonzero)?'&lt;1 B/s':fmt(peak)):'—';
    return `<span class="track-key" title="${title}Scale: 0 to ${scale}">${label}</span>
      <svg class="track ${key}" viewBox="0 0 600 26" preserveAspectRatio="none" shape-rendering="crispEdges" aria-hidden="true">${bars}</svg>
      <output aria-live="off" data-read="${key}">—</output>`;
  };
  const maxUp=Math.max(...points.map(p=>p?.up??0));
  const peak=!coverage?'—':maxUp===0&&points.some(p=>p?.uploaded)?'&lt;1 B/s':rate(maxUp);
  const live=online&&(!daemonHistory||activityPage?.status==='ready');
  return `<div class="trace${daemonHistory?' recorded':''}">
    <div class="trace-head"><b>${daemonHistory?'Daemon history':'Peer activity · This tab'}</b><span>↑ Peak ${peak}<span class="sep"> · </span><span id="age" title="Observations in the last minute"></span></span></div>
    <div class="lanes">
      ${tracks.map(row).join('')}
      <div class="cursor-area">
        <div class="cursor"></div>
        <input type="range" min="0" max="59" value="59" aria-label="Inspect a second of transfer activity" ${daemonHistory?'aria-describedby="sample-note"':''} id="scrub">
      </div>
      <div class="axis"><span>−60s</span><span>−45s</span><span>−30s</span><span>−15s</span><span>${live?'Now':'Last'}</span></div>
    </div>
    ${daemonHistory?'<div id="sample-note"></div>':''}
  </div>`;
}
function bindHistory(t){
  const range=$('#scrub');
  if(!range)return;
  const points=chartPoints(t);
  const page=activityPage;
  function seek(i){
    range.value=i;
    // Closing a focused inspector fires blur after discarding its page.
    if(!range.isConnected||page!==activityPage)return;
    const p=points[i];
    const age=daemonHistory&&p?`${count(p.age_ms)} ms ago`:i===59?'Latest observation':`${59-i} s ago`;
    const n=points.filter(Boolean).length;
    $('#age').textContent=i===59?(daemonHistory?`${n} ${n===1?'sample':'samples'}`:`${n}/60 s`):p?age:'No data';
    $('.cursor').style.left=((i+.5)/60*100)+'%';
    for(const output of $$('[data-read]')){
      const key=output.dataset.read;
      output.textContent=!p?'—':['up','down'].includes(key)?historyRate(p,key):count(p[key]);
    }
    const requests=daemonHistory&&p?`, ${p.requests} new upload requests`:'';
    if(daemonHistory)$('#sample-note').textContent=sampleNote(p,i===59);
    range.setAttribute('aria-valuetext',!p?`${age}, no observation`:`${age}, ${p.peers} connected, ${p.want} interested${requests}, ${historyRate(p,'down')} download, ${historyRate(p,'up')} upload`);
  }
  const pointer=e=>{
    const r=range.getBoundingClientRect();
    seek(Math.max(0,Math.min(59,Math.floor((e.clientX-r.left)*60/r.width))));
  };
  range.oninput=()=>seek(+range.value);
  range.onpointermove=e=>{if(e.pointerType==='mouse' && !e.buttons)pointer(e)};
  range.onpointerleave=()=>{if(document.activeElement!==range)seek(59)};
  range.onblur=()=>seek(59);
  seek(+range.value);
}
