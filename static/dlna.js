// Keep control in the persistent shell, including when its iframe navigates.
const cast=(()=>{
 const uiText=window.supraT||(fr=>fr)
 // Translate only known API messages, never device names or music metadata.
 const messages={
  'Relais Linux hors ligne. Vérifie sa connexion à SupraBox.':'Linux relay offline. Check its connection to SupraBox.',
  'Relais Linux hors ligne ou modifié. Relance la découverte.':'Linux relay offline or changed. Discover devices again.',
  'Le relais Linux ne répond pas. Vérifie le récepteur avant de réessayer.':'Linux relay not responding. Check the receiver before retrying.',
  'En mode relais, configure les récepteurs sur le relais Linux.':'In relay mode, configure receivers on the Linux relay.',
  'Aucun récepteur autorisé disponible.':'No allowed receiver available.',
  'Commande refusée par le relais ou le récepteur.':'Command refused by the relay or receiver.',
  'Relais Linux occupé.':'Linux relay busy.',
  'Récepteur invalide.':'Invalid receiver.',
  'Réponse du relais invalide.':'Invalid relay response.',
  'Adresse HTTP IPv4 privée requise sur le même appareil.':'A private HTTP IPv4 address on the same device is required.',
  'Réponse UPnP refusée.':'UPnP response rejected.',
  'Aucun service AVTransport sur ce récepteur.':'No AVTransport service on this receiver.',
  'Aucune réponse DLNA. Vérifie que le récepteur est allumé et que le réseau de SupraBox laisse passer la découverte SSDP (UDP 1900).':'No DLNA response. Check that the receiver is on and the SupraBox network allows SSDP discovery (UDP 1900).',
  'Réponse DLNA reçue sans adresse HTTP locale valide. Vérifie l’adresse annoncée par le pont.':'The DLNA response did not contain a valid local HTTP address. Check the address advertised by the bridge.',
  'Des appareils répondent, mais aucune sortie audio compatible n’est accessible. Vérifie le service AVTransport et l’accès à la description UPnP.':'Devices responded but no compatible audio output is accessible. Check AVTransport and access to the UPnP description.',
  'Lecture refusée par le récepteur (UPnP 701).':'Playback refused by the receiver (UPnP 701).',
  'Le récepteur ne confirme pas son arrêt.':'The receiver did not confirm stopping.',
  'Déplacement refusé.':'Seek refused.',
  'Format refusé par le récepteur.':'Receiver rejected the format.',
  'Format ou URL refusé. Essaie une autre source et vérifie l’accès LAN.':'Format or URL rejected. Try another source and check LAN access.',
  'Trop de lectures simultanées.':'Too many simultaneous streams.',
  'Deux conversions sont déjà en cours de lecture.':'Two transcoded streams are already playing.',
  'La source du récepteur a changé.':'Receiver source changed.',
  'Déplacement refusé par la sortie. Essaie le mode MP3.':'Output refused seek. Try MP3 mode.',
  'Relance la lecture pour te déplacer sur cette sortie.':'Restart playback to seek on this output.',
  'Session expirée.':'Session expired.',
  'Relance la recherche du récepteur.':'Search for the receiver again.',
  'Cette sortie ne déclare pas le WMA. Choisis Automatique ou MP3.':'This output does not advertise WMA. Choose Auto or MP3.',
  'Format original non annoncé par la sortie.':'The output does not advertise the original format.',
  'WMA annoncé par la sortie.':'WMA advertised by the output.',
  'Format original refusé.':'Original format refused.',
  'Session expirée. Sélectionne à nouveau la sortie.':'Session expired. Select an output again.',
  'Original reçu sans démarrage.':'Original received but playback did not start.',
  'Lecture impossible. Vérifie le format et l’accès LAN du récepteur.':'Cannot play. Check format and receiver LAN access.',
  'Recherche déjà en cours.':'Search already in progress.',
  'Recherche SSDP impossible. Vérifie le réseau du conteneur SupraBox.':'SSDP discovery failed. Check the SupraBox container network.',
  'Limite de récepteurs atteinte.':'Receiver limit reached.'
 }
 const messageFor=text=>Object.hasOwn(messages,text)?uiText(text,messages[text]):text
 const dialog=el('outputs'), status=el('castStatus'), playButton=el('play')
 let resumeTarget=0,position=null,seekRevision=0,awaitingPosition=false
 function transferTime(){
  const time=device?position:referenceAudio()?.currentTime
  return Number.isFinite(time)&&time>=1?Math.floor(time):0
 }
 let disabled=false
 function available(){
  return !disabled&&window.supraModules?.dlna!==false
 }
 function sync(enabled){
  disabled=enabled===false
  el('output').hidden=false
  if(available()){standalone.request();return}
  standalone.clear()
  const remote=!!device,time=transferTime()
  session=null
  reset()
  for(const id of receivers.keys())if(id)receivers.delete(id)
  if(remote&&playerAccount.active&&queue[at])load(at,undefined,time,null,0,true)
 }
 let session,sessionDevice,device='',pending=Promise.resolve(),timer,seenPlaying,started,paused
 async function send(action,params={},retry=true){
  if(!available()){
   sync(false)
   throw Error(uiText('DLNA désactivé.','DLNA disabled.'))
  }
  const signal=action==='discover'?AbortSignal.timeout(30000):['status','recover'].includes(action)?AbortSignal.timeout(18000):undefined
  if(!playerAccount.active)throw Error(uiText('Session terminée.','Session ended.'))
  const token=playerAccount.csrf
  const response=await fetch(playerAccount.admin?'/listen/dlna':'/listen/outputs',{method:'POST',signal,
   headers:{'Content-Type':'application/json','X-SupraBox':token},
   body:JSON.stringify({action,...params})})
  const data=await response.json().catch(()=>({}))
  if(!playerAccount.active)throw Error(uiText('Session terminée.','Session ended.'))
  if(!available()||data.disabled===true){
   sync(false)
   throw Error(uiText('DLNA désactivé.','DLNA disabled.'))
  }
  if(response.status===401||response.status===403){
   if(await playerAccount.verify()&&retry){
    if(action==='discover')return send(action,params,false)
    if(action==='status'&&token!==playerAccount.csrf&&params.session===session&&device){
     throw Object.assign(Error('Session refreshed'),{temporary:true})
    }
   }
   throw Error(uiText('Session expirée. Rouvre la sortie audio et relance la recherche.','Session expired. Reopen audio output and search again.'))
  }
  if(action==='status'&&([408,429,500,502,503,504].includes(response.status)||
     (response.status===422&&/^(Commande DLNA en cours|Relais Linux occupé|Le relais Linux ne répond pas|Relais Linux hors ligne)/.test(data.error)))){
   throw Object.assign(Error(messageFor(data.error||'Commande DLNA impossible.')),{temporary:true})
  }
  for(const field of ['reason','diagnostic','error'])if(data[field])data[field]=messageFor(data[field])
  if(response.status===410&&data.code==='ended')return {ended:true}
  if(!response.ok&&data.code==='play701')throw Object.assign(Error(data.error),{code:data.code})
  if(!response.ok)throw Error(data.error||({415:uiText('Format non pris en charge.','Unsupported format.'),409:uiText('Fichier modifié. Actualise la bibliothèque.','File changed. Refresh the library.')})[response.status]||uiText('Commande DLNA impossible.','DLNA command failed.'))
  return data
 }
 function serial(fn){
  const run=generation
  pending=pending.then(()=>fn(run)).catch(error=>{
   if(run===generation){
    confirming(false)
    status.textContent=error.message
    playButton.textContent=session?uiText('Réessayer','Retry'):uiText('Lecture','Play')
   }
  })
 }
 const receivers=new Map([['',{name:uiText('Cet appareil','This device')}]])
 let takeOutput=false,choice='',profileMode='auto',searching=false
 const name=id=>receivers.get(id).name
 const sourceLine=el('source')
 const reduced=matchMedia('(prefers-reduced-motion: reduce)')
 function scrollSource(){
  const content=sourceLine.querySelector('.routeText')
  if(!content)return
  content.getAnimations().forEach(a=>a.cancel())
  const distance=content.scrollWidth-sourceLine.clientWidth
  if(reduced.matches||distance<2||!sourceLine.clientWidth)return
  const end='translateX(-'+distance+'px)'
  content.animate([{transform:'none',offset:0},{transform:'none',offset:.2},
   {transform:end,offset:.8},{transform:end,offset:1}],
   {duration:Math.max(4200,distance*52),iterations:Infinity,direction:'alternate',easing:'linear'})
 }
 const routeObserver=new ResizeObserver(scrollSource)
 routeObserver.observe(sourceLine)
 reduced.addEventListener('change',scrollSource)
 function showRoute(format){
  const content=document.createElement('i')
  content.className='routeText'
  content.textContent=format+' → '+name(device)
  sourceLine.replaceChildren(content)
  requestAnimationFrame(scrollSource)
 }
 function target(){
  el('targetName').textContent=name(device)
  el('output').setAttribute('aria-label',uiText('Mes appareils · ','My devices · ')+name(device))
  el('output').title=uiText('Mes appareils · ','My devices · ')+name(device)
  el('output').classList.toggle('casting',!!device)
  if(!dialog.open)showSound(device)
 }
 const wma=el('profile').querySelector('[value=wma]')
 async function checkWma(){
  const id=choice
  wma.disabled=true
  wma.textContent=uiText('WMA · vérification…','WMA · checking…')
  if(!id){wma.textContent=uiText('WMA · choisis une sortie','WMA · choose an output');return}
  let supported=false
  try{supported=(await send('formats',{device:id})).wma===true}catch{}
  if(choice!==id)return
  wma.disabled=!supported
  wma.textContent=supported?'WMA · 192 kb/s':uiText('WMA · non annoncé','WMA · not advertised')
  preview()
 }
 const mirror=()=>!!window.sharedOutput?.remote
 let transferring=false,adopt=null,projectionId=null
 const soundBar=document.createElement('div')
 soundBar.className='receiverSound'
 soundBar.hidden=true
 el('devices').after(soundBar)
 const compact=document.createElement('div')
 compact.id='castVolume'
 compact.hidden=true
 const controls=document.createElement('div')
 controls.id='castControls'
 el('output').before(controls)
 controls.append(el('output'),compact)
 const offlineList=document.createElement('div')
 offlineList.id='offlineReceivers'
 soundBar.after(offlineList)
 let offline=[]
 function paintOffline(){
  offlineList.replaceChildren()
  for(const entry of offline){
   const row=document.createElement('div'),label=document.createElement('span'),forget=document.createElement('button')
   label.textContent=entry.name+uiText(' · Hors ligne',' · Offline')
   forget.textContent=uiText('Oublier','Forget')
   forget.setAttribute('aria-label',forget.textContent+' '+entry.name)
   forget.onclick=async()=>{
    forget.disabled=true
    try{
     await send('forget',{key:entry.key})
     offline=offline.filter(r=>r.key!==entry.key)
     paintOffline()
    }catch(error){el('discovery').textContent=error.message;forget.disabled=false}
   }
   row.append(label,forget)
   offlineList.append(row)
  }
 }
 let soundTarget='',soundState={},soundBusy=false
 let pendingSteps=0,inFlight=0,volumeTimer,volumeEpoch=0
 function queueVolume(delta){
  if(!Number.isInteger(soundState.volume))return
  pendingSteps=Math.max(-12,Math.min(12,pendingSteps+delta))
  paintSound()
  if(!soundBusy&&!volumeTimer)volumeTimer=setTimeout(flushVolume,100)
 }
 async function flushVolume(){
  volumeTimer=null
  if(soundBusy||!pendingSteps||!soundTarget)return
  const id=soundTarget,epoch=volumeEpoch
  soundBusy=true
  inFlight=Math.max(-3,Math.min(3,pendingSteps))
  pendingSteps-=inFlight
  try{
   const data=await send('volume',{device:id,value:String(inFlight)})
   if(epoch===volumeEpoch){
    if(!Number.isInteger(data.volume))throw Error()
    Object.assign(soundState,data)
   }
  }catch{
   if(epoch===volumeEpoch){
    pendingSteps=0
    el('discovery').textContent=uiText('Volume non confirmé.','Volume unconfirmed.')
    try{
     const data=await send('sound',{device:id})
     if(epoch===volumeEpoch)soundState=data
    }catch{}
   }
  }finally{
   soundBusy=false
   inFlight=0
   if(epoch!==volumeEpoch){if(soundTarget)adjust('sound')}
   else{paintSound();if(pendingSteps)flushVolume()}
  }
 }
 function soundButton(label,text,action,value){
  const button=document.createElement('button')
  button.type='button'
  button.textContent=text
  button.setAttribute('aria-label',label)
  button.title=label
  button.onclick=()=>action==='volume'&&receivers.get(soundTarget)?.batchVolume?queueVolume(Number(value)):adjust(action,value)
  soundBar.append(button)
  return button
 }
 function paintSound(){
  soundBar.replaceChildren()
  const {mute,relative,volumeVia}=soundState
  const change=pendingSteps+inFlight
  const volume=Number.isInteger(soundState.volume)?Math.max(0,Math.min(100,soundState.volume+change*(volumeVia==='CEC'?1:volumeVia==='AirPlay'?2:5))):undefined
  const reading=(change?'≈ ':'')+volume
  if(relative||Number.isInteger(volume)){
   soundButton(uiText('Baisser le volume','Volume down'),'−','volume','-1').disabled=!relative&&volume<=0
   const readout=document.createElement('output')
   readout.textContent=relative?'Volume':(volumeVia||'Volume')+' · '+reading
   soundBar.append(readout)
   soundButton(uiText('Monter le volume','Volume up'),'+','volume','1').disabled=!relative&&volume>=100
  }
  if(typeof mute==='boolean'){
   const label=uiText('Sourdine','Mute')
   soundButton(label,label,'mute',mute?'0':'1').setAttribute('aria-pressed',String(mute))
  }
  soundBar.hidden=!soundBar.children.length
  compact.replaceChildren()
  compact.hidden=!device||device!==soundTarget||soundBar.hidden||!playerAccount.active||!available()
  if(compact.hidden)return
  const buttons=[...soundBar.querySelectorAll('button')]
  const hasLevel=relative||Number.isInteger(volume)
  function copy(b){
   const c=b.cloneNode(true)
   c.onclick=b.onclick
   compact.append(c)
   return c
  }
  if(hasLevel)copy(buttons[0])
  if(typeof mute==='boolean'){
   const b=copy(buttons.at(-1))
   b.innerHTML='<svg aria-hidden="true" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 9h4l5-4v14l-5-4H3z"/><path d="'+(mute?'M16 10l5 5m0-5-5 5':'M16 9a5 5 0 0 1 0 6m3-9a9 9 0 0 1 0 12')+'"/></svg>'
   if(Number.isInteger(volume))b.title+=' · '+volume
  }
  if(hasLevel)copy(buttons[1])
  if(volumeVia&&hasLevel){
   const meter=document.createElement('output')
   meter.textContent=volumeVia+' · '+reading
   compact.append(meter)
  }
 }
 async function adjust(action,value){
  const id=soundTarget
  if(!id||soundBusy)return
  soundBusy=true
  const origin=compact.contains(document.activeElement)?compact:soundBar
  const focused=document.activeElement?.getAttribute('aria-label')
  for(const b of document.querySelectorAll('.receiverSound button,#castVolume button'))b.disabled=true
  try{
   const data=await send(action,{device:id,value})
   if(id!==soundTarget)return
   if(action==='sound')soundState=data
   else{
    if(data.relative)delete soundState.volume
    if(Number.isInteger(data.volume))delete soundState.relative
    Object.assign(soundState,data)
   }
  }catch(error){
   if(id===soundTarget&&action!=='sound')el('discovery').textContent=error.message
  }finally{
   soundBusy=false
   if(id!==soundTarget){if(soundTarget)adjust('sound')}
   else{
    paintSound()
    if(pendingSteps)flushVolume()
    if(action!=='sound')Array.from(origin.querySelectorAll('button')).find(b=>b.getAttribute('aria-label')===focused)?.focus({preventScroll:true})
   }
  }
 }
 function showSound(id){
  const current=receivers.get(id)
  if(current&&offline.some(r=>r.ip===current.ip&&r.name===current.name))id=''
  if(soundTarget===id){if(!soundBusy)paintSound();return}
  clearTimeout(volumeTimer)
  volumeTimer=null
  volumeEpoch++
  pendingSteps=inFlight=0
  soundTarget=id
  soundState={}
  paintSound()
  if(id)adjust('sound')
 }
 dialog.addEventListener('close',()=>showSound(device))
 const firstSource=document.createElement('select')
 const sourceLabel=document.createElement('label')
 sourceLabel.textContent=uiText('Source préférée','Preferred source')
 firstSource.id='firstSource'
 sourceLabel.htmlFor=firstSource.id
 for(const codec of ['','FLAC','Opus','MP3'])firstSource.add(new Option(codec||uiText('Automatique','Automatic'),codec))
 firstSource.onchange=()=>preview()
 el('advanced').before(sourceLabel,firstSource)
 const compatibility=document.createElement('details')
 compatibility.id='receiverCompatibility'
 compatibility.hidden=true
 const heading=document.createElement('summary')
 const result=document.createElement('p'),adaptations=document.createElement('ul')
 result.setAttribute('role','status')
 const resetModes=document.createElement('button')
 resetModes.type='button'
 resetModes.textContent=uiText('Réinitialiser les compatibilités','Reset compatibility')
 compatibility.append(heading,result,adaptations,resetModes)
 el('advanced').before(compatibility)
 const modes={
  pause:uiText('Pause logicielle','Software pause'),
  next:uiText('Piste suivante gérée par SupraBox','Next track handled by SupraBox'),
  mute:uiText('Sourdine · dernier ordre mémorisé','Mute · last command remembered'),
  volume:uiText('Volume par touches + et −','Volume via + and − keys')
 }
 let compatRequest=0
 async function compatibilityInfo(reset=false){
  const id=choice,seq=++compatRequest
  clearCompatibility()
  if(!id||!compatibility.open||!dialog.open)return
  result.textContent=uiText('Vérification…','Checking…')
  try{
   const data=await send(reset?'resetCompatibility':'compatibility',{device:id})
   if(seq!==compatRequest||choice!==id||!dialog.open)return
   if(!Array.isArray(data.fallbacks))throw Error(uiText('Diagnostic indisponible.','Diagnostics unavailable.'))
   for(const flag of data.fallbacks){
    const row=document.createElement('li')
    row.textContent=flag.startsWith('seek.')?uiText('Déplacement par extrait · ','Seek via clip · ')+flag.slice(5).toUpperCase():modes[flag]
    adaptations.append(row)
   }
   resetModes.hidden=!adaptations.childElementCount
   result.textContent=reset?uiText('Réinitialisé. Les fonctions natives seront réessayées à la prochaine utilisation.','Reset. Native controls will be tried again on next use.'):
    resetModes.hidden?uiText('Aucune adaptation mémorisée.','No adaptations saved.'):
    uiText('Après une mise à jour du firmware, réinitialise ces choix pour réessayer les fonctions natives.','After a firmware update, reset these choices to retry native controls.')
   if(reset&&id===soundTarget&&!soundBusy)adjust('sound')
  }catch(error){
   if(seq===compatRequest)result.textContent=error.message
  }
 }
 function clearCompatibility(){
  resetModes.hidden=true
  adaptations.replaceChildren()
  result.textContent=''
 }
 compatibility.ontoggle=()=>compatibilityInfo()
 resetModes.onclick=()=>compatibilityInfo(true)
 dialog.addEventListener('close',()=>{compatibility.open=false;compatRequest++})
 function preview(){
  if(compatibility.dataset.receiver!==choice){
   compatRequest++
   compatibility.dataset.receiver=choice
   compatibility.open=false
   compatibility.hidden=!choice||!playerAccount.admin
   heading.textContent=choice?uiText('Compatibilité · ','Compatibility · ')+name(choice):''
   clearCompatibility()
  }
  const empty=!mirror()&&!queue[at]
  sourceLabel.hidden=firstSource.hidden=!empty||standalone.active()
  const changed=choice!==device||(choice&&(profileMode!==el('profile').value||empty&&firstSource.value!==preferred))
  el('applyOutput').hidden=!changed||choice!==device||!choice
  el('applyOutput').disabled=transferring||(mirror()&&!choice)||!!choice&&el('profile').value==='wma'&&wma.disabled
  el('applyOutput').textContent=uiText('Appliquer le format','Apply format')
  standalone.render()
  for(const radio of el('devices').querySelectorAll('input')){
   radio.disabled=transferring||standalone.active()||(!radio.value&&mirror())
  }
  showSound(available()&&playerAccount.active?(dialog.open?(standalone.receiver()||device||choice):device):'')
  if(empty){
   el('switchHint').textContent=changed?uiText('Le prochain titre démarrera sur cet appareil.','The next track will start on this device.'):''
   return
  }
  el('switchHint').textContent=changed?(mirror()||transferTime()?uiText('Reprise si la sortie accepte le déplacement, sinon depuis le début.','Resume if the output supports seeking, otherwise start from the beginning.'):uiText('Le morceau repartira du début.','The track will start from the beginning.'))+(choice?uiText(' La lecture sur cette cible sera remplacée.',' Playback on this device will be replaced.'):''):''
 }
 // The server owns this queue. Closing the dialog or this page must not stop it.
 const standalone=(()=>{
  const box=document.createElement('details'),label=document.createElement('summary')
  const note=document.createElement('p'),controls=document.createElement('div')
  const shortcut=document.createElement('button')
  box.id='serverQueue'
  label.textContent=shortcut.textContent=uiText('Télécommande DLNA','DLNA remote')
  shortcut.hidden=true
  shortcut.type='button'
  shortcut.onclick=()=>{box.open=true;el('output').click()}
  document.body.append(shortcut)
  controls.className='line'
  note.style.overflowWrap='anywhere'
  const scrub=document.createElement('input')
  scrub.type='range'
  scrub.min='0'
  scrub.step='1'
  scrub.style.width='100%'
  scrub.setAttribute('aria-label',uiText('Position sur le récepteur','Receiver position'))
  let editing=false
  scrub.oninput=()=>{
   editing=true
   scrub.setAttribute('aria-valuetext',clock(+scrub.value))
  }
  scrub.onchange=()=>{
   editing=false
   if(!scrub.disabled)request('seek',+scrub.value)
  }
  scrub.onpointercancel=scrub.onblur=()=>{editing=false}
  const destination=document.createElement('select')
  destination.id='queueDestination'
  destination.setAttribute('aria-label',uiText('Sortie de la file autonome','Server queue output'))
  destination.onchange=()=>render()
  box.append(label,note,destination,scrub,controls)
  el('advanced').before(box)
  let current=null,busy=false,pollTimer,revision=0
  function button(action,fr,en){
   const b=document.createElement('button')
   b.type='button'
   b.textContent=uiText(fr,en)
   b.onclick=()=>request(action)
   controls.append(b)
   return b
  }
  const start=button('start','Envoyer la file au serveur','Send queue to server')
  const prev=button('previous','Précédent','Previous')
  const pauseButton=button('pause','Pause','Pause')
  const resume=button('play','Reprendre','Resume')
  const next=button('next','Suivant','Next')
  const stop=button('stop','Arrêter','Stop')
  function render(){
   const active=!!current
   shortcut.hidden=!active||!playerAccount.admin||!available()
   box.hidden=!!device||!!window.sharedOutput?.receiver||!playerAccount.admin
   scrub.hidden=!active||!(current.duration>1)
   scrub.disabled=busy||scrub.hidden
   if(!scrub.hidden&&!editing){
    scrub.max=Math.ceil(current.duration)-1
    scrub.value=current.time||0
    scrub.setAttribute('aria-valuetext',clock(+scrub.value))
   }
   destination.hidden=active
   destination.disabled=busy||transferring||mirror()
   start.hidden=active
   for(const b of [prev,next,stop])b.hidden=!active
   pauseButton.hidden=!active||current.state==='paused'
   resume.hidden=!active||current.state!=='paused'
   for(const b of controls.children)b.disabled=busy
   prev.disabled=busy||!current?.index
   next.disabled=busy||!active||current.index+1>=current.count
   start.disabled=busy||mirror()||transferring||!destination.value||!queue[at]||comparison||secret!==null||!!device
   if(active){
    note.textContent=[current.name,(current.index+1)+' / '+current.count,current.title,
     clock(current.time)+' / '+clock(current.duration),current.output].filter(Boolean).join(' · ')
    el('applyOutput').disabled=true
   }else note.textContent=uiText(
    'Choisis une sortie. Le serveur lit depuis le début du titre actuel, puis la suite de la file, même onglet fermé. Format automatique. La déconnexion arrête la session.',
    'Select an output. The server plays from the start of this track through the queue, even with this tab closed. Automatic format. Signing out ends the session.')
  }
  function clear(){
   revision++
   busy=false
   clearTimeout(pollTimer)
   current=null
   shortcut.hidden=true
   note.textContent=''
   box.open=false
  }
  let inFlight
  function request(action,time){
   if(busy)return inFlight
   return inFlight=perform(action,time)
  }
  async function perform(action,time){
   if(busy||!available()||!playerAccount.admin)return
   const age=revision,run=generation
   let body
   if(action==='start'){
    if(mirror()||transferring||device||!destination.value||comparison||secret!==null||!queue[at])return
    const keys=queue.slice(at).map((t,i)=>t.files[i?bestSource(t.files):selected]?.id)
    if(keys.length>500||!keys.every(libraryId)){
     note.textContent=uiText('Sélectionne 1 à 500 pistes de la bibliothèque.','Select 1 to 500 library tracks.')
     return
    }
    body={action,device:destination.value,keys}
   }else if(action&&current)body={action,id:current.id,revision:current.revision}
   else if(action)return
   if(action==='seek')body.time=time
   clearTimeout(pollTimer)
   busy=true
   render()
   let message=''
   try{
    const response=await fetch('/listen/dlna/queue',body?{method:'POST',
     headers:{'Content-Type':'application/json','X-SupraBox':playerAccount.csrf},
     body:JSON.stringify(body)}:{cache:'no-store'})
    if(!response.ok){
     const failure=await response.json().catch(()=>({}))
     message=failure.code==='play701'?messageFor(failure.error):response.status===409?uiText('Session occupée ou modifiée. Actualise la télécommande.','Busy or changed session. Refresh the remote.'):
      uiText('Commande indisponible. Vérifie la sortie et tes droits.','Command unavailable. Check output and permissions.')
     return
    }
    const data=await response.json()
    if(age!==revision||!playerAccount.admin||!available())return
    current=data.active===true&&!data.personal?data:null
    if(current&&action==='start'&&generation===run&&!device)pause()
    if(current&&action)syncTVAccent(current.device)
    return true
   }catch{
    message=uiText('Télécommande indisponible.','Remote unavailable.')
   }finally{
    if(age===revision){
     busy=false
     preview()
     if(message)note.textContent=message
     if(current&&dialog.open&&box.open)pollTimer=setTimeout(function refresh(){
      if(editing)pollTimer=setTimeout(refresh,1000)
      else request()
     },2000)
    }
   }
  }
  box.ontoggle=()=>{if(box.open)request()}
  dialog.addEventListener('close',()=>clearTimeout(pollTimer))
  // Snapshot only. This independent server queue is neither mirrored nor editable here.
  // Stop the observed revision only, never retry a conflict against a different queue.
  async function stopServerQueue(){
   if(busy)await inFlight
   if(!current)return true
   return !!(await request('stop'))&&!current
  }
  function outputs(rows){
   const keep=destination.value
   destination.replaceChildren(new Option(uiText('Choisir la sortie','Choose output'),''))
   for(const row of rows){
    const id=row.firstChild.value
    if(id)destination.add(new Option(name(id),id))
   }
   destination.value=Array.from(destination.options).some(o=>o.value===keep)?keep:''
  }
  return {render,clear,request,outputs,receiver:()=>current?.device,active:()=>!!current,stopServerQueue}
 })()

 function list(){
  const focused=dialog.querySelector('input[name=receiver]:focus')
  const rows=[]
  for(const [id,d] of receivers){
   const row=document.createElement('label'),radio=document.createElement('input')
   radio.type='radio'
   radio.name='receiver'
   radio.value=id
   radio.checked=id===choice
   radio.onchange=()=>{
    if(transferring||standalone.active()||!dialog.open){list();return}
    choice=id
    if(el('profile').value==='wma'&&id!==device)el('profile').value='auto'
    preview()
    applyOutput()
   }
   const info=document.createElement('span'),title=document.createElement('b'),detail=document.createElement('span')
   if(id&&offline.some(r=>r.ip===d.ip&&r.name===d.name))continue
   title.textContent=d.name
   detail.textContent=id?[d.airplay?'ALAC 16 bits · 44,1 kHz':d.hdmi?'Bridge':'DLNA',d.ip].filter(Boolean).join(' · '):uiText('Navigateur','Browser')
   info.append(title,detail)
   row.append(radio,info)
   if(id===(window.sharedOutput?.receiver?.id||device)){
    const badge=document.createElement('strong')
    badge.textContent=uiText('Sortie actuelle','Current output')
    row.append(badge)
   }
   rows.push(row)
  }
  standalone.outputs(rows)
  el('devices').replaceChildren(el('devices').querySelector('legend'),...rows)
  if(focused)el('devices').querySelector(':checked')?.focus({preventScroll:true})
  preview()
 }
 async function discover(url=''){
  if(searching)return
  searching=true
  el('manual').disabled=el('find').disabled=true
  el('searchProgress').hidden=false
  const message=el('discovery')
  message.textContent=url?uiText('Vérification de l’appareil…','Checking device…'):uiText('Recherche des sorties audio…','Searching for audio outputs…')
  try{
   const {devices,diagnostic,offline:missing=[]}=await send('discover',{url})
   if(!available()||!playerAccount.active)return
   if(!Array.isArray(devices))throw Error(uiText('Réponse DLNA incomplète.','Incomplete DLNA response.'))
   offline=url?offline.filter(r=>!devices.some(d=>d.ip===r.ip&&d.name===r.name)):missing
   if(!url){
    for(const id of receivers.keys())if(id&&id!==device)receivers.delete(id)
   }
   for(const d of devices)receivers.set(d.id,d)
   paintOffline()
   if(!receivers.has(choice)){
    choice=device
    el('profile').value=profileMode
   }
   target()
   list()
   if(soundTarget&&!soundBusy)adjust('sound')
   message.textContent=devices.length?(url?uiText('Appareil ajouté.','Device added.'):devices.length+uiText(' récepteur',' receiver')+(devices.length>1?'s':'')+uiText(devices.length>1?' détectés':' détecté',' detected')+'.'):
    (diagnostic||uiText('Aucun récepteur détecté. Vérifie le réseau local ou ajoute une URL dans les options avancées.','No receivers found. Check the local network or add a URL under advanced options.'))
   if(dialog.open&&url&&devices.length){
    el('description').value=''
    el('advanced').open=false
    el('devices').querySelector(':checked')?.focus()
   }
  }catch(e){
   const reason=e.name==='TimeoutError'?uiText('Le délai de recherche est dépassé.','Search timed out.'):e instanceof TypeError?uiText('Serveur inaccessible.','Server unreachable.'):e.message
   message.textContent=reason+(url?uiText(' Vérifie l’URL puis réessaie.',' Check the URL and try again.'):uiText(' Vérifie la connexion puis relance la recherche.',' Check the connection and search again.'))
  }
  finally{
   searching=false
   el('searchProgress').hidden=true
   el('manual').disabled=el('find').disabled=false
  }
 }
 const tvAccent=()=>document.body.dataset.accent||'green'
 // Only active HDMI controllers and explicit TV view changes set the account accent.
 // A background browser polling devices must never take over the TV palette.
 let colorUpdate=Promise.resolve()
 function syncTVAccent(id){
  if(!playerAccount.admin||!receivers.get(id)?.hdmi)return
  const csrf=playerAccount.csrf
  colorUpdate=colorUpdate.then(async()=>{
   if(!playerAccount.admin||playerAccount.csrf!==csrf)return
   await fetch('/api/player/tv',{method:'POST',signal:AbortSignal.timeout(6000),
    headers:{'X-SupraBox':csrf,'Content-Type':'application/json'},body:JSON.stringify({accent:tvAccent()})})
  }).catch(()=>{}) // A missing screen must not interrupt playback.
 }
 new MutationObserver(()=>syncTVAccent(device||standalone.receiver())).observe(document.body,
  {attributes:true,attributeFilter:['data-accent']})
 // TV preferences belong to the paired account, independently of the current output.
 if(el('tvScreens')){
  const tv=el('tvScreens'),views=el('tvViews'),feedback=el('tvFeedback')
  const tvModes=new Map([
   ['immersif',uiText('Immersif','Immersive')],
   ['audiophile','Audiophile'],
   ['paroles',uiText('Paroles','Lyrics')]
  ])
  let tvRevision=0,selectedView,saving
  el('tvTitle').textContent=uiText('Affichage TV','TV display')
  for(const [view,label] of tvModes){
   const button=document.createElement('button')
   button.type='button'
   button.textContent=label
   button.dataset.view=view
   button.onclick=()=>{
    if(!playerAccount.admin||saving||!dialog.open)return
    saving=tvRequest(view).finally(()=>{saving=null})
   }
   views.append(button)
  }
  el('tvPowerTitle').textContent=uiText('Veille intelligente','Smart standby')
  el('tvIdleLabel').textContent=uiText('Écran noir après (min)','Black screen after (min)')
  el('tvEcoLabel').textContent=uiText('Mode éco après (min)','Eco mode after (min)')
  if(el('avrCecLabel'))el('avrCecLabel').textContent=uiText('Réveiller l’ampli au lancement HDMI (CEC)','Wake receiver on HDMI start (CEC)')
  el('tvCecLabel').textContent=uiText('Réveiller la TV au lancement HDMI (CEC)','Wake TV on HDMI start (CEC)')
  el('tvHint').textContent=uiText('Délais depuis la pause ou l’arrêt, pour tous tes écrans. En mode éco, la reprise peut prendre quelques secondes. Le réveil nécessite une alimentation indépendante de la TV.','Both timers start on pause or stop for all your screens. Eco mode may delay resume by a few seconds. Wake requires separate power.')
  el('tvSave').textContent=uiText('Enregistrer','Save')
  el('tvSave').onclick=()=>{
   if(!playerAccount.admin||saving||!dialog.open)return
   const idle=el('tvIdle').valueAsNumber,eco=el('tvEco').valueAsNumber
   if(!el('tvIdle').reportValidity()||!el('tvEco').reportValidity())return
   if(eco<=idle){
    feedback.textContent=uiText('Le mode éco doit commencer après l’écran noir.','Eco mode must start after the screen goes black.')
    return
   }
   saving=tvRequest(null,{idle,eco,cec:el('tvCec').checked,avr:el('avrCec')?.checked}).finally(()=>{saving=null})
  }
  async function tvRequest(view,power){
   const revision=++tvRevision
   if(!view&&!power){
    tv.hidden=true
    if(saving)await saving
   }
   const current=()=>revision===tvRevision&&dialog.open&&playerAccount.admin
   if(!current())return
   feedback.textContent=''
   views.setAttribute('aria-busy','true')
   try{
    const options={cache:'no-store',signal:AbortSignal.timeout(6000)}
    if(view||power)Object.assign(options,{method:'POST',headers:{'X-SupraBox':playerAccount.csrf,
     'Content-Type':'application/json'},body:JSON.stringify(power?{power}:{view,accent:tvAccent()})})
    const response=await fetch('/api/player/tv',options)
    if([401,403,409].includes(response.status)){
     if(current())tv.hidden=true
     return
    }
    if(!response.ok)throw Error()
    const data=await response.json()
    if(!current())return
    if(data.available!==true){tv.hidden=true;return}
    if(!tvModes.has(data.view)||typeof data.online!=='boolean')throw Error()
    if(!view){
     el('tvPower').hidden=!data.power
     if(data.power){
      el('tvIdle').value=data.power.idle
      el('tvEco').value=data.power.eco
      if(el('avrCec'))el('avrCec').checked=!!data.power.avr
      el('tvCec').checked=data.power.cec
     }
    }
    selectedView=data.view
    el('tvPresence').textContent=data.online?uiText('En ligne','Online'):uiText('Hors ligne','Offline')
    el('tvPresence').dataset.online=String(data.online)
    for(const button of views.children)button.setAttribute('aria-pressed',String(button.dataset.view===selectedView))
    tv.hidden=false
    if(power)feedback.textContent=uiText('Veille enregistrée.','Standby settings saved.')
    if(view)feedback.textContent=data.online?uiText('Vue enregistrée pour tes écrans.','View saved for your screens.'):
     uiText('Tes écrans utiliseront cette vue à leur reconnexion.','Your screens will use this view when they reconnect.')
   }catch{
    if(current()&&(view||power))feedback.textContent=uiText('Enregistrement impossible. Réessaie.','Could not save this view. Try again.')
   }finally{
    if(revision===tvRevision)views.removeAttribute('aria-busy')
   }
  }
  dialog.addEventListener('close',()=>{if(!dialog.open){tvRevision++;tv.hidden=true}})
  window.addEventListener('supra-devices',()=>{if(playerAccount.admin)tvRequest()})
 }
 function close(){
  if(dialog.open)dialog.close()
  el('output').setAttribute('aria-expanded','false')
 }
 dialog.oncancel=e=>{e.preventDefault();close()}
 el('dismiss').onclick=close
 el('output').onclick=()=>{
  if(!playerAccount.active||dialog.open)return
  const allowed=playerAccount.active&&available()
  el('advanced').hidden=!playerAccount.admin
  el('dlnaDevices').querySelector('h3').textContent=uiText('Sorties audio','Audio outputs')
  el('dlnaDevices').hidden=dialog.querySelector('.castFoot').hidden=!allowed
  dialog.showModal()
  dialog.querySelector('.castBody').scrollTop=0
  el('output').setAttribute('aria-expanded','true')
  window.dispatchEvent(new Event('supra-devices'))
  if(!allowed)return
  const mirrored=window.sharedOutput?.receiver
  if(mirrored)receivers.set(mirrored.id,mirrored)
  choice=mirrored?.id||device
  firstSource.value=preferred
  el('profile').value=profileMode
  el('advanced').open=false
  list()
  standalone.request()
  discover()
 }
 el('find').onclick=()=>discover()
 el('manualForm').onsubmit=e=>{
  e.preventDefault()
  discover(el('description').value.trim())
 }
 el('advanced').ontoggle=()=>{if(el('advanced').open)checkWma()}
 el('profile').onchange=preview
 el('applyOutput').onclick=()=>applyOutput()
 async function applyOutput(){
  if(transferring||!playerAccount.active||!available()||!dialog.open||standalone.active()||el('applyOutput').disabled)return
  let time=transferTime()
  if(mirror()){
   if(!choice||standalone.active())return
   const destination=choice
   transferring=true
   preview()
   try{
    const seconds=await window.sharedOutput.takeForDLNA()
    if(!queue[at]||!Number.isFinite(seconds)||seconds<0)throw Error()
    time=Math.floor(seconds)
   }catch(error){
    choice=device
    list()
    el('discovery').textContent=error?.message||uiText('Transfert impossible.','Transfer failed.')
    return
   }finally{
    transferring=false
    preview()
   }
   if(!dialog.open||choice!==destination||!playerAccount.active||!available()||standalone.active())return
  }
  if(!queue[at]&&standalone.active())return
  close()
  if(!choice)reset()
  else{
   takeOutput=choice!==device
   device=choice
   profileMode=el('profile').value
   target()
  }
  if(!queue[at]){
   preferred=device?firstSource.value:''
   return
  }
  load(at,undefined,null,null,time,true)
 }
 target()
 async function release(){
  const old=session
  session=null
  if(old)await send('stop',{session:old})
 }
 function reset(){
  clearInterval(airTick)
  confirming(false)
  clearTimeout(timer)
  if(!playerAccount.active||!available()){standalone.clear();offline=[];paintOffline()}
  takeOutput=false
  device=choice=''
  profileMode='auto'
  el('rg').disabled=el('time').disabled=false
  el('halt').hidden=true
  target()
  status.textContent=''
  close()
  pending=pending.then(release).catch(()=>{status.textContent=uiText('Arrêt distant non confirmé. Vérifie le récepteur.','Remote stop not confirmed. Check the receiver.')})
 }
 let dragging=false,knownDuration=0,airTick
 function airProgress(info,run){
  clearInterval(airTick)
  if(!receivers.get(device)?.airplay||info.state!=='PLAYING'||!Number.isFinite(info.time))return
  const stamp=performance.now(),handle=session
  airTick=setInterval(()=>{
   const elapsed=(performance.now()-stamp)/1000
   if(run!==generation||session!==handle||paused||!device||elapsed>3){clearInterval(airTick);return}
   if(!dragging&&knownDuration)timeline(Math.min(knownDuration,info.time+elapsed))
  },250)
 }
 const slider=el('time')
 slider.addEventListener('pointerdown',()=>dragging=true)
 for(const event of ['pointerup','pointercancel','blur'])window.addEventListener(event,()=>dragging=false)
 function timeline(value,duration){
  knownDuration=duration||knownDuration
  if(!knownDuration||dragging)return
  slider.disabled=false
  slider.max=knownDuration
  if(value!=null)slider.value=value
  el('clock').textContent=clock(+slider.value)+' / '+clock(knownDuration)
 }
 function confirming(active,reason){
  if(active){
   playButton.setAttribute('aria-busy','true')
   slider.disabled=true
   status.textContent=(reason?reason+' ':'')+uiText('Démarrage sur le récepteur…','Starting on receiver…')
  }else if(playButton.hasAttribute('aria-busy')){
   playButton.removeAttribute('aria-busy')
   slider.disabled=!session&&!!device
   status.textContent=''
  }
 }
 function poll(run,failures=0){
  clearTimeout(timer)
  timer=setTimeout(()=>serial(async()=>{
   if(run!==generation||!session)return
   const following=queue[at+1]
   const nextKey=following?.files[bestSource(following.files)]?.id
   const handle=session
   let info
   try{info=await send('status',{session:handle,nextKey,hasPrevious:at>0?'1':'0'})}
   catch(error){
    if(run!==generation||session!==handle||!device||!available())return
    // Refresh only this session. Never replay load, seek or takeover.
    if(!playerAccount.active||error.temporary||error instanceof TypeError||error.name==='TimeoutError'){
     poll(run,failures+1)
     return
    }
    throw error
   }
   if(run!==generation||session!==handle||!device)return
   if(info.ended){
    session=null
    halt()
    reset()
    status.textContent=uiText('Lecture terminée sur cette sortie.','Playback ended on this output.')
    return
   }
   if(info.skip==='next'&&following===queue[at+1]&&following){load(at+1);return}
   if(info.skip==='previous'&&at>0){load(at-1);return}
   if(info.advanced){
    if(following!==queue[at+1]||!following||nextKey!==info.sourceKey){halt();return}
    listening.finish('ended')
    adopt=info
    try{load(at+1,following.files.findIndex(f=>f.id===nextKey))}finally{adopt=null}
    return
   }
   if(info.starting){confirming(true);poll(run);return}
   if(info.fallback){
    status.textContent=uiText('L’original ne démarre pas. Préparation du MP3…','The original file won’t play. Preparing MP3…')
    info=await send('fallback',{session})
    if(info.session){connected(info,run);return}
    status.textContent=''
   }
   if(run!==generation)return
   if(info.starting){confirming(true);poll(run);return}
   confirming(false)
   if(info.state==='PLAYING'&&resumeTarget){
    const time=resumeTarget
    resumeTarget=0
    if(time<(info.duration||knownDuration)){
     seenPlaying=true
     command('seek',{time})
     return
    }
   }
   if(Number.isFinite(info.time)){
    if(awaitingPosition){
     status.textContent=uiText('Position signalée par la sortie · ','Position reported by output · ')+clock(info.time)
     awaitingPosition=false
    }
    position=info.time
    listening.tick(queue[at].files[selected].id,position,info.duration||knownDuration,info.state==='PLAYING')
   }else listening.seek()
   timeline(info.time,info.duration)
   airProgress(info,run)
   if(info.state==='PLAYING')seenPlaying=true
   if(['STOPPED','NO_MEDIA_PRESENT'].includes(info.state)){
    if(seenPlaying){
     listening.finish('ended')
     if(at+1<queue.length)load(at+1)
     else {halt();window.supraRadio?.ended()}
     return
    }
    if(Date.now()-started>6000)throw Error(uiText('Lecture refusée. Vérifie le format et l’adresse LAN.','Playback refused. Check the format and LAN address.'))
   }
   paused=info.state==='PAUSED_PLAYBACK'
   playButton.textContent=paused?uiText('Lecture','Play'):'Pause'
   poll(run)
  }),failures?Math.min(8000,750*2**Math.min(4,failures-1)):1500)
 }
 function remote(track,sourceIndex,resumeAt=0){
  position=null
  awaitingPosition=false
  resumeTarget=resumeAt
  seekRevision++
  clearTimeout(timer)
  const files=track.files
  const profile=profileMode
  selected=sourceIndex??bestSource(files)
  dragging=false
  knownDuration=files[selected].seconds||0
  const file=files[selected]
  sourceTags(files,true)
  el('trial').hidden=el('blind').hidden=true
  el('gain').textContent=uiText('Gain du récepteur inconnu','Receiver gain unknown')
  el('rg').disabled=el('time').disabled=true
  el('time').value=0
  el('clock').textContent=''
  showRoute(file.codec)
  el('halt').hidden=false
  if(adopt){
   connected(adopt,generation)
   paused=adopt.state==='PAUSED_PLAYBACK'
   playButton.textContent=paused?uiText('Lecture','Play'):'Pause'
   position=adopt.time
   seenPlaying=true
   timeline(adopt.time,adopt.duration)
   return
  }
  status.textContent=uiText('Envoi du morceau…','Sending track…')
  serial(async run=>{
   if(run!==generation)return
   // Stop on output change only. AirBridge releases its session asynchronously.
   if(sessionDevice!==device)await release()
   if(run!==generation)return
   const manual=preferred&&file.codec===preferred
   const destination=device
   const takeover=takeOutput?'1':'0'
   takeOutput=false
   const data=await send('load',{device,key:file.id,profile,takeover,resumeMs:Math.floor(resumeAt*1000),selection:manual?'manual':'best',
    opusKey:files.find(f=>f.codec==='Opus')?.id,mp3Key:files.find(f=>f.codec==='MP3')?.id})
   sessionDevice=destination
   connected(data,run)
  })
 }
 function connected(data,run){
   projectionId=data.projectionId||(data.session===session?projectionId:null)
   session=data.session
   if(run!==generation)return
   if(soundTarget===device&&!soundBusy&&(receivers.get(device)?.airplay||!Number.isInteger(soundState.volume)&&!soundState.relative))adjust('sound')
   syncTVAccent(device)
   if(data.startedMs>0)resumeTarget=0
   position=data.startedMs>0?data.startedMs/1000:data.offset||0
   timeline(position,data.duration)
   const sourceIndex=queue[at].files.findIndex(f=>data.sourceKey?f.id===data.sourceKey:f.codec.toUpperCase()===data.source)
   if(sourceIndex>=0){selected=sourceIndex;markSource()}
   signalPath.remote(data,queue[at].files[sourceIndex],name(device))
   const format=data.output.replace(/ CBR$/,'')
   showRoute(format===data.source+' direct'?format:data.source+' → '+format)
   started=Date.now()
   seenPlaying=paused=false
   playButton.textContent='Pause'
   status.textContent=data.reason||''
   confirming(data.starting,data.reason)
   poll(run)
 }
 function halt(){
  clearInterval(airTick)
  confirming(false)
  listening.finish('stop')
  resumeTarget=0
  position=null
  el('halt').hidden=true
  generation++
  clearTimeout(timer)
  el('time').disabled=true
  el('time').value=0
  el('clock').textContent='0:00 / '+el('duration').textContent
  playButton.textContent=uiText('Lecture','Play')
  status.textContent=uiText('Lecture arrêtée','Playback stopped')
  serial(release)
 }
 function command(action,params){
  clearInterval(airTick)
  const revision=action==='seek'?++seekRevision:null
  if(revision){
   resumeTarget=0
   listening.seek()
  }
  clearTimeout(timer)
  serial(async run=>{
   if(run!==generation||!session)return
   if(revision&&revision!==seekRevision)return
   awaitingPosition=false
   try{
    const result=await send(action,{session,...params})
    if(run!==generation)return
    if(action!=='seek'){confirming(false);paused=action==='pause'}
    playButton.textContent=paused?uiText('Lecture','Play'):'Pause'
    status.textContent=result.mode==='segment'?uiText('Reprise depuis un extrait.','Resuming from a clip.'):''
    if(action==='seek'||Number.isFinite(result.time)){
     position=result.time??params.time
     timeline(position)
     if(result.starting){
      started=Date.now()
      seenPlaying=false
      confirming(true)
     }
    }
    if(action==='seek'){
     listening.seek()
     awaitingPosition=!result.software&&result.mode!=='segment'
     if(awaitingPosition)status.textContent=uiText('Déplacement demandé · position à confirmer par la sortie.','Seek requested · waiting for the output to confirm position.')
    }else if(paused)listening.seek()
   }catch(error){
    if(error.code==='play701'){if(run===generation)session=null;throw error}
    if(action!=='seek')throw error
    if(run===generation)status.textContent=uiText('Position non confirmée. ','Position not confirmed. ')+error.message
   }finally{if(run===generation&&session)poll(run)}
  })
 }
 el('time').onchange=e=>{if(device&&session)command('seek',{time:Math.min(Math.floor(+e.target.value),Math.max(0,Math.ceil(+e.target.max)-1))})}
 el('halt').onclick=()=>{window.supraRadio?.cancel();close();halt()}
 function sessionInfo(){
  if(!playerAccount.active||!available()||!device||!session)return null
  return {name:name(device),position:Math.round((position??resumeTarget)*1000),playing:!paused}
 }
 function sessionControl(verb,arg){
  if(!sessionInfo())return false
  if(verb==='stop'){
   window.supraRadio?.cancel()
   halt()
   reset()
  }else if(verb==='toggle')command(paused?'play':'pause')
  else if(verb==='seek'&&Number.isFinite(arg)&&arg>=0&&arg<360000000){
   const time=Math.floor(arg/1000)
   command('seek',{time:knownDuration?Math.min(time,Math.ceil(knownDuration)-1):time})
  }else return false
  return true
 }
 function checkpoint(){
  return session&&device&&receivers.get(device)?.hdmi&&projectionId?{projectionId,profileMode}:null
 }
 async function recover(tab,key,run){
  for(let n=0;n<5;n++){
   if(run!==generation||device||!playerAccount.active||!available())return
   try{
    const info=await send('recover',{projectionId:tab.projectionId,key})
    if(!info.waiting)return info
   }catch(error){
    if(!playerAccount.active||!available())return
   }
   if(n<4)await new Promise(resolve=>setTimeout(resolve,750))
  }
 }
 function attach(info,index,source,profile){
  if(device||!info?.session||!info.receiver?.hdmi||!playerAccount.active||!available())return false
  device=choice=sessionDevice=info.receiver.id
  receivers.set(device,info.receiver)
  profileMode=['auto','native','mp3','wma'].includes(profile)?profile:'auto'
  target()
  adopt=info
  try{load(index,source)}finally{adopt=null}
  return true
 }
 function selectFromHA(output){
  if(!available()||!playerAccount.active||transferring||standalone.active()||!queue[at]||!output?.id)return
  const time=transferTime()
  receivers.set(output.id,output)
  choice=device=output.id
  takeOutput=true
  profileMode='auto'
  target()
  load(at,undefined,null,null,time,true)
 }
 function pinReceiver(output){
  if(!available()||!playerAccount.active||!output?.id||transferring)return false
  receivers.set(output.id,output)
  device=choice=output.id
  takeOutput=false
  profileMode='auto'
  target()
  return true
 }
 return {pinReceiver,selectFromHA,checkpoint,recover,attach,sync,sessionInfo,sessionControl,serverQueueActive:standalone.active,stopServerQueue:standalone.stopServerQueue,get device(){return device},transferTime,load:remote,reset,halt,toggle(){
  if(!session||playButton.textContent===uiText('Réessayer','Retry'))load(at,undefined,null,null,transferTime(),true)
  else command(paused?'play':'pause')
 }}
})()
