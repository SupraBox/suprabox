;(()=>{
 const t=window.supraT
 let panel,active,timer,registered
 function add(parent,tag,text){
  const node=document.createElement(tag)
  node.textContent=text
  parent.append(node)
  return node
 }
 window.supraAgentPanel=(session,agents,reload)=>{
  registered=agents.map(a=>a.id)
  if(panel){
   if(active&&agents.some(a=>a.kind===active.kind&&!active.ids.includes(a.id)))active.finish(t('Agent associé.','Agent paired.'))
   return
  }
  panel=add(document.getElementById('sysData'),'section','')
  panel.className='box agentPair'
  add(panel,'h2',t('Associer un appareil','Pair a device'))
  panel.id='agentPair'
  const note=add(panel,'p','')
  note.className='agentNotice'
  add(note,'b',t('Expérimental','Experimental'))
  note.append(t(' Bridge Linux et Display sont facultatifs. Pour le son et l’affichage TV sur le même appareil, associe les deux rôles séparément.',' Bridge Linux and Display are optional. For audio and TV display on one device, pair each role separately.'))
  if(window.supraSettingsAnchor==='#agentPair'){
   panel.tabIndex=-1
   requestAnimationFrame(()=>{panel.focus({preventScroll:true});panel.scrollIntoView({block:'center'})})
  }
  if(location.protocol!=='https:'){
   add(panel,'p',t('Ouvre SupraBox en HTTPS pour associer un appareil.','Open SupraBox over HTTPS to pair a device.'))
   return
  }
  const form=add(panel,'form',''),fields=add(form,'div','')
  fields.className='configFields'
  const kind=add(add(fields,'label',t('Accès','Access')),'select','')
  kind.add(new Option(t('Display · écran TV','Display · TV screen'),'display'))
  kind.add(new Option(t('Bridge Linux · audio','Bridge Linux · audio'),'bridge'))
  const name=add(add(fields,'label',t('Nom de l’appareil','Device name')),'input','')
  name.maxLength=64
  name.required=true
  name.autocomplete='off'
  const hint=add(form,'p','')
  hint.id='agentRoleHint'
  hint.setAttribute('aria-live','polite')
  kind.setAttribute('aria-describedby',hint.id)
  kind.onchange=()=>hint.textContent=kind.value==='display'?
   t('Lecture seule. L’écran affiche le morceau en cours de ton compte sans piloter le son.','Read only. The screen shows your current track without controlling audio.'):
   t('Un seul relais peut recevoir les commandes et les flux DLNA.','Only one relay can receive DLNA commands and streams.')
  kind.onchange()
  const submit=add(form,'button',t('Créer un code','Create code'))
  const result=add(panel,'div',''),message=add(panel,'p','')
  result.className='pairResult'
  message.setAttribute('role','status')
  const call=body=>fetch('/admin/agents/pair',{method:'POST',headers:{'X-SupraBox':session.csrf,'Content-Type':'application/json'},body:JSON.stringify(body)})
  function finish(text){
   clearInterval(timer)
   active=null
   result.replaceChildren()
   form.hidden=false
   message.textContent=text
  }
  form.onsubmit=async e=>{
   e.preventDefault()
   if(submit.disabled||active)return
   submit.disabled=true
   try{
    const role=kind.value
    const response=await call({kind:role,name:name.value.trim()})
    if(!response.ok)throw Error()
    const {code,qr,invitation}=await response.json()
    form.hidden=true
    const canvas=add(result,'canvas','')
    canvas.width=canvas.height=174
    canvas.style.display='block'
    canvas.setAttribute('aria-hidden','true')
    const ctx=canvas.getContext('2d')
    ctx.fillStyle='white'
    ctx.fillRect(0,0,174,174)
    ctx.fillStyle='black'
    qr.forEach((row,y)=>[...row].forEach((v,x)=>{if(v==='1')ctx.fillRect(24+6*x,24+6*y,6,6)}))
    add(result,'strong',code)
    add(result,'p',t('Scanne ce QR ou saisis le code sur ton appareil dans les trois minutes. Ne le partage pas.','Scan this QR or enter the code on your device within three minutes. Keep it private.'))
    const cancel=add(result,'button',t('Annuler','Cancel'))
    active={kind:role,ids:registered,finish}
    message.textContent=''
    const deadline=Date.now()+180000
    timer=setInterval(()=>{
     if(Date.now()>=deadline)finish(t('Code expiré.','Code expired.'))
     else if(!document.getElementById('sysRefresh').disabled)reload()
    },5000)
    cancel.onclick=async()=>{
     cancel.disabled=true
     clearInterval(timer)
     result.replaceChildren()
     const ok=await call({cancel:invitation}).then(r=>r.ok,()=>false)
     finish(ok?'':t('Annulation non confirmée. Le code expire après trois minutes.','Cancellation not confirmed. The code expires after three minutes.'))
    }
   }catch{finish(t('Association impossible. Vérifie le nom et les agents existants.','Cannot pair. Check the name and existing agents.'))}
   finally{submit.disabled=false}
  }
 }
})()
