const views = {
  all:['All transfers','all'], get:['Downloading','down'], seed:['Seeding','up'],
  check:['Verifying','verify'], queued:['Queued','disc'], stop:['Paused','pause'],
  complete:['Complete','check'], issue:['Error','alert']
};
const states = new Map(Object.entries({
  downloading:'get', seeding:'seed', checking:'check', paused:'stop',
  queued:'queued', complete:'complete', sharing:'complete', error:'issue'
}));
const tabs = ['Activity','Peers','Sources','Files'];
const columns = [['title','Name'],['size','Size'],['progress','Progress'],['state','Status'],['peers','Peers'],['down','Down'],['up','Up'],['ratio','Ratio']];
const narrow = matchMedia('(max-width: 760px)');
const drawer = matchMedia('(max-width: 1050px)');
const tallTablet = matchMedia('(min-width: 761px) and (max-width: 1050px) and (min-height: 980px)');
const dark = matchMedia('(prefers-color-scheme: dark)');
let data=[], filter='all', selected=null, view=0, sortKey='', dir=1;
let expanded=!narrow.matches, manualTheme=false, shown=[];
let observed=null, sequence=null, online=false, pending=false;
const esc = value => String(value).replace(/[&<>"']/g,c=>({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
})[c]);
const state=t=>states.get(t.state);
const statusInfo=t=>t.state==='sharing'?['Sharing','up']:views[state(t)];
const running=t=>t.state==='sharing'||['seed','get'].includes(state(t));
const selectedItem=()=>shown.find(t=>t.id===selected);
const sum=(list,fn)=>list.reduce((s,x)=>s+fn(x),0);
const onFilter=(t,f)=>f==='all'||state(t)===f;
const byName=new Intl.Collator('en',{numeric:true});
const count=v=>v.toLocaleString('en-US');
const selectedBytes=t=>t.selection?.selected_bytes??t.size;
const requiredBytes=t=>t.selection?.required_bytes??t.size;
const requiredPieces=t=>t.selection?.required_pieces??t.pieces;
const progress=t=>t.size?`${Math.floor(t.verified_bytes*1000/requiredBytes(t))/10}%`:'—';
const ratio=t=>t.downloaded?t.ratio.toFixed(2):'—';
function bytes(v){
  const units=['B','KiB','MiB','GiB','TiB','PiB','EiB'];
  let i=0;
  while(v>=1024 && i<units.length-1){v/=1024;i++}
  return `${v.toFixed(!i||v>=100?0:1)} ${units[i]}`;
}
const rate=v=>bytes(v)+'/s';
function visible(){
  const q=$('#q').value.trim().toLocaleLowerCase();
  const result=data.filter(t=>onFilter(t,filter) && (!q||t.title.toLocaleLowerCase().includes(q)));
  if(!sortKey)return result;
  const get=t=>sortKey==='state'?statusInfo(t)[0]:sortKey==='size'?selectedBytes(t):t[sortKey];
  return result.sort((a,b)=>{
    const x=get(a),y=get(b);
    if(x===null||y===null)return Number(x===null)-Number(y===null);
    return dir*(typeof x==='number'?x-y:byName.compare(x,y));
  });
}
function integers(obj,keys){
  return keys.every(k=>Number.isSafeInteger(obj[k]) && obj[k]>=0);
}
const priorities=['low','normal','high'];
const selectionFields=['selected_bytes','required_bytes','required_pieces','skipped_files'];
function validSelection(t){
  if(t.action_version!==undefined&&(typeof t.action_version!=='string'||!/^[a-f0-9]{16}$/.test(t.action_version)||
    (t.priority_version!==undefined&&t.priority_version!==t.action_version)))return false;
  if(t.can_select_files!==undefined&&typeof t.can_select_files!=='boolean')return false;
  if(t.can_select_files&&(!t.priority_version||t.state!=='paused'))return false;
  const s=t.selection;
  if(s===undefined)return t.state!=='sharing';
  return s&&typeof s.id==='string'&&/^[a-f0-9]{64}$/.test(s.id)&&integers(s,selectionFields)&&
    s.skipped_files>0&&s.skipped_files<t.file_count&&s.selected_bytes>0&&
    s.selected_bytes<=s.required_bytes&&s.required_bytes<=t.size&&
    s.required_pieces>0&&s.required_pieces<=t.pieces&&t.state!=='seeding'&&
    (t.state!=='sharing'||(t.verified_bytes===s.required_bytes&&t.verified_pieces===s.required_pieces));
}
function sameFileContext(a,b){
  return a.priority_version===b.priority_version&&a.can_select_files===b.can_select_files&&
    (a.selection===b.selection||(a.selection&&b.selection&&a.selection.id===b.selection.id&&
      selectionFields.every(k=>a.selection[k]===b.selection[k])));
}
function validFiles(files,t){
  if(!Array.isArray(files))return false;
  let skipped=0,included=0;
  for(const f of files){
    if(typeof f.path!=='string'||typeof f.padding!=='boolean'||!integers(f,['offset','length'])||
      (f.skipped!==undefined&&typeof f.skipped!=='boolean'))return false;
    const payload=!f.padding&&f.length>0;
    if(f.skipped){
      if(!payload||!t.selection)return false;
      skipped++;
    }else if(payload)included++;
    if(t.priority_version&&payload){
      if(f.skipped?f.priority!=='skip':!priorities.includes(f.priority))return false;
    }else if(f.priority!==undefined)return false;
  }
  const total=t.selection?.skipped_files??0;
  const unseen=t.file_count-files.length;
  return skipped<=total&&total-skipped<=unseen&&(!total||included>0||total-skipped<unseen);
}
function validIO(io){
  return io&&integers(io,['pending_bytes','buffered_bytes','pending_proofs','reads','unread_bytes','writes','uncommitted_bytes'])&&
    io.buffered_bytes<=io.pending_bytes&&
    ['request_age_ms','upload_age_ms','read_age_ms','oldest_read_ms','oldest_write_ms'].every(k=>io[k]==null||integers(io,[k]));
}
function transfer(t){
  if(!/^[a-f0-9]+$/i.test(t.id)||typeof t.id!=='string'||!states.has(t.state)||
    !['name','reason','tracker_status'].every(k=>typeof t[k]==='string')||
    ((t.heading!==undefined||t.inspect!==undefined)&&
      (typeof t.heading!=='string'||!t.heading.trim()||!['peers','files','sources'].includes(t.inspect)))||
    (t.upload_state!==undefined&&typeof t.upload_state!=='string')||
    typeof t.private_torrent!=='boolean'||(t.pex!==undefined&&typeof t.pex!=='boolean')||
    (t.pex&&(t.private_torrent||!integers(t,['pex_received','pex_sent','pex_dials'])))||
    (t.dht!==undefined&&typeof t.dht!=='boolean')||
    (t.dht&&(t.private_torrent||typeof t.dht_status!=='string'||
      !integers(t,['dht_queries','dht_replies','dht_dials','dht_timeouts'])))||
    (t.web_seed!==undefined&&typeof t.web_seed!=='boolean')||
    (t.web_seed&&(t.private_torrent||typeof t.web_seed_status!=='string'||
      !integers(t,['web_seed_mirrors','web_seed_requests','web_seed_failures','web_seed_bytes'])))||
    !integers(t,['size','verified_bytes','verified_pieces','pieces','uploaded','downloaded',
      'up_rate','down_rate','peers','interested','pending','read_bytes','cache_hits',
      'cache_misses','listen_port','tracker_count','file_count','piece_length','requests','canceled',
      'seed_read_bytes','hash_failures','tracker_success','tracker_failure','connecting','unchoked','outstanding'])||
    ((t.reused_pieces!==undefined||t.reused_bytes!==undefined)&&
      (!integers(t,['reused_pieces','reused_bytes'])||t.reused_pieces>t.verified_pieces||
       t.reused_bytes>t.verified_bytes||(!t.reused_pieces)!==(!t.reused_bytes)))||
    !validSelection(t)||t.verified_bytes>requiredBytes(t)||t.verified_pieces>requiredPieces(t)||(t.io!==undefined&&!validIO(t.io))||
    !t.peer_list.every(p=>typeof p.address==='string'&&['inbound','outbound'].includes(p.direction)&&
      (p.source===undefined||['direct','tracker','dht','pex','inbound'].includes(p.source))&&
      (p.transport===undefined||['tcp','utp'].includes(p.transport))&&
      (p.protocol===undefined||['v1','v2'].includes(p.protocol))&&
      ['utp_rtt_us','utp_window','retransmissions','pending_bytes'].every(k=>p[k]===undefined||integers(p,[k]))&&
      typeof p.interested==='boolean'&&typeof p.unchoked==='boolean'&&integers(p,['pending','up_rate','down_rate','uploaded','downloaded']))||
    (t.priority_version!==undefined&&(typeof t.priority_version!=='string'||!/^[a-f0-9]{16}$/.test(t.priority_version)||
      t.file_count<2||['seeding','sharing','error'].includes(t.state)))||
    !validFiles(t.files,t)||t.files.length!==(t.files_deferred===true?0:Math.min(t.file_count,128)))
    throw Error('Invalid transfer');
  return {...t,title:t.name,up:t.up_rate,down:t.down_rate,paused:t.state==='paused',
    kind:t.file_count>1?'folder':/\.iso$/i.test(t.name)?'disc':'file',
    progress:t.size?100*(t.verified_bytes/requiredBytes(t)):0,
    ratio:t.downloaded?t.uploaded/t.downloaded:null};
}

// Keep only chart fields. Each time bin takes its newest actual observation.
// Missing seconds never contribute to totals, scales or readouts.
const traces=new Map();
// A successful edit can precede publication of the new priority version.
const stalePriorities=new Map();
let readOnly=null,pausedImport=false;
function accept(snapshot){
  if(typeof snapshot.read_only!=='boolean')throw Error('Missing access mode');
  if(!integers(snapshot,['sequence','observed_ms'])||snapshot.observed_ms>8640000000000000)
    throw Error('Invalid timestamp');
  const next=snapshot.transfers.map(transfer);
  const ids=new Set(next.map(t=>t.id));
  if(ids.size!==next.length)throw Error('Duplicate hash');
  if(snapshot.sequence<sequence||snapshot.observed_ms<observed)traces.clear();
  for(const id of stalePriorities.keys())if(!ids.has(id))stalePriorities.delete(id);
  for(const t of next)if(stalePriorities.has(t.id)&&stalePriorities.get(t.id)!==t.priority_version)
    stalePriorities.delete(t.id);
  readOnly=snapshot.read_only;
  pausedImport=snapshot.paused_import===true;
  sequence=snapshot.sequence;
  observed=snapshot.observed_ms;
  data=next;
  for(const id of traces.keys())if(id&&!ids.has(id))traces.delete(id);
  function record(id,point){
    const series=traces.get(id)??[];
    while(series.length && observed-series[0].at>=60000)series.shift();
    if(series.at(-1)?.at===observed)series.pop();
    series.push({at:observed,...point});
    traces.set(id,series);
  }
  for(const t of data)record(t.id,{peers:t.peers,want:t.interested,down:t.down,up:t.up});
  record(null,{up:sum(data,t=>t.up),down:sum(data,t=>t.down)});
}
function samples(id){
  const slots=Array(60).fill(null);
  for(const p of traces.get(id)??[]){
    const age=Math.round((observed-p.at)/1000);
    if(age<60)slots[59-age]=p;
  }
  return slots;
}
function explain(t){
  const files=title=>[title,'Review files',3];
  const peers=title=>[title,'Inspect peers',1];
  if(t.heading){
    if(t.inspect==='files')return files(t.heading);
    if(t.inspect==='peers')return peers(t.heading);
    return [t.heading,'Inspect sources',2];
  }
  // Older daemons supply only the explanatory text and counters.
  switch(t.state){
    case 'error':return files('Transfer error');
    case 'paused':return files('Transfer paused');
    case 'checking':return files('Verifying files');
    case 'queued':return files('Transfer queued');
    case 'complete':return files('Transfer complete');
    case 'sharing':return peers('Sharing selected files');
  }
  if(t.state==='downloading'){
    const activeMirror=t.web_seed_status==='Fetching a range'||t.web_seed_status==='Verifying pieces';
    if(t.web_seed&&(activeMirror||(!t.peers&&!t.io?.writes)))return ['HTTP web seeds','Inspect sources',2];
    if(t.io?.writes)return files('Saving pieces');
  }
  if(!t.peers){
    if(t.connecting)return peers('Connecting');
    return [t.private_torrent?'Private tracker discovery':'Peer discovery','Inspect sources',2];
  }
  if(!t.up&&t.io){
    if(t.io.reads)return peers('Reading for upload');
    if(t.io.buffered_bytes)return peers('Waiting for transport');
    if(t.io.pending_proofs&&!t.pending)return peers('Preparing proofs');
  }
  if(t.state==='downloading'){
    if(t.down)return peers('Receiving data');
    if(t.io&&!t.outstanding&&t.up)return peers('Uploading verified pieces');
    return peers(t.outstanding?'Awaiting data':'Waiting to download');
  }
  if(t.up)return peers('Uploading');
  if(t.pending)return peers('Upload queue');
  if(!t.interested)return peers('No interested peers');
  return peers(t.unchoked?'Waiting for requests':'Upload slots');
}
