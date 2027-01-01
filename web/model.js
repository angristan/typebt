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
const utf8=new TextEncoder();
// Reuse a bounded buffer when validating up to 80,000 labels in a full snapshot.
const labelBytes=new Uint8Array(48);
function labelError(labels){
  if(!Array.isArray(labels)||labels.length>8)return 'Use up to 8 labels.';
  for(const name of labels){
    if(typeof name!=='string'||!name||name.length>48||utf8.encodeInto(name,labelBytes).read!==name.length)
      return 'Each label must be 1–48 UTF-8 bytes.';
    if(/^\p{White_Space}|\p{White_Space}$/u.test(name))return 'Remove spaces at the start or end of a label.';
    if(/[,\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff\ufeff]/u.test(name))
      return 'Labels cannot contain commas, control characters or direction marks.';
  }
  return new Set(labels).size===labels.length?'':'Remove duplicate labels.';
}
// Snapshot rows replace their label arrays atomically. Fold only on a plain
// search and let obsolete arrays (and their search text) go with the row.
const foldedLabels=new WeakMap();
function labelContains(labels,q){
  if(!labels?.length)return false;
  let folded=foldedLabels.get(labels);
  if(!folded){
    folded=labels.map(name=>name.toLocaleLowerCase());
    foldedLabels.set(labels,folded);
  }
  return folded.some(name=>name.includes(q));
}
function searchMatch(){
  const query=$('#q').value.trim();
  if(transferLabels&&query.startsWith('label:')){
    const name=query.slice(6).trim();
    return t=>name?t.labels.includes(name):!t.labels.length;
  }
  const q=query.toLocaleLowerCase();
  return t=>!q||t.title.toLocaleLowerCase().includes(q)||labelContains(t.labels,q);
}
function visible(){
  const matches=searchMatch();
  const result=data.filter(t=>onFilter(t,filter)&&matches(t));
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
const maxLimit=4194304;
const validLimit=value=>Number.isInteger(value)&&value>=0&&value<=maxLimit;
const validLimitFlags=row=>['upload_limited','download_limited'].every(k=>row[k]===undefined||row[k]===true);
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
const eventAges=['request_age_ms','upload_age_ms','read_age_ms'];
// The daemon measures monotonic time in unsigned 64-bit nanoseconds.
const maxAge=18446744073709;
function validIO(io){
  return io&&integers(io,['pending_bytes','buffered_bytes','pending_proofs','reads','unread_bytes','writes','uncommitted_bytes'])&&
    io.buffered_bytes<=io.pending_bytes&&
    [...eventAges,'oldest_read_ms','oldest_write_ms'].every(k=>io[k]==null||(integers(io,[k])&&io[k]<=maxAge));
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
    (t.web_seed_https!==undefined&&(!t.web_seed||!integers(t,['web_seed_https'])||t.web_seed_https>t.web_seed_mirrors))||
    (t.web_seed&&(t.private_torrent||typeof t.web_seed_status!=='string'||
      !integers(t,['web_seed_mirrors','web_seed_requests','web_seed_failures','web_seed_bytes'])))||
    !integers(t,['size','verified_bytes','verified_pieces','pieces','uploaded','downloaded',
      'up_rate','down_rate','peers','interested','pending','read_bytes','cache_hits',
      'cache_misses','listen_port','tracker_count','file_count','piece_length','requests','canceled',
      'seed_read_bytes','hash_failures','tracker_success','tracker_failure','connecting','unchoked','outstanding'])||
    ((t.reused_pieces!==undefined||t.reused_bytes!==undefined)&&
      (!integers(t,['reused_pieces','reused_bytes'])||t.reused_pieces>t.verified_pieces||
       t.reused_bytes>t.verified_bytes||(!t.reused_pieces)!==(!t.reused_bytes)))||
    !validLimitFlags(t)||!validSelection(t)||t.verified_bytes>requiredBytes(t)||t.verified_pieces>requiredPieces(t)||(t.io!==undefined&&!validIO(t.io))||
    !t.peer_list.every(p=>validLimitFlags(p)&&typeof p.address==='string'&&['inbound','outbound'].includes(p.direction)&&
      ['waiting_for_buffer','waiting_for_unchoke','waiting_for_slot'].every(k=>p[k]===undefined||p[k]===true)&&
      (p.source===undefined||['direct','tracker','dht','pex','inbound'].includes(p.source))&&
      (p.transport===undefined||['tcp','utp'].includes(p.transport))&&
      (p.protocol===undefined||['v1','v2'].includes(p.protocol))&&
      (p.utp_payload_limit===undefined||(integers(p,['utp_payload_limit'])&&p.utp_payload_limit>0))&&
      ['utp_rtt_us','utp_window','retransmissions','pending_bytes'].every(k=>p[k]===undefined||integers(p,[k]))&&
      typeof p.interested==='boolean'&&typeof p.unchoked==='boolean'&&integers(p,['pending','up_rate','down_rate','uploaded','downloaded']))||
    (t.priority_version!==undefined&&(typeof t.priority_version!=='string'||!/^[a-f0-9]{16}$/.test(t.priority_version)||
      t.file_count<2||['seeding','sharing','error'].includes(t.state)))||
    (t.files_deferred!==undefined&&typeof t.files_deferred!=='boolean')||
    !validFiles(t.files,t)||t.files.length!==(t.files_deferred===true?0:Math.min(t.file_count,128)))
    throw Error('Invalid transfer');
  return {...t,title:t.name,up:t.up_rate,down:t.down_rate,paused:t.state==='paused',
    kind:t.file_count>1?'folder':/\.iso$/i.test(t.name)?'disc':'file',
    progress:t.size?100*(t.verified_bytes/requiredBytes(t)):0,
    ratio:t.downloaded?t.uploaded/t.downloaded:null};
}

// All rows share observation times. Store only changes per transfer, including
// its first observation so newly added rows never inherit earlier coverage.
const timeline=[],traces=new Map();
// A successful edit can precede publication of the new action or priority version.
const stalePriorities=new Map(),staleLabels=new Map();
let transferLabels=false,locations=false;
const awaitingLocation=new Map();
const checkingLocation=l=>l?.status==='moving'||l?.status==='relinking';
const waitingLocation=id=>!!awaitingLocation.get(id)?.version;
const lockedLocation=t=>checkingLocation(t?.location)||t?.location?.status==='held'||waitingLocation(t?.id);
function validLocation(l,t){
  return l&&['file','folder'].includes(l.kind)&&(l.kind!=='file'||t.file_count===1)&&
    ['ready','moving','relinking','moved','relinked','failed','cancelled','held'].includes(l.status)&&
    (l.kind==='file'||!['moving','moved','held'].includes(l.status))&&
    (l.status!=='ready'||l.checked_bytes===0)&&
    integers(l,['checked_bytes'])&&l.checked_bytes<=t.size&&
    !t.selection&&!t.can_select_files&&(t.paused||(t.state==='error'&&l.kind==='file'&&
      ['held','moved','cancelled'].includes(l.status)));
}
let limits=null,awaitingLimits=null;
let readOnly=null,pausedImport=false,daemonHistory=false,cursor=null,positions=new Map();
const aging=new Set();
function trackAges(t){
  if(t.io&&eventAges.some(k=>t.io[k]!=null))aging.add(t);
}
function resetHistory(){
  timeline.length=0;
  traces.clear();
}
function recordHistory(){
  while(timeline.length&&observed-timeline[0].at>=60000)timeline.shift();
  if(timeline.at(-1)?.at===observed)timeline.pop();
  let up=0,down=0;
  for(const t of data){
    up+=t.up;
    down+=t.down;
    if(daemonHistory)continue;
    let series=traces.get(t.id);
    if(!series){
      series=[];
      traces.set(t.id,series);
    }
    // Keep the value in effect at the oldest remaining observation.
    while(series.length>1&&series[1].at<=(timeline[0]?.at??observed))series.shift();
    const last=series.at(-1);
    if(last&&last.peers===t.peers&&last.want===t.interested&&last.down===t.down&&last.up===t.up)continue;
    if(last?.at===observed)series.pop();
    series.push({at:observed,peers:t.peers,want:t.interested,down:t.down,up:t.up});
  }
  timeline.push({at:observed,up,down});
}
function samples(id){
  const slots=Array(60).fill(null);
  const series=id===null?timeline:traces.get(id);
  if(!series)return slots;
  let index=-1;
  for(const tick of timeline){
    while(index+1<series.length&&series[index+1].at<=tick.at)index++;
    const age=Math.round((observed-tick.at)/1000);
    if(index>=0&&age<60)slots[59-age]=id===null?tick:{...series[index],at:tick.at};
  }
  return slots;
}
function accept(snapshot,since){
  const {base_cursor:base,cursor:next,transfer_count:total,transfers,elapsed_ms:elapsed}=snapshot;
  const delta=base!==undefined;
  const history=snapshot.activity_history===true;
  const paths=snapshot.locations===true;
  if((snapshot.locations!==undefined&&!paths)||(delta&&paths!==locations))throw Error('Invalid location capability');
  const labels=snapshot.transfer_labels===true;
  if((snapshot.transfer_labels!==undefined&&!labels)||(delta&&labels!==transferLabels))
    throw Error('Invalid label capability');
  if((snapshot.activity_history!==undefined&&typeof snapshot.activity_history!=='boolean')||
    (delta&&history!==daemonHistory))throw Error('Invalid history capability');
  if(typeof snapshot.read_only!=='boolean'||(snapshot.paused_import!==undefined&&typeof snapshot.paused_import!=='boolean'))
    throw Error('Invalid capabilities');
  if((snapshot.interface!==undefined||snapshot.interface_status!==undefined)&&
    (typeof snapshot.interface!=='string'||!snapshot.interface.trim()||!['bound','held'].includes(snapshot.interface_status)))
    throw Error('Invalid interface');
  if(!integers(snapshot,['sequence','observed_ms'])||snapshot.observed_ms>8640000000000000)
    throw Error('Invalid timestamp');
  if(!Array.isArray(transfers)||transfers.length>10000)throw Error('Invalid transfers');
  if(delta||next!==undefined||total!==undefined){
    if(typeof next!=='string'||!/^[a-f0-9]{16}$/.test(next)||next===since||typeof snapshot.paused_import!=='boolean'||
      total!==(delta?data.length:transfers.length))throw Error('Invalid snapshot metadata');
  }
  if(delta&&(!since||base!==since||since!==cursor||
    snapshot.sequence<=sequence||snapshot.read_only!==readOnly))throw Error('Invalid snapshot base');
  if(delta?(!integers(snapshot,['elapsed_ms'])||elapsed>maxAge):elapsed!==undefined)
    throw Error('Invalid snapshot interval');

  const caps=snapshot.limits;
  if(caps!==undefined&&(!caps||!validLimit(caps.upload_kib_s)||!validLimit(caps.download_kib_s)||
    typeof caps.version!=='string'||!/^[a-f0-9]{16}$/.test(caps.version)))throw Error('Invalid speed limits');

  // Stage all replacements before touching rows, edit guards or history.
  const rows=transfers.map(transfer);
  const indices=new Map();
  for(const t of rows){
    if(t.location!==undefined&&(!paths||!validLocation(t.location,t)))throw Error('Invalid location');
    if(labels?labelError(t.labels):t.labels!==undefined)throw Error('Invalid labels');
    if((paths||labels||history||next!==undefined)&&!t.action_version)throw Error('Missing action version');
    if((paths||labels||history||next!==undefined)&&!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(t.id))throw Error('Invalid transfer ID');
    if(indices.has(t.id)||(delta&&!positions.has(t.id)))throw Error('Invalid transfer identity');
    indices.set(t.id,indices.size);
  }
  if(delta){
    // Omitted rows keep their event instants. Advance their ages by the
    // daemon's monotonic interval, even if the wall clock moved backwards.
    for(const t of aging)if(!indices.has(t.id))
      for(const k of eventAges)if(t.io[k]>maxAge-elapsed)throw Error('Invalid event age');
    for(const t of rows)aging.delete(data[positions.get(t.id)]);
    for(const t of aging)for(const k of eventAges)if(t.io[k]!=null)t.io[k]+=elapsed;
    for(const t of rows)data[positions.get(t.id)]=t;
  }else{
    data=rows;
    positions=indices;
    aging.clear();
    for(const id of traces.keys())if(!positions.has(id))traces.delete(id);
  }
  for(const t of rows)trackAges(t);
  for(const [id,version] of stalePriorities)
    if(data[positions.get(id)]?.priority_version!==version)stalePriorities.delete(id);
  if(snapshot.sequence<sequence||snapshot.observed_ms<observed||history!==daemonHistory)resetHistory();
  if(snapshot.sequence<=sequence||snapshot.read_only!==readOnly||history!==daemonHistory)resetActivity();
  locations=paths;
  // At most one ticket per present transfer. Publication releases the write
  // lock; the next private detail read reconciles the operation identity.
  for(const [id,accepted] of awaitingLocation){
    const t=data[positions.get(id)];
    if(!paths||snapshot.read_only||!t?.location)awaitingLocation.delete(id);
    else if(t.action_version!==accepted.version)accepted.version=null;
  }
  transferLabels=labels;
  for(const [id,version] of staleLabels)
    if(!labels||data[positions.get(id)]?.action_version!==version)staleLabels.delete(id);
  daemonHistory=history;
  limits=caps??null;
  if(limits?.version!==awaitingLimits)awaitingLimits=null;
  readOnly=snapshot.read_only;
  pausedImport=snapshot.paused_import===true;
  sequence=snapshot.sequence;
  observed=snapshot.observed_ms;
  cursor=next??null;
  recordHistory();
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
    if(t.web_seed&&(activeMirror||(!t.peers&&!t.io?.writes)))return ['Web seeds','Inspect sources',2];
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
