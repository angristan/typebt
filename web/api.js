function credential(){
  try{
    const token=sessionStorage.getItem('typebt.token');
    return /^[a-f0-9]{64}$/i.test(token)?token:null;
  }catch{return null}
}
function staleTransfer(id){
  return staleLabels.has(id)||stalePriorities.has(id);
}
function transferControl(t){
  $('#act').disabled=!online||pending||readOnly!==false||!t||lockedLocation(t)||staleTransfer(t.id);
}
function controls(){
  pauseOption();
  priorityControls();
  transferControl(selectedItem());
  $('#viewer').hidden=readOnly!==true;
  for(const button of $$('#add,[data-write]'))button.disabled=!online||pending||readOnly!==false;
  $('#speed')?.refresh?.();
  $('#label-editor')?.refresh?.();
  $('#edit-labels')?.setAttribute('aria-disabled',String(!canLabel(selectedItem())));
  $('#location-editor')?.refresh?.();
  if(lockedLocation(selectedItem())||staleTransfer(selected))for(const button of $$('#recheck,#remove,#confirm'))button.disabled=true;
}
function connection(text,snapshot){
  const bar=$('#connection');
  bar.hidden=!text;
  update(bar,text?`<span>${esc(text)}</span><button class="link">Session</button>`:'');
  if(text)bar.querySelector('button').onclick=about;
  // Only a fresh authenticated observation can describe the swarm.
  const device=snapshot?.interface;
  let swarm='';
  if(!text&&typeof device==='string'&&device.trim()){
    const name=`<bdi>${esc(device)}</bdi>`;
    if(snapshot.interface_status==='bound')swarm=`Swarm bound to ${name}`;
    if(snapshot.interface_status==='held')
      swarm=`<strong>Swarm sockets closed.</strong> Retrying ${name} automatically on the same port. File operations still work.`;
  }
  update($('#swarm'),swarm);
}
class ApiError extends Error {
  constructor(message,status){
    super(message);
    this.status=status;
  }
}
async function request(path,method,signal,body){
  const token=credential();
  if(!token)throw new ApiError('Token required.',401);
  const headers={Authorization:`Bearer ${token}`};
  if(body)headers['Content-Type']='application/json';
  const response=await fetch('/v1/'+path,{
    method,headers,body:JSON.stringify(body),signal,mode:'same-origin',credentials:'omit',
    cache:'no-store',redirect:'error',referrerPolicy:'same-origin'
  });
  if(path.endsWith('/location')&&response.status!==200){
    const error=new ApiError('Location unavailable.',response.status);
    if(response.status===409){
      const conflict=await response.json().catch(()=>null);
      error.locationBusy=conflict?.ok===false&&conflict.code==='location_busy';
    }
    throw error;
  }
  if(response.status===401)throw new ApiError('Token rejected.',response.status);
  // A conflict invalidates the captured version even without a JSON error body.
  if(response.status===409&&path.endsWith('/labels'))throw new ApiError('Labels changed.',409);
  if(response.ok&&method==='POST'&&response.status!==200)throw Error('Missing acknowledgement');
  const result=await response.json();
  if(!response.ok||result?.ok===false){
    const message=typeof result?.error==='string'&&result.error?
      result.error.replaceAll(token,'[redacted]'):`Request failed (${response.status}).`;
    throw new ApiError(message,response.status);
  }
  if(method==='POST'&&result?.ok!==true)throw Error('Missing acknowledgement');
  return result;
}
let timer,reading,session=0,lastChange=0,authError='';
function stopReading(){
  clearTimeout(timer);
  reading?.abort();
  reading=null;
}
function reconnect(message=''){
  authError=message;
  session++;
  resetFiles();
  resetActivity();
  daemonHistory=false;
  $('#location-editor')?.remove();
  awaitingLocation.clear();locations=false;
  stalePriorities.clear();
  staleLabels.clear();transferLabels=false;
  readOnly=null;pausedImport=false;limits=null;awaitingLimits=null;
  if(dialog.open)dialog.close();
  stopReading();
  data=[];positions.clear();aging.clear();cursor=null;resetHistory();observed=null;sequence=null;selected=null;
  online=false;pending=false;lastChange=0;
  filter='all';view=0;expanded=!narrow.matches;
  $('#q').value='';
  announce('');
  if(document.body.classList.contains('drawer-open'))menu(false);
  connection(message||(credential()?'Connecting…':'Enter a daemon token to connect.'));
  render();
  if(credential())poll();
}
function expired(error){
  if(error.status!==401)return false;
  sessionStorage.removeItem('typebt.token');
  if(dialog.open)dialog.close();
  reconnect('Token rejected. Enter a new token.');
  about();
  return true;
}
async function poll(){
  const controller=reading=new AbortController();
  const start=performance.now();
  let restoreFocus=false;
  try{
    const since=cursor;
    const path=since?`snapshot?since=${since}`:'snapshot';
    const result=await request(path,'GET',AbortSignal.any([controller.signal,AbortSignal.timeout(5000)]));
    if(reading!==controller)return;
    const before=observed;
    accept(result,since);
    if(before!==observed)lastChange=performance.now();
    online=performance.now()-lastChange<5000;
    if(!online)cursor=null;
    connection(online?'':`Snapshot unchanged since ${stamp()}. Retrying…`,result);
    const current=data.find(t=>t.id===selected);
    if(expanded&&selected&&(!current||!onFilter(current,filter)||!searchMatch()(current))){
      restoreFocus=$('#inspector').contains(document.activeElement);
      expanded=false;
      view=0;
    }
  }catch(error){
    if(reading!==controller||expired(error))return;
    cursor=null;
    online=false;
    const message=error instanceof ApiError?error.message:'Cannot read daemon snapshot.';
    connection(`${message} ${observed===null?'':`Last observation: ${stamp()}. `}Retrying…`);
  }
  reading=null;
  // Only a completed poll can invalidate access here. Writes also set
  // online=false briefly while awaiting their first fresh observation.
  if(!online&&$('#location-editor')){
    dialog.close();
    $('#location-editor').remove();
  }
  render();
  if(restoreFocus)focusSelection();
  timer=setTimeout(poll,Math.max(online?0:1000,1000-(performance.now()-start)));
}
// Serialize writes and discard in-flight reads. Never replay a mutation on timeout.
async function mutate(action,t,body,cancel){
  if(pending||!online||readOnly!==false)return;
  if(t&&lockedLocation(data[positions.get(t.id)]))return;
  if(t&&action!=='priority'&&action!=='labels'){
    const current=data.find(row=>row.id===t.id);
    if(!current||staleTransfer(t.id)||t.action_version!==current.action_version||!sameFileContext(t,current)){
      const message='Transfer changed. Review it before continuing.';
      if(dialog.open)dialog.querySelector('[role=alert]').textContent=message;
      else announce(message);
      return;
    }
    if(t.action_version)body={version:t.action_version};
    else if(t.can_select_files&&(action==='resume'||action==='recheck'))body={version:t.priority_version};
  }
  const owner=session;
  const form=dialog.open?dialog.querySelector('[role=alert]'):null;
  const button=dialog.open?dialog.querySelector('[data-write]'):action==='priority'?null:$('#act');
  const label=button?.textContent;
  stopReading();
  $('#swarm').replaceChildren();
  pending=true;
  if(activityPage)renderInspector();
  controls();
  if(button)button.textContent=cancel?'Resolving…':'Working…';
  if(form)form.textContent='';
  try{
    const timeout=AbortSignal.timeout(30000);
    const signal=cancel?AbortSignal.any([cancel,timeout]):timeout;
    const path=action==='limits'?'limits':t?`transfers/${t.id}/${action}`:action==='paused'?'transfers/paused':'transfers';
    await request(path,'POST',signal,body);
    if(owner!==session)return;
    if(form?.isConnected)dialog.close();
    if(action==='labels'){
      // The write can be acknowledged before the new snapshot is published.
      staleLabels.set(t.id,body.version);
      announce(`Labels ${body.labels.length?'saved':'cleared'} · ${t.title}`);
      return;
    }
    if(action==='limits'){
      awaitingLimits=body.version;
      cursor=null;
      if(document.body.classList.contains('drawer-open'))menu(false);
      announce('Session speed limits saved.');
      return;
    }
    if(!t){filter='all';$('#q').value='';port.scrollTop=0}
    if(action==='priority'){
      stalePriorities.set(t.id,body.version);
      const change=body.priority==='skip'?'skipped':`priority set to ${body.priority}`;
      announce(`File ${body.index+1} ${change} · ${t.title}`);
      return;
    }
    if(t?.can_select_files&&(action==='resume'||action==='recheck'))stalePriorities.set(t.id,t.priority_version);
    const result={add:'Torrent added',paused:'Torrent added paused',remove:'Entry removed',pause:'Pause accepted',resume:'Resume accepted',recheck:'Recheck accepted'};
    announce(t?`${result[action]} · ${t.title}`:result[action]);
  }catch(error){
    if(owner!==session||expired(error))return;
    cursor=null;
    if(action==='labels'&&error.status===409){
      staleLabels.set(t.id,body.version);
      const message='Labels not saved. Review the latest transfer before editing again.';
      if(form?.isConnected)form.textContent=message;
      else announce(message);
      return;
    }
    const conflict=action==='priority'&&error.status===409;
    // A temporary loss of editability can return 409 without a version bump.
    // Replace the page identity to reject late replies, keeping rows for focus
    // until the post-conflict poll supplies inline files or triggers a fresh GET.
    if(conflict&&filePage?.id===t.id){
      filePage.controller?.abort();
      filePage={...filePage,ready:false,controller:null,error:null};
    }
    const stale=action==='limits'&&error.status===409;
    if(stale)awaitingLimits=body.version;
    const message=stale?'Limits not saved. Another edit changed the session limits.':
      conflict?`Priority not saved. ${error.message}`:
      cancel?.aborted?'Stopped waiting for metadata. Check the session before retrying.':
      error instanceof ApiError?error.message:'No confirmation received. Check the session before trying again.';
    if(form?.isConnected)form.textContent=message;
    else announce(message);
  }finally{
    if(owner===session){
      if(button)button.textContent=label;
      pending=false;
      online=false;
      controls();
      poll();
    }
  }
}
// Keep one extra page, scoped to this transfer and credential. A late reply
// for a closed inspector must never replace a different page or log out a new session.
let filePage=null;
function resetFiles(){
  filePage?.controller?.abort();
  filePage=null;
}
function canPrioritize(t=selectedItem()){
  return online&&!pending&&readOnly===false&&view===3&&!lockedLocation(t)&&t?.priority_version&&
    filePage?.ready&&filePage.id===t.id&&sameFileContext(filePage,t)&&!staleTransfer(t.id);
}
function priorityControls(){
  const allowed=canPrioritize();
  for(const field of $$('#panel [data-priority]')){
    // Native selects keep a dirty value even after their option attributes change.
    if(field.value!==field.dataset.value)field.value=field.dataset.value;
    // Disabling a focused control would drop keyboard focus during every write.
    field.disabled=!allowed&&(readOnly!==false||field!==document.activeElement);
    field.setAttribute('aria-disabled',String(!allowed));
  }
}
function loadFiles(offset){
  const t=selectedItem();
  if(!online||pending||!t||view!==3||!Number.isInteger(offset)||offset<0||offset>=t.file_count)return;
  resetFiles();
  $('#panel').scrollTop=0;
  syncFiles(t,offset);
  renderInspector();
  $('#panel').focus({preventScroll:true});
}
// Retain the reading position across edits, never rows from a different selection.
function syncFiles(t,offset=filePage?.offset??0){
  if(offset>=t.file_count)offset=0;
  const inline=!offset&&t.files.length;
  if(!inline&&t.file_count&&filePage&&!filePage.inline&&filePage.file_count===t.file_count&&sameFileContext(filePage,t)){
    if(online&&!filePage.controller&&!filePage.ready&&!filePage.error)fetchFiles(filePage);
    return;
  }
  const {id,file_count,priority_version,selection,can_select_files}=t;
  const page={id,offset,file_count,priority_version,selection,can_select_files,ready:false};
  if(filePage&&!sameFileContext(filePage,t)){
    const panel=$('#panel');
    page.position={top:panel.scrollTop,index:document.activeElement.dataset.priority};
    if(page.position.index)panel.focus({preventScroll:true});
    panel.querySelector('.file-rows')?.remove();
  }
  resetFiles();
  filePage=page;
  if(inline||!t.file_count){
    page.inline=true;
    page.files=t.files;
    page.ready=true;
  }else if(online)fetchFiles(page);
}
async function fetchFiles(page){
  const {id,offset,file_count}=page;
  const controller=page.controller=new AbortController();
  try{
    const reply=await request(`transfers/${id}/files?offset=${offset}`,'GET',
      AbortSignal.any([controller.signal,AbortSignal.timeout(5000)]));
    if(page!==filePage)return;
    if(!sameFileContext(reply,page)){
      page.error='Transfer changed. Waiting for an updated snapshot.';
    }else{
      if(reply.offset!==offset||reply.file_count!==file_count||
        !validFiles(reply.files,page)||reply.files.length!==Math.min(128,file_count-offset))
        throw Error('Invalid file page');
      page.files=reply.files;
      page.ready=true;
    }
  }catch(error){
    if(page!==filePage||expired(error))return;
    page.error=error instanceof ApiError?error.message:'Cannot read this file page.';
  }
  page.controller=null;
  renderInspector();
}
$('#viewer button').onclick=about;
window.addEventListener('hashchange',()=>{
  if(takeFragment())reconnect();
});
reconnect();
if(!credential())about();
