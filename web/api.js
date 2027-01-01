function credential(){
  try{
    const token=sessionStorage.getItem('typebt.token');
    return /^[a-f0-9]{64}$/i.test(token)?token:null;
  }catch{return null}
}
function controls(){
  pauseOption();
  priorityControls();
  $('#viewer').hidden=readOnly!==true;
  for(const button of $$('#add,#act,[data-write]'))button.disabled=!online||pending||readOnly!==false;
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
  if(response.status===401)throw new ApiError('Token rejected.',response.status);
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
  stalePriorities.clear();
  readOnly=null;pausedImport=false;
  if(dialog.open)dialog.close();
  stopReading();
  data=[];traces.clear();observed=null;sequence=null;selected=null;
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
    const result=await request('snapshot','GET',AbortSignal.any([controller.signal,AbortSignal.timeout(5000)]));
    if(reading!==controller)return;
    const before=observed;
    accept(result);
    if(before!==observed)lastChange=performance.now();
    online=performance.now()-lastChange<5000;
    connection(online?'':`Snapshot unchanged since ${stamp()}. Retrying…`,result);
    const current=data.find(t=>t.id===selected);
    if(expanded&&selected&&(!current||!onFilter(current,filter))){
      restoreFocus=$('#inspector').contains(document.activeElement);
      expanded=false;
      view=0;
    }
  }catch(error){
    if(reading!==controller||expired(error))return;
    online=false;
    const message=error instanceof ApiError?error.message:'Cannot read daemon snapshot.';
    connection(`${message} ${observed===null?'':`Last observation: ${stamp()}. `}Retrying…`);
  }
  reading=null;
  render();
  if(restoreFocus)focusSelection();
  timer=setTimeout(poll,Math.max(online?0:1000,1000-(performance.now()-start)));
}
// Serialize writes and discard in-flight reads. Never replay a mutation on timeout.
async function mutate(action,t,body,cancel){
  if(pending||!online||readOnly!==false)return;
  const owner=session;
  const form=dialog.open?dialog.querySelector('[role=alert]'):null;
  const button=dialog.open?dialog.querySelector('[data-write]'):action==='priority'?null:$('#act');
  const label=button?.textContent;
  stopReading();
  $('#swarm').replaceChildren();
  pending=true;
  controls();
  if(button)button.textContent=cancel?'Resolving…':'Working…';
  if(form)form.textContent='';
  try{
    const timeout=AbortSignal.timeout(30000);
    const signal=cancel?AbortSignal.any([cancel,timeout]):timeout;
    const path=t?`transfers/${t.id}/${action}`:action==='paused'?'transfers/paused':'transfers';
    await request(path,'POST',signal,body);
    if(owner!==session)return;
    if(form?.isConnected)dialog.close();
    if(!t){filter='all';$('#q').value='';port.scrollTop=0}
    if(action==='priority'){
      stalePriorities.set(t.id,body.version);
      announce(`File ${body.index+1} priority set to ${body.priority} · ${t.title}`);
      return;
    }
    const result={add:'Torrent added',paused:'Torrent added paused',remove:'Entry removed',pause:'Pause accepted',resume:'Resume accepted',recheck:'Recheck accepted'};
    announce(t?`${result[action]} · ${t.title}`:result[action]);
  }catch(error){
    if(owner!==session||expired(error))return;
    const conflict=action==='priority'&&error.status===409;
    // A temporary loss of editability can return 409 without a version bump.
    // Replace the page identity to reject late replies, keeping rows for focus
    // until the post-conflict poll supplies inline files or triggers a fresh GET.
    if(conflict&&filePage?.id===t.id){
      filePage.controller?.abort();
      filePage={...filePage,ready:false,controller:null,error:null};
    }
    const message=conflict?`Priority not saved. ${error.message}`:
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
function canPrioritize(){
  return online&&!pending&&readOnly===false&&filePage?.ready&&!stalePriorities.has(filePage.id);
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
  if(!online||!t||view!==3||offset<0||offset>=t.file_count)return;
  resetFiles();
  $('#panel').scrollTop=0;
  syncFiles(t,offset);
  renderInspector();
  $('#panel').focus({preventScroll:true});
}
// Retain the current offset across snapshot changes. While replacing a page
// keep its rows in place for scroll and focus, but never use them for edits.
function syncFiles(t,offset=filePage?.offset??0){
  if(offset>=t.file_count)offset=0;
  const inline=!offset&&t.files.length;
  const version=t.priority_version;
  if(inline||!t.file_count){
    resetFiles();
    filePage={id:t.id,offset,count:t.file_count,inline:true,version,files:t.files,ready:true};
    return;
  }
  if(filePage&&!filePage.inline&&filePage.version===version&&filePage.count===t.file_count){
    if(online&&!filePage.controller&&!filePage.ready&&!filePage.error)fetchFiles(filePage);
    return;
  }
  const files=filePage?.count===t.file_count&&!!filePage.version===!!version?filePage.files:undefined;
  resetFiles();
  const page=filePage={id:t.id,offset,count:t.file_count,version,files,ready:false};
  if(online)fetchFiles(page);
}
async function fetchFiles(page){
  const {id,offset,count,version}=page;
  const controller=page.controller=new AbortController();
  try{
    const reply=await request(`transfers/${id}/files?offset=${offset}`,'GET',
      AbortSignal.any([controller.signal,AbortSignal.timeout(5000)]));
    if(page!==filePage)return;
    if(reply.priority_version!==version){
      page.error='File priorities changed. Waiting for an updated snapshot.';
    }else{
      if(reply.offset!==offset||reply.file_count!==count||
        !validFiles(reply.files,version)||reply.files.length!==Math.min(128,count-offset))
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
