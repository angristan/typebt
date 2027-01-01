function locationStatus(t){
  const l=t.location;
  if(waitingLocation(t.id))return 'Accepted. Waiting for the next update…';
  if(checkingLocation(l)){
    const what=l.status==='moving'?'original':'destination';
    return `Checking ${what} · ${bytes(l.checked_bytes)} of ${bytes(t.size)}`;
  }
  return {ready:'',held:'Location on hold. Check again before resuming.',
    moved:'File moved.',relinked:'Data verified and relinked.',
    failed:'Location check failed.',cancelled:'Location check cancelled.'}[l.status];
}
function locationBody(t){
  if(!locations||!t.location||readOnly!==false)return '';
  const latest=!waitingLocation(t.id)&&['moved','relinked','failed','cancelled'].includes(t.location.status);
  return `<div class="location-line"><button class="link" id="location" aria-haspopup="dialog"
    ${online&&!pending&&!staleTransfer(t.id)?'':'disabled'}>Location…</button>
    <span role="status">${latest?'Latest operation: ':''}${locationStatus(t)}</span></div>`;
}
const ticketID=value=>typeof value==='string'&&/^[a-f0-9]{16}$/.test(value);
const safePathText=value=>typeof value==='string'&&value.length>0&&
  !/[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ufeff\ud800-\udfff]/u.test(value);
const fullPath=(root,name)=>root+'/'+name;
const absoluteParent=(value,name)=>safePathText(value)&&value.length<=4095&&value.startsWith('/')&&
  value.slice(1).split('/').every(part=>part&&part!=='.'&&part!=='..')&&
  utf8.encode(fullPath(value,name)).length<=4095;
function validDetail(d,t){
  const l=d?.location;
  return d?.id===t.id&&d.version===t.action_version&&d.name===t.name&&safePathText(d.name)&&
    !d.name.includes('/')&&d.name!=='.'&&d.name!=='..'&&absoluteParent(d.root,d.name)&&
    typeof d.message==='string'&&validLocation(l,t)&&l.kind===t.location.kind&&l.status===t.location.status&&
    (l.status==='ready'?d.ticket==='':ticketID(d.ticket))&&
    (checkingLocation(l)||l.status==='held'?absoluteParent(d.target,d.name)&&d.target!==d.root:d.target==='');
}
function matchesOperation(d,expected){
  if(!expected)return true;
  if(d.ticket!==expected.ticket)return false;
  const status=d.location.status;
  const allowed={move:['moving','moved','failed','held','cancelled'],relink:['relinking','relinked','failed','cancelled'],
    cancel:['cancelled'],recover:['held','moved','cancelled']};
  if(!allowed[expected.operation]?.includes(status))return false;
  if(!expected.destination)return true;
  if(status==='moved'||status==='relinked')return d.root===expected.destination;
  return d.root===expected.original&&(!d.target||d.target===expected.destination);
}
function openLocation(){
  const initial=selectedItem(),owner=session,token=credential();
  if(dialog.open||!token||!locations||!initial?.location||readOnly!==false||
    !online||pending||staleTransfer(initial.id))return;
  showDialog('Location',`<form id="location-editor" autocomplete="off">
    <strong><bdi>${esc(initial.name)}</bdi></strong>
    <p role="status"></p><p role="alert"></p>
    <div id="location-stale" hidden>Your draft · <span></span><code dir="ltr"></code></div>
    <div id="location-info" hidden>
      <div><span id="location-source">Current path</span><code id="current-path" dir="ltr"></code></div>
      <div hidden>Destination path<code id="location-target" dir="ltr"></code></div>
      <p id="location-message"></p>
      <div id="location-draft">
        <label>Action<select name="operation"><option value="relink">Relink</option>
          ${initial.location.kind==='file'?'<option value="move">Move file</option>':''}</select></label>
        <label>New parent directory<textarea name="root" rows="2" spellcheck="false" autocapitalize="off"
          aria-describedby="parent-help" dir="ltr"></textarea></label>
        <p id="parent-help">Enter an existing absolute directory on the daemon. The name stays the same.</p>
      </div>
      <div hidden tabindex="-1" aria-describedby="location-effect">Proposed path<code id="proposed-path" dir="ltr"></code></div>
      <p id="location-effect"></p>
      <p id="location-resume">The transfer stays paused. TypeBT rechecks it on resume.</p>
      <label class="announce" hidden><input type="checkbox" name="confirm">I understand the old path will be gone.</label>
    </div>
    <div class="modal-end">
      <button type="button" class="control" data-close>Close</button>
      <button type="button" class="control" id="location-change" hidden>Change location</button>
      <button type="button" class="control" id="location-back" hidden>Back</button>
      <button class="primary" hidden></button>
    </div></form>`);
  const form=$('#location-editor'),info=$('#location-info'),draft=$('#location-draft');
  const {operation,root,confirm}=form.elements;
  const note=form.querySelector('[role=status]'),alert=form.querySelector('[role=alert]');
  const submit=form.querySelector('.primary'),back=$('#location-back'),close=form.querySelector('[data-close]');
  const proposed=$('#proposed-path'),target=$('#location-target'),effect=$('#location-effect');
  const path=`transfers/${initial.id}/location`;
  let row=initial,detail=null,review=null,loading=false,sending=false,blocked='',ahead=false;
  const change=$('#location-change'),stale=$('#location-stale');
  // Only this open dialog remembers the reviewed paths.
  let expected=awaitingLocation.get(row.id),finished=false;
  const active=()=>dialog.open&&form.isConnected&&owner===session&&token===credential();
  const matches=t=>active()&&locations&&readOnly===false&&expanded&&t?.id===initial.id&&
    t.name===initial.name&&t.location?.kind===initial.location.kind;
  function paint(){
    const busy=checkingLocation(row.location),held=row.location.status==='held';
    const waiting=waitingLocation(row.id);
    const status=sending?'Sending request…':!online?'Waiting to reconnect…':
      waiting?locationStatus(row):loading?'Reading location…':ahead?'Waiting for an updated snapshot…':
      blocked?'':held?'Location on hold.':busy||finished?locationStatus(row):'';
    if(note.textContent!==status)note.textContent=status;
    info.hidden=!detail||!!blocked||waiting||sending;
    change.hidden=info.hidden||!finished||!row.paused;
    submit.hidden=info.hidden||finished;
    if(info.hidden){back.hidden=true;close.hidden=false;return}
    $('#location-message').hidden=!detail.message||!(finished||busy||held);
    $('#location-resume').hidden=!row.paused;
    const moving=operation.value==='move';
    draft.hidden=busy||held||!!review||finished;
    back.hidden=proposed.parentElement.hidden=!review;
    close.hidden=!!review;
    confirm.parentElement.hidden=!review||!moving;
    effect.hidden=finished;
    effect.textContent=held?
      'The file may already have moved. Check again to verify its location before resuming.':
      (busy?row.location.status==='moving':moving)?
      'After verification, TypeBT will rename the original on the same filesystem. Nothing is overwritten. The old path will be gone.':
      'TypeBT verifies the existing data at the destination and uses it. It won’t move, copy or delete files.';
    submit.textContent=busy?'Cancel check':held?'Check again':!review?'Review':moving?'Move file':'Relink';
    submit.disabled=!online||pending||staleTransfer(row.id)||!!(review&&moving&&!confirm.checked);
  }
  function stop(message,keepDraft=false){
    blocked=alert.textContent=message;
    if(keepDraft&&detail&&(!draft.hidden||review)){
      const value=review?.root??root.value;
      if(safePathText(value)){
        const action=operation.value==='move'?'Move file':'Relink';
        stale.querySelector('span').textContent=action+(review?' · Proposed path':' · Parent directory');
        stale.querySelector('code').textContent=review?fullPath(value,initial.name):value;
        stale.hidden=false;
      }
    }
    detail=review=null;
    root.value='';
    $('#current-path').textContent=target.textContent=proposed.textContent=$('#location-message').textContent='';
    paint();
    close.focus();
  }
  async function load(t){
    loading=true; ahead=false;
    detail=review=null;
    proposed.textContent='';
    root.value='';operation.value='relink';confirm.checked=false;
    alert.textContent='';
    paint();
    try{
      const d=await request(path,'GET',AbortSignal.timeout(5000));
      if(!matches(selectedItem())||row.action_version!==t.action_version||blocked)return;
      // A short check can finish between the busy snapshot and this GET.
      // Keep observing, without showing paths or acting on mixed versions.
      if(checkingLocation(row.location)&&d?.id===row.id&&ticketID(d.version)&&d.version!==row.action_version){
        ahead=true;
        return;
      }
      if(!validDetail(d,row))throw Error();
      const busy=checkingLocation(d.location),held=d.location.status==='held';
      if(!matchesOperation(d,expected)){
        awaitingLocation.delete(row.id);
        return stop('A different operation or destination was reported. Reopen Location to review the latest result.');
      }
      detail=d;
      finished=['moved','relinked','cancelled','failed'].includes(d.location.status);
      if(!busy&&!held)awaitingLocation.delete(row.id);
      expected=busy||held?{ticket:d.ticket,original:d.root,destination:d.target,
        operation:held?'recover':d.location.status==='moving'?'move':'relink'}:null;
      $('#location-source').textContent=busy||held?'Original path':'Current path';
      $('#current-path').textContent=fullPath(d.root,d.name);
      target.parentElement.hidden=!d.target;
      target.textContent=d.target?fullPath(d.target,d.name):'';
      $('#location-message').textContent=d.message;
    }catch(error){
      if(!active()||row.action_version!==t.action_version||expired(error))return;
      stop('Location unavailable or changed. Reopen Location to try again.');
    }finally{
      if(active()&&row.action_version===t.action_version){
        loading=false;
        paint();
      }
    }
  }
  form.refresh=()=>{
    if(!dialog.open||!form.isConnected)return;
    const t=selectedItem();
    if(!matches(t)){
      dialog.close();form.remove();return;
    }
    const changed=t.action_version!==row.action_version||t.location.status!==row.location.status;
    const observing=expected||checkingLocation(row.location)||row.location.status==='held';
    row=t;
    if(changed&&!blocked){
      if(!observing)return stop('Transfer changed. Reopen Location to review it.',true);
      if(!sending&&!waitingLocation(t.id))return load(t);
    }
    paint();
  };
  change.onclick=()=>{if(row.paused){finished=false;paint();operation.focus()}};
  operation.onchange=confirm.onchange=paint;
  back.onclick=()=>{
    review=null;confirm.checked=false;paint();root.focus();
  };
  form.onsubmit=async e=>{
    e.preventDefault();
    form.refresh();
    if(!active()||!detail||submit.hidden||submit.disabled)return;
    const busy=checkingLocation(row.location),held=row.location.status==='held';
    if(!row.paused&&!held)return;
    if(!busy&&!held&&!review){
      if(!absoluteParent(root.value,detail.name)||root.value.trim()!==root.value||root.value===detail.root){
        alert.textContent='Use a different absolute directory. Avoid outer spaces, controls, empty or dot segments. The full path must fit in 4,095 UTF-8 bytes.';
        root.focus();return;
      }
      alert.textContent='';
      review={operation:operation.value,root:root.value};
      proposed.textContent=fullPath(review.root,detail.name);
      confirm.checked=false;
      paint();proposed.parentElement.focus();return;
    }
    const body={...(review||{operation:busy?'cancel':'recover',root:''}),version:detail.version};
    if(body.operation==='move'&&(!confirm.checked||detail.location.kind!=='file'))return;
    const prior=detail.ticket;
    const intent={operation:body.operation,original:detail.root,destination:review?body.root:detail.target};
    stopReading();
    $('#swarm').replaceChildren();
    pending=sending=true;
    controls();close.focus();
    try{
      const ack=await request(path,'POST',AbortSignal.timeout(30000),body);
      if(owner!==session||credential()!==token)return;
      if(!ticketID(ack.ticket)||(busy||held)!==(ack.ticket===prior))throw Error();
      expected={...intent,ticket:ack.ticket};
      awaitingLocation.set(initial.id,{version:body.version,ticket:ack.ticket,operation:intent.operation});
    }catch(error){
      if(owner!==session||credential()!==token||expired(error))return;
      cursor=null;
      const message=error.locationBusy?'Another location change is pending. Finish it before starting a new check.':
        error.status===409?'Location conflict. Check the destination and reopen Location.':
        error.status===400?'Directory not accepted. Reopen Location and check the path.':
        error.status===403?'Operator access required.':'No confirmation received. Check the transfer before retrying.';
      if(active())stop(message,error.status===409);
      else announce(message);
    }finally{
      if(owner===session){
        sending=pending=online=false;
        controls();poll();
      }
    }
  };
  if(waitingLocation(row.id))paint();
  else load(row);
}
