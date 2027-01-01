function renderInspector(){
  const t=selectedItem();
  const open=expanded && !!t && !document.body.classList.contains('empty');
  if(open&&view===0&&daemonHistory)syncActivity(t);
  else resetActivity();
  if(!open||view!==3||filePage?.id!==t.id)resetFiles();
  $('#inspector').hidden=!open;
  $('#location-editor')?.refresh?.();
  document.body.classList.toggle('detail',open);
  if(!open){
    if(observed===null){
      $('#name').textContent=$('#name').title='';
      $('#panel').replaceChildren();
      $('#compact-status').replaceChildren();
      $('.tabs').replaceChildren();
    }
    return;
  }
  if($('#name').textContent!==t.title)$('#name').textContent=t.title;
  $('#name').title=t.title;
  update($('#act'),t.paused?icon('play',15)+'Resume':icon('pause',15)+'Pause');
  $('#act').title=t.can_select_files?'Resume and lock file selection':'';
  transferControl(t);
  update($('#compact-status'),`${statusCell(t)}<span>${bytes(selectedBytes(t))}${t.selection?' selected':''} · ${progress(t)}</span><span>Ratio ${ratio(t)}</span>`);
  update($('.tabs'),tabs.map((label,i)=>`<button role="tab" id="tab${i}" aria-selected="${i===view}" tabindex="${i===view?0:-1}" aria-controls="panel" data-view="${i}">${label}${i===1?` <span>${t.peers}</span>`:''}</button>`).join(''));
  const panel=$('#panel');
  panel.setAttribute('aria-labelledby','tab'+view);
  panel.tabIndex=0;
  const context=t.id+':'+view;
  if(panel.dataset.context!==context){
    panel.scrollTop=0;panel.replaceChildren();panel.dataset.context=context;
  }
  if(view===3)syncFiles(t);
  update(panel,[
    t=>`<div class="activity">${reasonBody(t)}${activityChart(t)}</div>`,
    peersBody,sourcesBody,filesBody
  ][view](t));
  if(view===3){
    priorityControls();
    if(filePage.ready&&filePage.position){
      const {top,index}=filePage.position;
      panel.scrollTop=top;
      if(index&&document.activeElement===panel)
        panel.querySelector(`[data-priority="${index}"]`)?.focus({preventScroll:true});
      delete filePage.position;
    }
  }
  bindHistory(t);
  sizeGrip();
}
function setView(i){
  view=i;
  renderInspector();
  $('#tab'+i).focus({preventScroll:true});
}
function render(){
  renderFilters();
  renderRates();
  renderLibrary();
  controls();
  renderInspector();
}
// In a tall, single-column workspace keep the session totals in sight.
function placeRates(){
  const rates=$('#rates');
  if(tallTablet.matches)$('.library').append(rates);
  else $('.rail-end').prepend(rates);
}
function focusSelection(){
  if(!rowTarget()&&selectedItem()){
    const index=shown.findIndex(t=>t.id===selected);
    port.scrollTop=index*rowHeight();
    renderWindow(true);
  }
  const target=rowTarget()||(!$('#clear').hidden?$('#clear'):$('#menu').offsetWidth?$('#menu'):$('#session'));
  target.focus({preventScroll:true});
  const row=target.closest('[data-row]')??target;
  if(port.contains(row))row.scrollIntoView({block:'nearest'});
}
function choose(id,focus=true){
  selected=id;
  expanded=true;
  if(narrow.matches)view=0;
  lastWindow=null; // Selection and tab stops are patched directly below.
  for(const row of $$('#rows [data-row]')){
    const active=row.dataset.row===id;
    row.classList.toggle('selected',active);
    const button=row.querySelector('button');
    button.setAttribute('aria-pressed',active);
    button.tabIndex=active?0:-1;
  }
  renderInspector();
  if(!focus)return;
  if(narrow.matches)$('#name').focus();
  else focusSelection();
}
function closeInspector(){
  const anchor=topRecord;
  expanded=false;
  renderInspector();renderLibrary();
  if(narrow.matches)restorePosition(anchor);
  focusSelection();
}
function announce(message){
  const n=$('#notice');
  n.hidden=!message;
  n.textContent=message;
  if(message){
    const button=document.createElement('button');
    button.className='icon';button.setAttribute('aria-label','Dismiss message');button.innerHTML=icon('cross');
    button.onclick=()=>{announce('');if(narrow.matches&&expanded)$('#name').focus();else focusSelection()};
    n.append(button);
  }
}
function filterRows(){
  announce('');
  renderLibrary(true);renderInspector();
}
function setFilter(key){
  filter=key;view=0;
  if(narrow.matches)expanded=false;
  renderFilters();filterRows();
  if(drawer.matches) menu(false);
  else $(`[data-filter="${filter}"]`).focus({preventScroll:true});
}
function menu(open){
  document.body.classList.toggle('drawer-open',open);
  $('#rail').inert=drawer.matches&&!open;
  $('main').inert=open;
  $('#veil').hidden=!open;
  $('#menu').setAttribute('aria-expanded',open);
  if(open) $('#dismiss').focus();
  else if(drawer.matches) $('#menu').focus();
}
function showSearch(show){
  $('.toolbar').classList.toggle('searching',show);
  $('#toggle-search').setAttribute('aria-expanded',show);
  $('#toggle-search').setAttribute('aria-label',show?'Close search':'Search transfers');
  $('#toggle-search').innerHTML=icon(show?'cross':'search');
  if(show)$('#q').focus();
  else {
    $('#q').value='';filterRows();
    $('#toggle-search').focus();
  }
}
const dialog=$('#dialog');
function showDialog(title,content){
  dialog.innerHTML=`<div class="modal-head"><h2 id="modal-title">${title}</h2><button class="icon" aria-label="Close dialog" data-close>${icon('cross')}</button></div>${content}`;
  for(const b of dialog.querySelectorAll('[data-close]'))b.onclick=()=>dialog.close();
  controls();
  if(dialog.open)dialog.querySelector('[data-close]').focus();
  else dialog.showModal();
}
const stamp=()=>observed===null?'No observations':new Date(observed).toLocaleTimeString();
function canLabel(t){
  return transferLabels&&online&&!pending&&readOnly===false&&t&&!lockedLocation(t)&&!staleTransfer(t.id);
}
function editLabels(){
  const t=selectedItem();
  if(!canLabel(t)||dialog.open)return;
  const token=credential(),owner=session,version=t.action_version;
  showDialog('Edit labels',`<form id="label-editor">
    <bdi>${esc(t.title)}</bdi>
    <label>Labels<textarea rows="3" autocomplete="off" autocapitalize="off" spellcheck="false" aria-describedby="label-help" autofocus></textarea></label>
    <p id="label-help">Separate labels with commas. Use up to 8 unique labels, each 1–48 UTF-8 bytes. Leave blank to clear all labels.</p>
    <p role="status"></p><p role="alert"></p>
    <div class="modal-end"><button type="button" class="control" data-close>Cancel</button>
    <button class="primary" data-write>Save labels</button></div></form>`);
  const form=$('#label-editor'),field=form.querySelector('textarea'),save=form.querySelector('[data-write]');
  const alert=form.querySelector('[role=alert]'),note=form.querySelector('[role=status]');
  field.value=t.labels.join(', ');
  dialog.addEventListener('close',()=>{
    if(!dialog.open&&owner===session&&document.activeElement===document.body){
      if($('#inspector').hidden)focusSelection();
      else $('#name').focus({preventScroll:true});
    }
  },{once:true});
  let stale=false;
  form.refresh=()=>{
    const current=selectedItem();
    if(owner!==session||!token||credential()!==token||readOnly!==false||!transferLabels||
      current?.id!==t.id||current.action_version!==version||staleLabels.has(t.id))stale=true;
    const status=stale?'This edit is out of date. Reopen labels to review the current transfer.':
      pending?'Saving labels… Closing this dialog won’t cancel the change.':
      !online?'Waiting to reconnect…':'';
    if(note.textContent!==status)note.textContent=status;
    field.readOnly=pending||stale;
    save.disabled=stale||!canLabel(current);
    form.querySelector('[data-close]').textContent=pending||stale?'Close':'Cancel';
  };
  form.refresh();
  field.oninput=()=>{alert.textContent=''};
  field.onkeydown=e=>{
    if(e.key==='Enter'&&!e.isComposing){e.preventDefault();form.requestSubmit()}
  };
  form.onsubmit=e=>{
    e.preventDefault();
    if(!dialog.open||!form.isConnected)return;
    form.refresh();
    if(save.disabled)return;
    if(field.value.length>398||utf8.encode(field.value).length>398){
      alert.textContent='Use up to 8 labels of 48 UTF-8 bytes each.';field.focus();return;
    }
    const labels=field.value===''?[]:field.value.split(/ *, */);
    const error=labelError(labels);
    if(error){alert.textContent=error;field.focus();return}
    if(labels.join(',')===t.labels.join(',')){dialog.close();return}
    field.focus();
    mutate('labels',t,{labels,version});
  };
}
function speedLimits(){
  if(!limits)return;
  const opened=limits;
  const editable=readOnly===false;
  const formatted=value=>value?`${count(value)} KiB/s`:'Unlimited';
  showDialog('Speed limits',`<form id="speed">
    <p>All transfers share these limits.</p>
    <div id="current-limits"></div>
    ${editable?`<div class="endpoints">
      <label>Upload (KiB/s)<input id="upload-limit" inputmode="numeric" autocomplete="off" aria-describedby="limit-range" value="${opened.upload_kib_s}" autofocus></label>
      <label>Download (KiB/s)<input id="download-limit" inputmode="numeric" autocomplete="off" aria-describedby="limit-range" value="${opened.download_kib_s}"></label>
    </div><p id="limit-range">Use whole numbers up to ${count(maxLimit)}. Enter 0 in either field to remove that limit.</p>`:''}
    <p class="limit-help">TypeBT paces the start of each upload block and each new download request, including web seed ranges. Existing requests can finish, so short bursts are normal. Control traffic is exempt.</p>
    <p role="status"></p><p role="alert"></p>
    <div class="modal-end"><button type="button" class="control" data-close>${editable?'Cancel':'Done'}</button>
    ${editable?'<button class="primary" data-write>Save limits</button>':''}</div></form>`);
  const form=$('#speed'),save=form.querySelector('[data-write]');
  const fields=[...form.querySelectorAll('input')];
  const alert=form.querySelector('[role=alert]');
  // Refresh the observation independently of the draft and its original version.
  form.refresh=()=>{
    update($('#current-limits'),limits?
      `<span>↑ Upload: <b>${formatted(limits.upload_kib_s)}</b></span><span>↓ Download: <b>${formatted(limits.download_kib_s)}</b></span>`:'');
    const status=!limits?'Speed limits unavailable.':
      pending?'Saving limits… Closing this dialog won’t cancel the change.':
      !online?'Showing the last snapshot. Waiting to reconnect…':
      !editable?'':readOnly?'Viewer access only.':
      limits.version!==opened.version?'Limits changed. Reopen to edit the latest values.':
      awaitingLimits?'Waiting for updated limits…':'';
    const note=form.querySelector('[role=status]');
    if(note.textContent!==status)note.textContent=status;
    if(save)save.disabled=!!status;
    if(editable)form.querySelector('[data-close]').textContent=pending?'Close':'Cancel';
    for(const field of fields)field.readOnly=pending||readOnly!==false;
  };
  form.refresh();
  form.oninput=()=>{alert.textContent=''};
  form.onsubmit=e=>{
    e.preventDefault();
    if(!save||save.disabled||!dialog.open)return;
    for(const field of fields){
      if(!/^\d+$/.test(field.value)||!validLimit(Number(field.value))){
        alert.textContent=`Enter a whole number from 0 to ${count(maxLimit)}.`;
        field.focus();
        return;
      }
    }
    const [upload_kib_s,download_kib_s]=fields.map(field=>Number(field.value));
    if(upload_kib_s===opened.upload_kib_s&&download_kib_s===opened.download_kib_s){
      dialog.close();
      return;
    }
    mutate('limits',null,{upload_kib_s,download_kib_s,version:opened.version});
  };
}
function storageSummary(){
  const total=key=>sum(data,t=>t[key]);
  const queued=key=>sum(data,t=>t.io?.[key]??0);
  const queues=data.some(t=>t.io)?`
    <dt>Upload queue</dt><dd>${bytes(queued('pending_bytes'))}</dd>
    <dt>Buffered for transport</dt><dd>${bytes(queued('buffered_bytes'))}</dd>
    <dt>Proof requests</dt><dd>${count(queued('pending_proofs'))}</dd>
    <dt>Pending reads</dt><dd>${count(queued('reads'))} · ${bytes(queued('unread_bytes'))} left</dd>
    <dt>Pending writes</dt><dd>${count(queued('writes'))} · ${bytes(queued('uncommitted_bytes'))}</dd>`:'';
  showDialog('Storage activity',`<div class="storage-summary">
    <p>All transfers · Snapshot at ${esc(stamp())}</p>
    <dl><dt>Uploaded</dt><dd>${bytes(total('uploaded'))}</dd>
    <dt>Downloaded</dt><dd>${bytes(total('downloaded'))}</dd>
    <dt>Bytes read</dt><dd>${bytes(total('read_bytes'))}</dd>
    <dt>Cache hits</dt><dd>${count(total('cache_hits'))}</dd>
    <dt>Cache misses</dt><dd>${count(total('cache_misses'))}</dd>
    <dt>Reads for uploads</dt><dd>${bytes(total('seed_read_bytes'))}</dd>${queues}
    <dt>Pending uploads</dt><dd>${count(total('pending'))}</dd>
    <dt>Outstanding downloads</dt><dd>${count(total('outstanding'))}</dd></dl>
    <p>Totals include only transfers in this session. File reads may be served by the operating system’s cache.</p>
    <div class="modal-end"><button class="control" data-close>Done</button></div></div>`);
}
function about(){
  showDialog('Local session',`<p>${online?`Snapshot ${sequence} · ${esc(stamp())}`:'Disconnected'}</p>
    <p>Local lab only. The token stays in this tab’s session storage.</p>
    <form id="auth" autocomplete="off">
      <label>Daemon token<input type="password" autocomplete="off" spellcheck="false" required pattern="[0-9a-fA-F]{64}" title="64 hexadecimal characters"></label>
      <p role="alert"></p>
      <div class="modal-end">${credential()?'<button type="button" class="control" id="forget">Forget token</button>':''}<button class="primary">Connect</button></div>
    </form>
    <dl class="shortcuts"><dt>Search</dt><dd><kbd>/</kbd></dd><dt>Move selection</dt><dd><kbd>↑</kbd> <kbd>↓</kbd></dd><dt>Open or close</dt><dd><kbd>Enter</kbd> <kbd>Esc</kbd></dd></dl>
    ${transferLabels?'<p>Search by name or label. Use label:NAME for an exact, case-sensitive label or label: for unlabelled transfers.</p>':''}
    <p>Scrub the last minute to read each observation. Blank intervals have no data. Peer counts share a scale; each rate uses its own peak.</p>`);
  const input=$('#auth input');
  if(!online)$('#auth [role=alert]').textContent=authError;
  $('#auth').onsubmit=e=>{
    e.preventDefault();
    try{sessionStorage.setItem('typebt.token',input.value)}
    catch{$('#auth [role=alert]').textContent='Allow session storage to connect.';return}
    input.value='';
    dialog.close();
    reconnect();
  };
  if($('#forget'))$('#forget').onclick=()=>{
    sessionStorage.removeItem('typebt.token');
    dialog.close();
    reconnect();
  };
  if(!credential()||readOnly)input.focus();
}
dialog.addEventListener('close',()=>{if(!dialog.open)dialog.replaceChildren()});
// Keep every supplied identity, including duplicates. The daemon must see
// conflicting topics and reject them. Never forward a tracker URL or name.
function magnetTopics(uri){
  if(!uri.startsWith('magnet:?')||uri.includes('#'))return null;
  const fields=uri.slice(8).split('&');
  if(fields.length>128)return null;
  const topics=[];
  try{
    for(const field of fields){
      const eq=field.indexOf('=');
      if(eq<0||decodeURIComponent(field.slice(0,eq))!=='xt')continue;
      const topic=decodeURIComponent(field.slice(eq+1));
      if(!/^urn:bt(?:ih|mh):/i.test(topic))continue;
      if(!/^urn:(?:btih:(?:[0-9a-f]{40}|[a-z2-7]{32})|btmh:1220[0-9a-f]{64})$/i.test(topic))return null;
      topics.push('xt='+topic);
    }
  }catch{return null}
  return topics.length?'magnet:?'+topics.join('&'):null;
}
function pauseOption(){
  const paused=$('#start-paused');
  if(!paused)return;
  const form=paused.form,hint=$('#pause-hint');
  const download=form.elements.mode.value==='download';
  paused.parentElement.hidden=!download||(!pausedImport&&!paused.checked);
  hint.hidden=!download||!paused.checked;
  if(hint.hidden)return;
  const message=!pausedImport?'Start paused is unavailable. Clear it to start downloading immediately.':
    (form.elements.metadata.value.trim().startsWith('magnet:')?'Fetch metadata now. ':'')+
    'Review files before starting. Resume to download.';
  if(hint.textContent!==message)hint.textContent=message;
}
function add(){
  showDialog('Add torrent',`<p>Use absolute paths inside the allowed root.</p>
    <form id="import" autocomplete="off">
      <label>Torrent path or magnet link<input name="metadata" required spellcheck="false" autocapitalize="off"></label>
      <label>Data root<input name="root" required spellcheck="false" autocapitalize="off"></label>
      <label>Mode<select name="mode"><option value="seed">Seed existing files</option><option value="download">Download to disk</option></select></label>
      <label class="announce" hidden><input type="checkbox" id="start-paused" aria-describedby="pause-hint">Start paused</label>
      <p class="hint" id="pause-hint" hidden></p>
      <div class="endpoints">
        <label><span id="peer-label">Local peer (optional)</span><input name="connect" placeholder="127.0.0.1:PORT" spellcheck="false" aria-describedby="source-hint"></label>
        <label>DHT node (optional)<input name="dht" placeholder="127.0.0.1:PORT" spellcheck="false"></label>
      </div>
      <label class="announce"><input name="announce" type="checkbox">Announce to loopback trackers</label>
      <label class="announce"><input name="pex" type="checkbox">Exchange peers with connected clients</label>
      <label class="announce" hidden><input name="web_seed" type="checkbox" disabled>Use HTTP web seeds from this torrent</label>
      <p class="hint" id="source-hint" role="status">Private torrents use trackers only. Leave both addresses blank.</p>
      <p role="alert"></p>
      <div class="modal-end"><button type="button" class="control" data-close>Cancel</button><button class="primary" data-write>Add torrent</button></div>
    </form>`);
  const form=$('#import');
  const {metadata,mode,connect,announce:tracker,web_seed:mirror}=form.elements;
  const peerLabel=$('#peer-label'),hint=$('#source-hint'),alert=form.querySelector('[role=alert]');
  const paused=$('#start-paused');
  const fileHint=hint.textContent;
  const magnet=()=>metadata.value.trim().startsWith('magnet:');
  function sources(){
    const link=magnet();
    pauseOption();
    connect.required=link;
    peerLabel.textContent=link?'Local peer (required)':'Local peer (optional)';
    tracker.disabled=tracker.parentElement.hidden=link;
    mirror.disabled=mirror.parentElement.hidden=link||mode.value!=='download';
    hint.textContent=link?'Public torrents only. TypeBT verifies metadata from this TCP peer and ignores tracker hints.':fileHint;
  }
  paused.onchange=pauseOption;
  metadata.focus();
  mode.onchange=()=>{
    mirror.checked=false;
    sources();
  };
  metadata.oninput=()=>{
    for(const key of ['connect','dht'])form.elements[key].value='';
    for(const key of ['announce','pex','web_seed'])form.elements[key].checked=false;
    alert.textContent='';
    sources();
  };
  form.onsubmit=async e=>{
    e.preventDefault();
    if(pending)return;
    const body=Object.fromEntries(new FormData(form));
    const link=magnet();
    if(link){
      const uri=body.metadata.trim();
      if(new TextEncoder().encode(uri).length>32768){
        alert.textContent='The magnet link exceeds 32 KiB. Remove extra parameters.';
        metadata.focus();
        return;
      }
      body.metadata=magnetTopics(uri);
      if(!body.metadata){
        alert.textContent='Enter a magnet link with a valid BTIH or BTMH identity.';
        metadata.focus();
        return;
      }
    }
    body.announce=!tracker.disabled&&tracker.checked;
    body.pex=form.elements.pex.checked;
    body.web_seed=!mirror.disabled&&mirror.checked;
    for(const key of ['connect','dht']){
      const port=/^(?:127\.0\.0\.1|\[::1\]):([1-9]\d{0,4})$/.exec(body[key]);
      if(body[key]&&(!port||Number(port[1])>65535)){
        const field=key==='connect'?'Local peer':'DHT node';
        alert.textContent=`${field}: use 127.0.0.1 or [::1] and a port from 1 to 65535.`;
        form.elements[key].focus();
        return;
      }
    }
    if(new TextEncoder().encode(JSON.stringify(body)).length>32768){
      alert.textContent='The import exceeds 32 KiB. Shorten the paths or remove extra magnet parameters.';
      metadata.focus();
      return;
    }
    const action=paused.checked&&mode.value==='download'?'paused':'add';
    if(action==='paused'&&!pausedImport){
      paused.focus();
      return;
    }
    if(!link)return mutate(action,null,body);
    const controller=new AbortController();
    const cancel=()=>{if(!dialog.open||!form.isConnected)controller.abort()};
    dialog.addEventListener('close',cancel);
    const fields=form.querySelectorAll('input:enabled,select:enabled');
    for(const field of fields)field.disabled=true;
    hint.textContent='Fetching and verifying metadata from the local peer…';
    form.querySelector('[data-close]').focus({preventScroll:true});
    try{await mutate(action,null,body,controller.signal)}
    finally{
      dialog.removeEventListener('close',cancel);
      for(const field of fields)field.disabled=false;
      if(form.isConnected&&dialog.open)sources();
    }
  };
}
function actions(){
  const t=selectedItem();
  if(!t)return;
  showDialog('Transfer actions',`<div class="storage-summary">
    <bdi>${esc(t.title)}</bdi>
    <div class="hash"><code>${t.id}</code><button class="link" id="copy">Copy hash</button></div>
    <p role="status"></p><p>Snapshot at ${esc(stamp())}</p>
    <dl><dt>Downloaded</dt><dd>${bytes(t.downloaded)}</dd>
    <dt>Uploaded</dt><dd>${bytes(t.uploaded)}</dd>
    <dt>Ratio (up / down)</dt><dd>${ratio(t)}</dd>
    <dt>Bytes read</dt><dd>${bytes(t.read_bytes)}</dd>
    <dt>Cache hits / misses</dt><dd>${count(t.cache_hits)} / ${count(t.cache_misses)}</dd>
    <dt>Reads for uploads</dt><dd>${bytes(t.seed_read_bytes)}</dd>
    <dt>Requests / canceled</dt><dd>${count(t.requests)} / ${count(t.canceled)}</dd>
    <dt>Pending uploads</dt><dd>${count(t.pending)}</dd>
    <dt>Outstanding downloads</dt><dd>${count(t.outstanding)}</dd>
    <dt>Piece length</dt><dd>${bytes(t.piece_length)}</dd>
    <dt>Hash failures</dt><dd>${count(t.hash_failures)}</dd></dl></div>
    ${t.can_select_files?'<p>Rechecking permanently locks the file selection.</p>':''}
    <p role="alert"></p><div class="modal-end"><button class="control" id="recheck" data-write>Recheck</button>
    <button class="control danger" id="remove" data-write>Remove…</button></div>`);
  const status=dialog.querySelector('[role=status]');
  $('#copy').onclick=async()=>{
    try{await navigator.clipboard.writeText(t.id);status.textContent='Hash copied.'}
    catch{status.textContent='Clipboard unavailable. Select the hash to copy it.'}
  };
  $('#recheck').onclick=()=>mutate('recheck',t);
  $('#remove').onclick=()=>{
    showDialog('Remove from session?',`<p><bdi>${esc(t.title)}</bdi></p><code>${t.id}</code>
      <p>Only this session entry will be removed. Files on disk will be kept.</p>
      <p role="alert"></p><div class="modal-end"><button class="control" data-close>Cancel</button>
      <button class="primary" id="confirm" data-write>Remove entry</button></div>`);
    $('#confirm').onclick=()=>mutate('remove',t);
  };
}
const grip=$('.grip');
const bounds=()=>{
  const css=getComputedStyle($('#inspector'));
  return [parseFloat(css.minHeight),parseFloat(css.maxHeight)];
};
function sizeGrip(height){
  if(narrow.matches||$('#inspector').hidden)return;
  const [lo,hi]=bounds();
  if(height!==undefined) $('#inspector').style.setProperty('--height',Math.max(lo,Math.min(height,hi))+'px');
  const current=$('#inspector').offsetHeight;
  grip.setAttribute('aria-valuenow',Math.round(Math.max(0,Math.min(1,(current-lo)/Math.max(1,hi-lo)))*100));
  grip.setAttribute('aria-valuetext',`${current} pixels`);
}
grip.onpointerdown=e=>{
  if(e.button!==0)return;
  grip.setPointerCapture(e.pointerId);
  grip.onpointermove=ev=>sizeGrip(innerHeight-ev.clientY);
};
grip.onlostpointercapture=()=>{grip.onpointermove=null};
grip.onkeydown=e=>{
  if(!['ArrowUp','ArrowDown','Home','End'].includes(e.key))return;
  e.preventDefault();
  const [lo,hi]=bounds();
  sizeGrip(e.key==='Home'?lo:e.key==='End'?hi:$('#inspector').offsetHeight+(e.key==='ArrowUp'?24:-24));
};
grip.ondblclick=()=>{$('#inspector').style.removeProperty('--height');sizeGrip()};
$('#filters').onclick=e=>{const b=e.target.closest('[data-filter]');if(b)setFilter(b.dataset.filter)};
$('#q').oninput=filterRows;
$('#clear').onclick=()=>{$('#q').value='';setFilter('all');focusSelection()};
$('#session').onclick=about;
$('.session-inline').onclick=about;
$('#add').onclick=add;
$('#menu').onclick=()=>menu(true);
$('#dismiss').onclick=$('#veil').onclick=()=>menu(false);
$('#toggle-search').onclick=()=>showSearch(!$('.toolbar').classList.contains('searching'));
$('#theme').onclick=()=>{manualTheme=true;setTheme(document.documentElement.dataset.theme!=='dark')};
dark.onchange=e=>{if(!manualTheme)setTheme(e.matches)};
drawer.onchange=()=>{if(document.body.classList.contains('drawer-open'))menu(false);else $('#rail').inert=drawer.matches};
let focusedRow=null;
port.addEventListener('focusin',event=>{
  focusedRow=event.target.closest('[data-row]')?.dataset.row??null;
});
port.addEventListener('focusout',()=>{
  if(renderedNarrow===narrow.matches)focusedRow=null;
});
narrow.onchange=()=>{
  const anchor=topRecord;
  const restoreFocus=focusedRow;
  const fromDetails=!narrow.matches&&expanded;
  expanded=!narrow.matches;
  const active=narrow.matches&&!!$('#q').value;
  $('.toolbar').classList.toggle('searching',active);
  $('#toggle-search').setAttribute('aria-expanded',active);
  $('#toggle-search').setAttribute('aria-label',active?'Close search':'Search transfers');
  $('#toggle-search').innerHTML=icon(active?'cross':'search');
  lastWindow=null;
  $('#records').replaceChildren();$('#rows').replaceChildren();
  render();
  if(fromDetails&&selectedItem())renderWindow(true,true);
  else restorePosition(anchor);
  if(restoreFocus)rowTarget(restoreFocus)?.focus({preventScroll:true});
};
window.addEventListener('resize',()=>sizeGrip());
$('#cols').onclick=e=>{
  const b=e.target.closest('[data-sort]');
  if(!b)return;
  const k=b.dataset.sort;
  dir=sortKey===k?-dir:['title','state'].includes(k)?1:-1;
  sortKey=k;
  port.scrollTop=0;
  renderLibrary();
};
$('#scroller').onclick=e=>{const row=e.target.closest('[data-row]');if(row)choose(row.dataset.row)};
$('#rows').onkeydown=$('#records').onkeydown=e=>{
  if(!['ArrowUp','ArrowDown','Home','End'].includes(e.key))return;
  e.preventDefault();
  const list=shown,active=e.target.closest('[data-row]').dataset.row;
  const i=list.findIndex(t=>t.id===active);
  if(!list.length)return;
  const idx=e.key==='Home'?0:e.key==='End'?list.length-1:i+(e.key==='ArrowDown'?1:-1);
  const id=list[Math.max(0,Math.min(list.length-1,idx))].id;
  if(narrow.matches){
    selected=id;
    renderWindow(true);
    focusSelection();
  }else choose(id);
};
$('#more').onclick=actions;
$('#act').onclick=()=>{
  const t=selectedItem();
  if(t)mutate(t.paused?'resume':'pause',t);
};
$('#collapse').onclick=$('#back').onclick=closeInspector;
$('.tabs').onclick=e=>{const b=e.target.closest('[data-view]');if(b)setView(+b.dataset.view)};
$('.tabs').onkeydown=e=>{
  if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
  e.preventDefault();
  setView(e.key==='Home'?0:e.key==='End'?tabs.length-1:(view+(e.key==='ArrowLeft'?-1:1)+tabs.length)%tabs.length);
};
$('#panel').onchange=e=>{
  const field=e.target.closest('[data-priority]');
  if(!field)return;
  const t=selectedItem(),index=Number(field.dataset.priority),priority=field.value;
  field.value=field.dataset.value;
  if(dialog.open||!canPrioritize(t)||field.dataset.version!==t.priority_version||field.disabled||
    field.getAttribute('aria-disabled')!=='false'||priority===field.value)return;
  const file=filePage.files[index-filePage.offset];
  if(!file?.priority||file.priority!==field.dataset.value||file.padding||!file.length||
    (file.skipped&&!t.can_select_files)||!priorityOptions(t).includes(priority))return;
  mutate('priority',t,{index,priority,version:t.priority_version});
};
$('#panel').onclick=e=>{
  if(e.target.closest('#location'))return openLocation();
  if(e.target.closest('#edit-labels'))return editLabels();
  const page=e.target.closest('[data-offset]');
  if(page)return loadFiles(Number(page.dataset.offset));
  const button=e.target.closest('[data-jump]');
  if(button)return setView(+button.dataset.jump);
};
document.addEventListener('keydown',e=>{
  if(dialog.open||e.altKey||e.ctrlKey||e.metaKey||e.defaultPrevented)return;
  if(document.body.classList.contains('drawer-open')){
    if(e.key==='Escape')menu(false);
    return;
  }
  if(e.key==='Escape'){
    if($('.toolbar').classList.contains('searching') && !narrow.matches && e.target!==$('#q'))$('.toolbar').classList.remove('searching');
    if(e.target===$('#q')){
      e.preventDefault();
      if($('#q').value){$('#q').value='';filterRows()}
      else if(narrow.matches)showSearch(false);
      else focusSelection();
    } else if(expanded)closeInspector();
    return;
  }
  if(e.key==='/'&&e.target!==$('#q')){
    e.preventDefault();
    if(narrow.matches&&expanded)closeInspector();
    showSearch(true);
  }
  if(e.key==='Enter'&&e.target===$('#q')&&selectedItem())choose(selected);
  if(e.key==='?'&&e.target!==$('#q'))about();
});
setTheme(dark.matches);
$('#rail').inert=drawer.matches;
placeRates();
tallTablet.onchange=placeRates;
