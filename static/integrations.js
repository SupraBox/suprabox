// navigation.js resets the page fragment when it initializes history.
window.supraSettingsAnchor=location.hash
window.librarySettings=['#acoustid','#charts','#mounts','#bitrateLimits'].includes(location.hash)
;(()=>{
 const q=new URLSearchParams(location.search)
 if(window.librarySettings){
  q.set('section','library')
  history.replaceState(null,'','?'+q+location.hash)
 }
 if(q.get('section')!=='integrations')return
 const aliases=new Map([['#localOrigin','network'],['#transportPanel','network'],['#quickConnect','jellyfin'],['#jellyPanel','jellyfin'],['#serviceAccess','keys']])
 const id=q.get('module')||aliases.get(location.hash)
 if(['network','jellyfin','musicbrainz','keys'].includes(id)){
  window.settingsModule=id
  q.set('module',id)
  history.replaceState(null,'','?'+q+location.hash)
 }
 if(location.hash==='#operatingProfile'){
  q.delete('section')
  location.replace('/settings?'+q+'#operatingProfile')
 }
})()
window.addEventListener('supra-ready',()=>{
 if(!integrationsPage)return
 const t=window.supraT,hub=$('integrationHub'),cards=$('hubCards'),search=$('hubSearch'),origin=$('hubOrigin')
 const filters=$('hubFilters'),empty=$('hubEmpty'),result=$('hubResult')
 if(window.settingsModule){
  if(service==='keys'||service==='musicbrainz'){
   hub.replaceChildren()
   hub.hidden=false
   if(service==='musicbrainz'){
    const box=add(hub,'section','','box')
    const enabled=window.supraModules?.metadata!==false
    add(box,'h2',t('Identification des éditions','Release identification'))
    add(box,'p',t('MusicBrainz propose des éditions pour les imports et les corrections. Aucune clé à saisir.','MusicBrainz suggests releases for imports and tag corrections. No key required.'))
    add(box,'p',enabled?t('Choisis les champs à conserver lors des corrections.','Choose which fields to preserve when editing tags.'):t('Pour corriger les tags, active Métadonnées dans le profil de fonctionnement.','To edit tags, enable Metadata in the operating profile.'))
    action(box,enabled?t('Règles de conservation →','Retention rules →'):t('Profil de fonctionnement →','Operating profile →'),enabled?'/settings?section=metadata':'/settings#operatingProfile')
   }
  }
  window.addEventListener('hashchange',()=>{
   const id=location.hash.slice(1)
   if(['localOrigin','transportPanel','jellyPanel','quickConnect'].includes(id))jump(id)
  })
  const id=window.supraSettingsAnchor.slice(1)
  if(['localOrigin','transportPanel','jellyPanel','quickConnect'].includes(id)){
   const watcher=new MutationObserver(()=>{if(jump(id))watcher.disconnect()})
   watcher.observe($('overview'),{attributes:true,attributeFilter:['hidden'],subtree:true})
   if(jump(id))watcher.disconnect()
  }
  return
 }
 const states=new Map([
  ['all',t('Tous','All')],['active',t('Actifs','Active')],['available',t('Disponibles','Available')],
  ['disabled',t('Désactivés','Disabled')],['error',t('En erreur','Error')]
 ])
 const badges={active:t('Actif','Active'),disabled:t('Désactivé','Disabled'),available:t('Disponible','Available'),error:t('En erreur','Error')}
 const origins={builtin:t('Intégré','Built-in'),'third-party':t('Tiers','Third-party')}
 const features=new Map([
  ['equalizer',t('Égaliseur','Equalizer')],
  ['charts',t('Classements','Charts')],['search-link',t('Recherche externe','External search')],['metadata',t('Métadonnées','Metadata')],
  ['favorites',t('Favoris','Favorites')],['notifications','Notifications'],['login',t('Connexion','Sign-in')],
  ['groups',t('Groupes','Groups')],['fingerprints',t('Empreintes','Fingerprints')],['import','Import'],
  ['cast',t('Diffusion','Casting')],['play',t('Lecture','Playback')],['analyze',t('Analyse','Analysis')],
  ['reencode',t('Réencodage','Re-encoding')],['organize',t('Rangement','Organization')],['restore',t('Restauration','Restore')],
  ['playlists','Playlists'],['listens',t('Écoutes','Plays')],['lyrics',t('Paroles','Lyrics')],
  ['auth',t('Connexion','Sign-in')],['search',t('Recherche','Search')],['discovery',t('Découverte','Discovery')],
  ['audio','Audio'],['recommendations',t('Suggestions','Recommendations')],['sync',t('Synchronisation','Sync')]
 ])
 const icons={
  storage:'M4 3h16l2 9v8H2v-8zm-2 9h20M6 16h1m4 0h6',
  cast:'M3 9V4h18v15h-7M3 13a7 7 0 0 1 7 7m-7-3a3 3 0 0 1 3 3',
  import:'M12 2v12m-5-5 5 5 5-5M3 14v6h18v-6',
  fingerprints:'M3 11a9 9 0 0 1 18 0M6 16q1-2 1-5a5 5 0 0 1 10 0q0 6-3 10m-3 0q3-5 3-10a2 2 0 0 0-4 0q0 6-3 8m14-5-1 4',
  audio:'M3 13v-2m4 7V6m5 16V2m5 15V7m4 7v-4',
  charts:'M4 20v-7h3v7zm7 0V8h3v12zm7 0V3h3v17z',
  links:'M10 6l2-2a5.7 5.7 0 0 1 8 8l-3 3m-3 3-2 2a5.7 5.7 0 0 1-8-8l3-3m1 7 8-8',
  auth:'M12 2 3 6v5q0 7 9 11 9-4 9-11V6zm-4 9 3 3 5-5',
  metadata:'M3 6l9-4 9 4-9 4zm0 6 9 4 9-4M3 18l9 4 9-4',
  recommendations:'M10 3Q9 11 2 12q7 1 8 9 1-8 8-9-7-1-8-9zm9 0v5m-2.5-2.5h5',
  playlists:'M3 5h15M3 10h10M3 15h6m7 2V9l5 2m-5 6a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
  module:'M3 9V4h6a3 3 0 1 0 6 0h5v6a3 3 0 1 0 0 6v5h-6a3 3 0 1 0-6 0H3v-6a3 3 0 1 0 0-6Z'
 }
 function add(parent,tag,text,cls){
  const node=document.createElement(tag)
  if(text)node.textContent=text
  if(cls)node.className=cls
  parent.append(node)
  return node
 }
 const symbols=new Map([['jellyfin','playlists'],['musicbrainz','metadata'],['ollama','recommendations'],['oidc','auth'],
  ['listenbrainz','audio'],['storage','storage'],['lidarr','import'],['dlna','cast'],['equalizer','audio'],['acoustid','fingerprints']])
 function icon(parent,m){
  const kind=m.origin==='third-party'?(m.capabilities.includes('search-link')?'links':'module'):symbols.get(m.id)||'module'
  const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg'),path=document.createElementNS(ns,'path')
  svg.setAttribute('viewBox','0 0 24 24')
  svg.setAttribute('aria-hidden','true')
  path.setAttribute('d',icons[kind])
  svg.append(path)
  add(parent,'div','','hubIcon').append(svg)
 }
 // Only link to known UI pages. Refuse protocol-relative, backslash and
 // encoded path tricks, even if a provider supplies its own destination.
 function destination(m){
  const href=m.href
  if(typeof href!=='string'||!/^\/(?!\/)/.test(href)||/[\\\x00-\x1f]/.test(href))return null
  const url=new URL(href,location.origin)
  if(m.origin==='third-party'&&href!=='/settings?section=extensions')return null
  if(url.origin!==location.origin||!['/settings','/users','/storage','/performance','/discovery','/playlists','/library','/maintenance','/traitement','/dashboard','/'].includes(url.pathname))return null
  if(url.pathname==='/settings'&&url.searchParams.get('section')==='integrations'){
   if(!url.hash&&m.id==='jellyfin')url.hash='jellyPanel'
   if(!url.hash)return null
  }
  if(m.origin==='third-party')url.searchParams.set('extension',m.id.slice('external:'.length))
  else if(['listenbrainz','acoustid','lidarr'].includes(m.id)){
   url.searchParams.set('section','library')
   url.searchParams.set('module',m.id)
  }
  else if(m.id==='musicbrainz')return new URL('/settings?section=integrations&module=musicbrainz',location.origin)
  return url
 }
 function jump(id){
  const target=$(id)
  if(!target||target.closest('[hidden]')||!target.getClientRects().length)return false
  if(!target.matches('input,button,select,a'))target.tabIndex=-1
  target.focus({preventScroll:true})
  const top=document.querySelector('header').offsetHeight+document.querySelector('.subnav').offsetHeight
  scrollTo({top:scrollY+target.getBoundingClientRect().top-top-16,behavior:'instant'})
  return true
 }
 function action(parent,label,url){
  const link=add(parent,'a',label)
  const target=new URL(url,location.origin)
  target.searchParams.set('from','hub')
  link.href=target
  return link
 }
 const effects={
  equalizer:t('La lecture locale retrouvera le son sans égalisation. Les profils seront conservés.','Local playback will bypass EQ. Saved profiles are kept.'),
  jellyfin:t('Les échanges avec Jellyfin s’arrêtent, y compris les favoris, les écoutes, les playlists et les notifications. La lecture locale reste disponible.','Stops Jellyfin favorites, plays, playlists and notifications. Local playback stays available.'),
  musicbrainz:t('Les recherches d’éditions, la vérification des imports et les retags qui en dépendent seront indisponibles.','Release searches, dependent import checks and retagging will be unavailable.'),
  acoustid:t('Les imports ne transmettront plus d’empreintes à AcoustID. Les comparaisons locales restent possibles.','Imports stop sending fingerprints to AcoustID. Local comparisons remain available.'),
  lidarr:t('Les transferts vers Lidarr seront bloqués. La destination des imports ne change pas.','Transfers to Lidarr will stop. The import destination stays unchanged.'),
  listenbrainz:t('Les classements et les statistiques ListenBrainz ne seront plus actualisés. Les autres fournisseurs restent disponibles.','ListenBrainz charts and statistics stop refreshing. Other providers remain available.'),
  oidc:t('La connexion via Authelia sera coupée. Vérifie que tu peux ouvrir une session administrateur locale.','Authelia sign-in will stop. Check that you can sign in as a local administrator.'),
  dlna:t('Les sessions de diffusion seront révoquées. Un appareil peut terminer la lecture de son tampon.','Casting sessions will be revoked. Devices may finish playing buffered audio.'),
  ollama:t('Les comparaisons seront interrompues. Les suggestions locales restent disponibles sans modèle.','Model comparisons will stop. Local suggestions remain available without a model.')
 }
 function confirmSwitch(m,on){
  const dialog=add(hub,'dialog','','hubConfirm')
  const verb=on?t('Activer','Enable'):t('Désactiver','Disable')
  add(dialog,'h2',verb+' '+m.name+' ?').id='hubConfirmTitle'
  dialog.setAttribute('aria-labelledby','hubConfirmTitle')
  add(dialog,'p',on&&m.id==='equalizer'?t('Le bouton EQ sera disponible dans le lecteur. Chaque utilisateur peut activer le son égalisé sur son appareil.','The EQ button will appear in the player. Each listener can enable EQ on their device.'):on?t('Le service pourra contacter ses destinations et reprendre les tâches configurées.','The service can contact its destinations and resume configured tasks.'):effects[m.id]||t('Le fournisseur ne sera plus utilisé.','The provider will no longer be used.'))
  add(dialog,'p',t('Les réglages et les identifiants sont conservés.','Settings and credentials are retained.'))
  const buttons=add(dialog,'footer')
  const cancel=add(buttons,'button',t('Annuler','Cancel'))
  cancel.autofocus=true
  cancel.onclick=()=>dialog.close()
  add(buttons,'button',verb,'primary').onclick=()=>dialog.close('yes')
  return new Promise(resolve=>{
   dialog.onclose=()=>{dialog.remove();resolve(dialog.returnValue==='yes')}
   dialog.showModal()
  })
 }
 let savingModule=false
 async function changeModule(m,button){
  if(savingModule)return
  savingModule=true
  const on=!m.allowed,external=m.origin==='third-party'
  try{
   let path='/admin/integrations/toggle',body={id:m.id,enabled:on,confirmed:true}
   if(external){
    path='/admin/extensions'
    const response=await fetch(path,{cache:'no-store'})
    if(!response.ok)throw Error()
    const item=(await response.json()).extensions.find(x=>'external:'+x.id===m.id)
    if(!item||item.enabled!==m.allowed)throw Error()
    const {id,url,version,enabled,hours}=item
    body={id,action:'configure',enabled:on,hours,expected:{url,version,enabled,hours}}
    if(on){
     if(!await window.reviewExternalModule(body,item))return
     body.thirdPartyAcknowledged=true
    }
   }
   if((!external||!on)&&!await confirmSwitch(m,on))return
   button.disabled=true
   const response=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-SupraBox':(await supraSession).csrf},body:JSON.stringify(body)})
   if(!response.ok){
    if(m.id==='oidc'&&response.status===409){
     result.textContent=on?t('Vérifie la configuration Authelia et la connexion HTTPS dans Utilisateurs et accès.','Check Authelia configuration and HTTPS in Users and access.'):t('Ouvre une session administrateur locale via /login?local=1 et désactive Authelia depuis cette session.','Sign in as a local administrator via /login?local=1 and disable Authelia from that session.')
     return
    }
    throw Error()
   }
   if(!external){
    window.supraModules[m.id]=on
    document.documentElement.dataset.modulesOff=Object.keys(window.supraModules).filter(k=>!window.supraModules[k]).join(' ')
    if(window.parent!==window&&window.parent.supraModules)window.parent.supraModules[m.id]=on
    if(m.id==='equalizer')window.parent.document.dispatchEvent(new CustomEvent('supra-eq-module',{detail:on}))
   }
   await load()
   const replacement=[...cards.querySelectorAll('[role=switch]')].find(x=>x.dataset.key===m.id)
   ;(replacement||search).focus({preventScroll:true})
  }catch{
   result.textContent=t('Modification impossible. Actualise la page et vérifie tes accès.','Could not save. Refresh the page and check your access.')
  }finally{button.disabled=false;savingModule=false}
 }
 function card(m){
  const row=add(cards,'article'),top=add(row,'div','','hubTop')
  row.dataset.module=m.id
  icon(top,m)
  const badge=add(top,'span',badges[m.status],'hubState')
  badge.dataset.state=m.status
  const title=add(row,'div','','hubName')
  add(title,'h3',m.name)
  add(title,'span',m.id==='storage'?t('Essentiel','Essential'):origins[m.origin],m.origin==='third-party'?'hubThird':'')
  add(row,'p',m.description[document.documentElement.lang]||m.description.fr||m.description.en)
  const tags=add(row,'div','','hubTags')
  for(const key of new Set(m.capabilities))add(tags,'span',features.get(key)||key)
  const footer=add(row,'div','','hubFoot')
  const url=destination(m)
  if(m.allowed===false&&['jellyfin','ollama','acoustid','listenbrainz'].includes(m.id)){
   add(footer,'span',t('Réactiver pour configurer','Enable to configure'),'hubUnavailable')
  }else if(url){
   const label=m.origin==='third-party'?t('Gérer cette extension','Manage extension'):m.id==='musicbrainz'?t('Voir les usages','View uses'):m.status==='error'?t('Vérifier','Review'):m.status==='available'?t('Configurer','Set up'):t('Réglages','Settings')
   const a=action(footer,label,url)
   a.setAttribute('aria-label',label+' · '+m.name+' · '+origins[m.origin])
   add(a,'span','→').setAttribute('aria-hidden','true')
  }else if(m.id==='equalizer')add(footer,'span',t('Réglages dans le lecteur','Settings in the player'))
  else add(footer,'span',t('Aucun réglage direct','No direct settings'),'hubUnavailable')
  if(typeof m.allowed==='boolean'&&m.id!=='storage'&&(url||m.id==='equalizer')){
   const b=add(footer,'button','','hubToggle')
   b.type='button'
   b.dataset.key=m.id
   b.setAttribute('role','switch')
   b.setAttribute('aria-checked',String(m.allowed))
   b.setAttribute('aria-label',t('Autoriser ','Allow ')+m.name+' · '+origins[m.origin])
   b.title=(m.allowed?t('Désactiver ','Disable '):t('Activer ','Enable '))+m.name
   b.onclick=()=>changeModule(m,b)
  }
 }
 let restored=false,storageKey
 const sessionKey=supraSession.then(session=>{
  if(session?.user?.id)storageKey='supra.center.'+session.user.id
 })
 document.addEventListener('click',e=>{
  if(!storageKey||!e.target.closest('#integrationHub a,.hubManage'))return
  const module=e.target.closest('article')?.dataset.module
  const view={state,query:search.value,origin:origin.value,module,y:scrollY}
  history.replaceState({...history.state,hubView:{storageKey,view}},'')
  try{sessionStorage.setItem(storageKey,JSON.stringify(view))}catch{}
 },true)
 let generation=0
 let data=[],state='all',ready=false
 const normalize=s=>s.normalize('NFD').replace(/\p{M}/gu,'').toLowerCase()
 function message(text,label,handler){
  empty.hidden=false
  empty.querySelector('p').textContent=text
  const b=empty.querySelector('button')
  b.hidden=!label
  b.textContent=label||''
  b.onclick=handler
 }
 function render(){
  if(!ready)return
  const term=normalize(search.value.trim())
  const matches=data.filter(m=>(!origin.value||origin.value===(m.id==="storage"?"essential":m.origin))&&
   normalize([m.name,m.id,m.description[document.documentElement.lang],...m.capabilities.map(k=>features.get(k)||k)].join(' ')).includes(term))
  for(const b of filters.children){
   b.setAttribute('aria-pressed',String(b.value===state))
   b.lastChild.textContent=b.value==='all'?matches.length:matches.filter(m=>m.status===b.value).length
  }
  const visible=matches.filter(m=>state==='all'||m.status===state)
  cards.replaceChildren()
  visible.forEach(card)
  empty.hidden=true
  result.textContent=visible.length+' / '+data.length+t(' modules affichés',' modules shown')
  if(!data.length)message(t('Aucun module disponible.','No modules available.'),t('Actualiser','Refresh'),load)
  else if(!visible.length)message(t('Aucun module ne correspond à ces filtres.','No modules match these filters.'),t('Effacer les filtres','Clear filters'),()=>{
   search.value=origin.value=''
   state='all'
   render()
   search.focus()
  })
 }
 async function load(){
  const requestId=++generation
  ready=false
  empty.hidden=true
  result.textContent=t('Chargement des intégrations…','Loading integrations…')
  cards.setAttribute('aria-busy','true')
  try{
   const r=await fetch('/admin/integrations',{cache:'no-store',signal:AbortSignal.timeout(10000)})
   if(!r.ok)throw Error()
   const {modules,switches={}}=await r.json()
   if(requestId!==generation)return
   if(!Array.isArray(modules)||!modules.every(m=>m&&typeof m.id==='string'&&typeof m.name==='string'&&
    Object.hasOwn(origins,m.origin)&&states.has(m.status)&&m.status!=='all'&&typeof m.description?.fr==='string'&&typeof m.description.en==='string'&&
    Array.isArray(m.capabilities)&&m.capabilities.every(c=>typeof c==='string')))throw Error()
   data=modules.map(m=>{
    m={...m,allowed:switches[m.id]}
    if(m.origin==='builtin'&&m.id==='equalizer')return {...m,name:t('Égaliseur','Equalizer')}
    if(m.id.startsWith('external:'))return {...m,origin:'third-party'}
    if(m.origin==='builtin'&&m.id==='storage')return {...m,name:t('Stockage local','Local storage')}
    return m
   })
   await sessionKey
   if(requestId!==generation)return
   let previous
   if(!restored&&storageKey&&(new URLSearchParams(location.search).has('restore')||performance.getEntriesByType('navigation')[0]?.type==='back_forward')){
    if(history.state?.hubView?.storageKey===storageKey)previous=history.state.hubView.view
    else try{previous=JSON.parse(sessionStorage.getItem(storageKey))}catch{}
    if(previous&&states.has(previous.state)){
     state=previous.state
     search.value=previous.query
     origin.value=previous.origin
    }
   }
   restored=true
   ready=true
   render()
   if(previous)requestAnimationFrame(()=>{
    const row=[...cards.children].find(r=>r.dataset.module===previous.module)
    const target=row?.querySelector('a,button')||search
    scrollTo({top:previous.y,behavior:'instant'})
    target.focus({preventScroll:true})
    target.scrollIntoView({block:'nearest',behavior:'instant'})
   })
  }catch{
   if(requestId!==generation)return
   cards.replaceChildren()
   result.textContent=t('Catalogue indisponible','Catalog unavailable')
   message(t('Les réglages restent accessibles ci-dessous.','Settings are still available below.'),t('Réessayer','Retry'),load)
  }finally{if(requestId===generation)cards.setAttribute('aria-busy','false')}
 }
 window.addEventListener('supra-integrations-changed',load)
 hub.hidden=false
 const hero=document.querySelector('.hero')
 action(hero,t('Gérer les extensions →','Manage extensions →'),'/settings?section=extensions').className='hubManage'
 filters.setAttribute('aria-label',t('Filtrer par état','Filter by status'))
 for(const [key,name] of states){
  const b=add(filters,'button',name)
  b.type='button'
  b.value=key
  b.setAttribute('aria-pressed',String(key===state))
  b.setAttribute('aria-controls','hubCards')
  add(b,'span')
  b.onclick=()=>{state=key;render()}
 }
 search.placeholder=t('Rechercher un module','Search modules')
 search.setAttribute('aria-label',search.placeholder)
 search.oninput=render
 origin.setAttribute('aria-label',t('Origine du module','Module origin'))
 origin.add(new Option(t('Origine','Origin'),''))
 origin.add(new Option(t('Essentiel','Essential'),'essential'))
 for(const [key,label] of Object.entries(origins))origin.add(new Option(label,key))
 origin.onchange=render
 const links=$('hubLinks')
 add(links,'h2',t('Accès direct','Quick access'))
 action(links,t('Clés API · Home Assistant (expérimental)','API keys · Home Assistant (experimental)'),'/settings?section=integrations&module=keys')
 action(links,'Ollama','/settings?section=intelligence')
 for(const [key,label] of [['transportPanel','HTTPS & proxy'],['jellyPanel','Jellyfin'],['quickConnect','Quick Connect']]){
  action(links,label,'/settings?section=integrations#'+key)
 }
 window.addEventListener('hashchange',()=>{
  if(['#localOrigin','#jellyPanel','#transportPanel','#quickConnect','#serviceAccess','#operatingProfile'].includes(location.hash))location.reload()
  else jump(location.hash.slice(1))
 })
 const hash=window.supraSettingsAnchor.slice(1)
 if(hash){
  const restore=()=>{
   if(!ready&&cards.getAttribute('aria-busy')!=='false')return
   if(jump(hash)||!$(hash))observer.disconnect()
  }
  const observer=new MutationObserver(restore)
  observer.observe($('overview'),{attributes:true,attributeFilter:['hidden','aria-busy'],subtree:true})
  restore()
 }
 load()
},{once:true})

// Service credentials are exchanged directly by the external application.
window.addEventListener('supra-ready',()=>{
 if(!integrationsPage||service!=='keys')return
 const t=window.supraT
 const box=document.createElement('details')
 box.id='serviceAccess'
 box.className='box'
 box.innerHTML=`<summary>${t('Clés d’application · API et Home Assistant','Application keys · API and Home Assistant')}</summary>
 <p class="serviceLab"><b>Home Assistant · ${t('expérimental','experimental')}</b></p>
 <p>${t('Pour lier un compte et ses playlists, ouvre Mes appareils → Télécommande et nom de cet appareil → Home Assistant. Pour piloter une sortie HDMI ou consulter les statistiques, crée une clé ici.','To link an account and its playlists, open My devices → Remote controls and device name → Home Assistant. For HDMI control or statistics, create a key here.')}</p>
 <p>${t('Le code expire après 5 minutes. La durée de la clé commence à l’association.','The code expires after 5 minutes. The key lifetime starts at pairing.')}</p>
 <div role="status"></div><div class="grants"></div>
 <form hidden><input required maxlength="48" placeholder="${t('Nom du service','Service name')}" aria-label="${t('Nom du service','Service name')}">
 <select aria-label="${t('Autorisation','Permission')}"><option value="stats">${t('Statistiques','Statistics')}</option><option value="catalog">${t('Statistiques et albums','Statistics and albums')}</option><option value="bridge-shared">${t('Home Assistant · HDMI partagé','Home Assistant · Shared HDMI')}</option><option value="bridge-player">${t('Home Assistant · HDMI de mon compte','Home Assistant · My account’s HDMI')}</option></select>
 <p id="serviceScope" aria-live="polite"></p>
 <label>${t('Durée en jours','Days')} <input type="number" name="days" required min="1" max="365" value="90"></label>
 <button>${t('Créer un code','Create code')}</button></form>
 <p hidden></p>`
 document.getElementById('integrationHub').append(box)
 const form=box.querySelector('form'),list=box.querySelector('.grants'),notice=box.querySelector('[role=status]'),secret=box.lastElementChild
 const scope=form.querySelector('select'),help=box.querySelector('#serviceScope')
 const descriptions={
  stats:t('Statistiques uniquement, sans accès aux albums ni au lecteur.','Statistics only, without access to albums or playback.'),
  catalog:t('Consultation des statistiques et des albums, sans commande de lecture.','Read statistics and albums without playback control.'),
  'bridge-player':t('Home Assistant voit le titre et pilote uniquement ta file serveur sur le Bridge HDMI associé à ce compte.','Home Assistant sees the current track and controls only your server queue on the HDMI Bridge paired with this account.'),
  'bridge-shared':t('Tous les comptes qui diffusent sur ce Bridge HDMI sont concernés. Home Assistant voit le titre et la pochette et peut contrôler la lecture et le volume.','Applies to every account casting to this HDMI Bridge. Home Assistant sees the track and artwork and can control playback and volume.')
 }
 scope.setAttribute('aria-describedby',help.id)
 function explain(){
  help.textContent=descriptions[scope.value]
  if(scope.value.startsWith('bridge-')){
   const link=document.createElement('a')
   link.href='/settings?section=system#agentPair'
   link.textContent=t('Vérifier le Bridge →','Check Bridge →')
   help.append(' ',link)
  }
 }
 scope.onchange=()=>{notice.textContent='';explain()}
 explain()
 let timeout,generation=0
 function clear(){secret.hidden=true;secret.textContent='';clearTimeout(timeout)}
 async function update(body){
  const seq=++generation
  clear()
  form.hidden=true
  list.inert=true
  notice.textContent=t('Chargement…','Loading…')
  try{
   const call=async options=>{
    const r=await fetch('/admin/service-access',options)
    if(!r.ok)throw Object.assign(Error(),{refused:options.method==='POST'&&r.status===409})
    return r.status===204?null:r.json()
   }
   const data=body&&await call({method:'POST',headers:{'Content-Type':'application/json','X-SupraBox':(await supraSession).csrf},body:JSON.stringify(body)})
   const state=await call({cache:'no-store'})
   if(seq!==generation||!box.open)return
   notice.textContent=''
   list.replaceChildren()
   if(!state.secure)notice.textContent=t('Ouvre SupraBox en HTTPS pour créer un code.','Open SupraBox over HTTPS to create a code.')
   form.hidden=!state.secure
   for(const item of [...state.grants,...state.pending]){
    const row=document.createElement('p'),remove=document.createElement('button')
    const scope=item.scope==='bridge-shared'?t('HDMI partagé','Shared HDMI'):item.scope==='bridge-player'?'Home Assistant · HDMI':item.scope==='stats'?t('Statistiques','Statistics'):t('Statistiques et albums','Statistics and albums')
    const pending=state.pending.includes(item)
    const details=document.createElement('span'),name=document.createElement('strong')
    name.textContent=item.label
    const date=seconds=>new Date(seconds*1000).toLocaleString()
    details.append(name,' · ',scope,document.createElement('br'),
      pending?t('Code en attente','Pending code'):t('Clé active','Active key'),' · ',t('Expire le ','Expires '),date(item.expires))
    row.append(details)
    if(!pending){
     details.append(document.createElement('br'),t('Dernière utilisation · ','Last used · '),item.lastUsed?date(item.lastUsed):t('Aucune utilisation enregistrée','No recorded use'))
     if(state.secure){
      const renew=document.createElement('button')
      renew.type='button'
      renew.textContent=t('Prolonger','Extend')
      renew.onclick=()=>{
       const value=window.prompt(t('Durée en jours à compter d’aujourd’hui (1 à 365). La clé reste identique.','Lifetime in days from today (1 to 365). The key stays the same.'),String(item.days||90))
       if(value===null)return
       const days=Number(value)
       if(!Number.isInteger(days)||days<1||days>365||Math.floor(Date.now()/1000)+days*86400<=item.expires){
        notice.textContent=t('Choisis une échéance plus tardive, dans la limite de 365 jours.','Choose a later expiry within 365 days.')
        return
       }
       update({action:'renew',id:item.id,days})
      }
      row.append(renew)
     }
    }
    remove.type='button'
    remove.textContent=t('Révoquer','Revoke')
    remove.onclick=()=>{if(window.confirm(t('Révoquer cet accès immédiatement ?','Revoke this access now?')+' '+item.label))update({action:'revoke',id:item.id})}
    row.append(remove);list.append(row)
   }
   if(data?.code&&state.pending.some(x=>x.id===data.id)){
    form.reset()
    explain()
    secret.textContent=t('Code à usage unique, valable 5 minutes','One-time code valid for 5 minutes')+' · '
    const code=document.createElement('code')
    code.textContent=data.code;secret.append(code);secret.hidden=false
    timeout=setTimeout(()=>{clear();if(box.open)update()},300000)
   }
  }catch(error){
   if(seq!==generation||!box.open)return
   if(body?.action==='pair'&&error.refused){
    form.hidden=false
    notice.textContent=body.scope.startsWith('bridge-')?
     t('Code non créé. Vérifie le Bridge associé à ce compte et les clés existantes.','Code not created. Check this account’s paired Bridge and existing keys.'):
     t('Code non créé. Vérifie les accès existants.','Code not created. Check existing grants.')
    scope.focus()
   }else{
    notice.textContent=t('État non confirmé. Vérifie les clés et codes en attente avant de réessayer.','Status not confirmed. Check existing keys and pending codes before retrying.')
    const retry=document.createElement('button')
    retry.type='button'
    retry.textContent=t('Actualiser','Refresh')
    retry.onclick=()=>update()
    notice.append(' ',retry)
   }
  }finally{if(seq===generation)list.inert=false}
 }
 box.ontoggle=()=>{if(box.open)update();else{generation++;clear()}}
 form.onsubmit=e=>{e.preventDefault();update({action:'pair',label:form.querySelector('input').value.trim(),scope:form.querySelector('select').value,days:form.elements.days.valueAsNumber})}
 box.open=true
 window.addEventListener('pagehide',clear)
},{once:true})
