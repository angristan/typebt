// History belongs to the selected transfer. Never merge it into the
// session timeline: that chart uses totals from whole-library snapshots.
let activityPage=null;
function resetActivity(){
  activityPage?.controller?.abort();
  activityPage=null;
}
function historySlots(reply,page){
  if(!reply||reply.id!==page.id||reply.action_version!==page.version||
    !integers(reply,['observed_ms'])||reply.observed_ms>8640000000000000||
    !Array.isArray(reply.samples)||reply.samples.length>60)throw Error('Invalid activity history');
  const slots=Array(60).fill(null);
  let older=null;
  for(const s of reply.samples){
    if(!s||!integers(s,['age_ms','elapsed_ms','peers','interested','unchoked','requests','uploaded',
      'downloaded','up_rate','down_rate','pending','pending_bytes','reads','unread_bytes'])||
      typeof s.upload_limited!=='boolean'||typeof s.interface_held!=='boolean'||
      s.unchoked>s.interested||s.interested>s.peers||s.age_ms>=60000||!s.elapsed_ms||s.elapsed_ms>maxAge||
      BigInt(s.uploaded)*1000n/BigInt(s.elapsed_ms)!==BigInt(s.up_rate)||
      BigInt(s.downloaded)*1000n/BigInt(s.elapsed_ms)!==BigInt(s.down_rate)||
      (older!==null&&(s.elapsed_ms<1000||older-s.age_ms<s.elapsed_ms)))throw Error('Invalid activity sample');
    older=s.age_ms;
    slots[59-Math.floor(s.age_ms/1000)]={...s,want:s.interested,down:s.down_rate,up:s.up_rate};
  }
  return slots;
}
function syncActivity(t){
  if(activityPage?.id!==t.id||activityPage.version!==t.action_version){
    resetActivity();
    activityPage={id:t.id,version:t.action_version,points:null,status:'loading',sequence:null};
  }
  const page=activityPage;
  if(!online||pending||document.hidden){
    page.controller?.abort();
    page.controller=null;
    page.status=page.points?'stale':'unavailable';
    return;
  }
  if(page.sequence===sequence)return;
  // A slow history read can outlive a whole snapshot. Never let a delayed
  // answer appear current or affect the next read's authentication.
  if(page.controller){
    page.controller.abort();
    page.status=page.points?'stale':'unavailable';
  }
  readActivity(page);
}
document.addEventListener('visibilitychange',()=>{
  if(activityPage)renderInspector();
});
async function readActivity(page){
  const controller=page.controller=new AbortController();
  page.sequence=sequence;
  try{
    const reply=await request(`transfers/${page.id}/history`,'GET',
      AbortSignal.any([controller.signal,AbortSignal.timeout(2500)]));
    if(activityPage!==page||page.controller!==controller)return;
    page.points=historySlots(reply,page);
    page.observed=reply.observed_ms;
    page.status='ready';
  }catch(error){
    if(activityPage!==page||page.controller!==controller||expired(error))return;
    page.status=page.points?'stale':'unavailable';
  }
  // Only another accepted snapshot can prompt a retry.
  page.controller=null;
  renderInspector();
}
function chartPoints(t){
  return daemonHistory?activityPage?.points??Array(60).fill(null):samples(t.id);
}
function sampleNote(p,latest){
  const page=activityPage;
  if(page.status==='loading')return 'Loading activity…';
  if(page.status==='unavailable')return pending?'Waiting for an updated snapshot.':'History unavailable. Retrying…';
  const values=[];
  if(page.status==='stale')values.push(`Stale · ${new Date(page.observed).toLocaleTimeString()}`);
  if(!p){
    const last=page.points.findLast(Boolean);
    if(!last)values.push('No samples in the last minute.');
    else if(latest)values.push(`No sample this second. Latest: ${count(last.age_ms)} ms ago.`);
    else values.push('No sample in this second.');
  }else{
    if(latest)values.push(`${count(p.age_ms)} ms ago`);
    values.push(`${count(p.elapsed_ms)} ms interval`,`${count(p.unchoked)} unchoked`,`${bytes(p.pending_bytes)} queued`);
    if(p.reads)values.push(`${count(p.reads)} ${p.reads===1?'read':'reads'} (${bytes(p.unread_bytes)} left)`);
    if(p.upload_limited)values.push('Upload limited');
    if(p.interface_held)values.push('Interface held');
  }
  return values.join(' · ');
}
// Integer rates can round down to zero for a short final piece.
function historyRate(p,key){
  if(p[key]===0&&p[key==='up'?'uploaded':'downloaded']>0)return '<1 B/s';
  return rate(p[key]);
}
