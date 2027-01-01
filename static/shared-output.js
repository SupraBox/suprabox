// Only the owner runs the audio engine. The mirror has no audio elements.
;(()=>{
 const t=playerText
 let restore=null,attempted=null
 let retryEvents=0,room=null,remote=null,dirty=0,clear=false,transport=null,wake=()=>{},listeningForEvents=false
 const filesOf=items=>items.map(item=>item.files[bestSource(item.files)]?.id)
 const hydrate=tracks=>tracks.map(r=>({title:r.title,artist:r.artist,album:r.album,cover:r.fileId,
  files:r.files?.length?r.files:[{id:r.fileId,codec:r.codec,seconds:r.durationMs/1000}]}))
 function error(){
  el('castStatus').textContent=t('Session modifiée ou piste indisponible. Vérifie la sortie.','Session changed or track unavailable. Check your output.')
 }
 function hide(){
  if(!remote)return
  remote=null
  window.sessionView?.hide()
  syncHeaderPlayer()
 }
 function claim(){
  restore=null
  hide()
  clear=false
  dirty++
  setTimeout(wake,80)
 }
 function relinquish(){
  if(!queue.length)return
  if(cast.device)cast.sessionControl?.('stop')
  window.supraRadio?.cancel()
  listening.finish('stop')
  stop()
  queue=[]
  emptyPlayer()
 }
 function populate(passive=false){
  if(!remote)throw Error()
  el('dock').classList.remove('emptyPlayer')
  const {tracks,index,playing,position,received}=remote
  const time=Math.max(0,Math.min(tracks[index].durationMs-1,position+(playing?performance.now()-received:0)))/1000
  queue=hydrate(tracks)
  at=index
  playerResume.begin(false)
  if(passive){
   restore=attempted=remote.revision
   hide()
   setTimeout(wake,80)
  }else claim()
  return time
 }
 // Only an explicit user action can hand the transport back to a browser.
 let handingOff=false
 async function releaseServer(){
  const viewed=remote,run=generation
  if(handingOff||!viewed?.receiver)throw Error()
  handingOff=true
  try{
   await transport({action:'sessionCommand',revision:viewed.revision,verb:'stop'})
   if(!playerAccount.active||run!==generation||remote?.revision!==viewed.revision)throw Error()
   return viewed.receiver
  }finally{handingOff=false;setTimeout(wake,150)}
 }
 async function takeForDLNA(){
  if(remote?.receiver)await releaseServer()
  return populate()
 }
 async function playOnReceiver(items,append){
  try{
   if(append&&remote.tracks.length+items.length>500)throw Error()
   const receiver=await releaseServer()
   if(!cast.pinReceiver(receiver))throw Error()
   if(append){
    const time=populate()
    queue.push(...items)
    load(at,undefined,null,null,time,true)
   }else{
    claim()
    window.supraPlay(items)
   }
  }catch{error()}
 }
 async function command(verb,arg){
  if(!remote)return
  if(verb==='devices')return window.openBrowserRemote()
  if(verb==='expand'){choosePanel(el('panel').hidden);return}
  if(verb==='solo')return playerOnly(!previousView)
  if(verb==='mask')return maskPlayer()
  if(verb==='take'&&remote.receiver)return
  if(verb==='take'&&remote.owner)return window.supraTakePeer(remote.owner)
  if(verb==='take'||(remote.offline&&verb==='toggle')){
   const time=populate()
   load(at,undefined,null,null,time)
   return
  }
  if(verb==='clear'&&!confirm(t('Vider la file de cette session ?','Clear this session queue?')))return
  try{
   await transport({action:'sessionCommand',revision:remote.revision,verb,arg})
   setTimeout(wake,150)
  }catch{error()}
 }
 async function startQueue(files,index,ms,valid){
  const run=generation
  const response=await fetch('/api/playlists/resume',{method:'POST',headers:{'Content-Type':'application/json','X-SupraBox':playerAccount.csrf},
   body:JSON.stringify({action:'reload',revision:null,queue:files.map((fileId,i)=>({fileId,occurrenceId:String(i)})),
    variants:files.map((_,i)=>String(i)),currentId:String(index),positionMs:0})})
  if(!response.ok)throw Error()
  const data=await response.json()
  if(run!==generation||!playerAccount.active||!valid()||data.queue.length!==files.length||data.queue.some((t,i)=>t.fileId!==files[i]))throw Error()
  queue=hydrate(data.queue)
  claim()
  load(index,undefined,null,null,ms/1000)
 }
 async function apply({verb,arg,castId,webId}){
  const valid=()=>castId?cast.device===castId:webId?!cast.device&&window.supraSharedTab?.(webId):true
  if(!valid())throw Error()
  if(!queue[at]||compareQueue||secret!==null)return
  if(verb==='destination'){cast.selectFromHA(arg);return}
  if(verb==='playlistAt'){await startQueue(arg.files,arg.index,0,valid);return}
  if(verb==='playlist'){await startQueue(arg,0,0,valid);return}
  if(verb==='clear'){el('close').click();return}
  if(verb==='stop'){el('stopPlayback').click();return}
  if(verb==='toggle'||verb==='seek'){
   if(cast.device){cast.sessionControl(verb,arg);return}
   if(verb==='toggle')el('play').click()
   else{
    el('time').value=arg/1000
    el('time').dispatchEvent(new Event('input'))
   }
   return
  }
  if(verb==='append'){
   const run=generation
   const response=await fetch('/api/playlists/resume',{method:'POST',headers:{'Content-Type':'application/json','X-SupraBox':playerAccount.csrf},
    body:JSON.stringify({action:'reload',revision:null,queue:arg.map((fileId,i)=>({fileId,occurrenceId:String(i)})),
     variants:arg.map((_,i)=>String(i)),currentId:'0',positionMs:0})})
   if(!response.ok)throw Error()
   const data=await response.json()
   if(run!==generation||!playerAccount.active||data.queue.length!==arg.length)throw Error()
   arg=hydrate(data.queue)
  }
  const edited=sessionQueue.edit(queue,at,verb,arg)
  queue=edited.items
  if(['jump','next','previous'].includes(verb))load(edited.index)
  else{at=edited.index;cancelNext();draw();prepareNext()}
 }
 async function events(cursor,device){
  if(performance.now()<retryEvents||listeningForEvents||!cursor||!window.ReadableStream)return
  listeningForEvents=true
  try{
   const r=await fetch('/api/player/browsers',{method:'POST',headers:{'Content-Type':'application/json','X-SupraBox':playerAccount.csrf},
     signal:AbortSignal.timeout(18000),body:JSON.stringify({...device,action:'events',shared:true,cursor})})
   if(r.status===204)retryEvents=performance.now()+15000
   if(r.status===200&&r.headers.get('Content-Type')?.includes('text/event-stream')){await r.text();wake()}
  }catch{}finally{listeningForEvents=false}
 }
 async function sync(result,device,request,refresh,stamp){
  wake=refresh
  if(!result.room||!window.sessionView||!playerAccount.active)return
  transport=data=>request({...device,...data,shared:true})
  const next=result.room
  if(dirty!==stamp||handingOff)return
  const pending=restore
  restore=null
  if(next.local||!next.active||next.receiver){dirty=0;clear=false;attempted=null}
  room=next
  if(next.local){
   hide()
   for(const cmd of next.commands||[]){
    try{await apply(cmd)}catch{error()}
   }
   if(next.commands?.length)setTimeout(wake,120)
  }else if(!next.active){
   if(pending&&queue.length)relinquish()
   if(remote){hide();emptyPlayer()}
  }else if(!compareQueue&&secret===null&&!dirty){
   if(queue.length&&!queue.every(item=>item.files.some(f=>libraryId(f.id))))return
   const canRestore=()=>!next.receiver&&!next.owner&&!next.playing&&!document.hidden&&!cast.device&&!comparison&&
    !result.peers.some(p=>p.invited||p.track?.playing)
   if(queue.length)relinquish()
   const before=generation
   // The server replaces its queue id whenever the track list changes.
   const sameList=next.receiver&&remote?.receiver&&next.revision.split('.')[0]===remote.revision.split('.')[0]
   let tracks=sameList||remote?.revision===next.revision?remote.tracks:null
   if(!tracks){
    try{tracks=(await transport({action:'sessionTracks',revision:next.revision})).tracks}
    catch{
     if(next.receiver)setTimeout(wake,700)
     else hide()
     error()
     return
    }
   }
   if(!playerAccount.active||dirty||!tracks?.[next.index]||compareQueue||secret!==null)return
   remote={...next,offline:!next.receiver&&!next.owner,received:performance.now(),tracks}
   el('dock').hidden=false
   el('dock').classList.remove('emptyPlayer')
   if(canRestore()&&!queue.length&&before===generation&&attempted!==next.revision){
    const time=populate(true)
    load(at,undefined,time)
   }else window.sessionView.show(remote,command)
   syncHeaderPlayer()
  }
  if(next.active&&(result.peers.length||next.local))events(next.event,device)
 }
 window.sharedOutput={sync,playOnReceiver,get receiver(){return remote?.receiver||(!dirty&&room?.receiver)},startQueue,claim,takeForDLNA,command,get remote(){return remote},get stamp(){return dirty},get restore(){return restore},
  get clear(){return clear},get active(){return !!room?.active},
  cleared(){restore=null;hide();dirty=0;clear=true;setTimeout(wake,20)},
  append(items){const ids=filesOf(items);if(ids.every(f=>libraryId(f)))command('append',ids);else error()},
  reset(){restore=attempted=null;hide();room=null;dirty=0;clear=false},
  transferred(){claim()},
  get sending(){return dirty>0}
 }
})()
