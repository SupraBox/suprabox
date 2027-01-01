;(()=>{
 const el=id=>document.getElementById(id)
 const form=el('localLogin'),status=el('loginStatus')
 const params=new URLSearchParams(location.search)
 const message=params.has('error')?window.supraT('Connexion refusée ou interrompue. Réessaie ou contacte un administrateur.','Sign-in denied or cancelled. Try again or contact an administrator.'):
  params.has('expired')?window.supraT('Ta session a expiré. Reconnecte-toi.','Your session expired. Sign in again.'):params.has('logout')?window.supraT('Tu es déconnecté de SupraBox.','Signed out of SupraBox.'):''
 const media=matchMedia('(prefers-color-scheme: light)')
 function theme(){
  let choice='auto'
  try{
   choice=localStorage.getItem('supraTheme')||choice
   document.body.dataset.accent=localStorage.getItem('supraAccent')||'green'
  }catch{}
  document.body.dataset.theme=choice==='light'||choice==='auto'&&media.matches?'light':'dark'
 }
 theme()
 media.addEventListener('change',theme)
 let token
 async function session(notice){
  el('reloadLogin').hidden=el('externalLogin').hidden=form.hidden=true
  status.textContent=window.supraT('Vérification de la session…','Checking session…')
  try{
   const r=await fetch('/auth/session',{cache:'no-store',signal:AbortSignal.timeout(10000)})
   const data=await r.json()
   if(!r.ok||!data.csrf)throw Error()
   if(data.user){
    if(location.pathname==='/login'&&!params.has('error'))return top.location.replace('/')
    status.textContent=window.supraT('Ce compte n’a pas accès à la page demandée.','This account cannot access the requested page.')
    el('goHome').hidden=false
    return
   }
   token=data.csrf
   const local=data.localEnabled===true
   if(data.oidcEnabled){
    if(!(local&&params.get('local')==='1')&&!params.has('error')&&!params.has('logout'))return top.location.replace('/auth/oidc/start')
    el('externalLogin').hidden=false
   }
   if(!local){
    status.textContent=data.oidcEnabled?notice:window.supraT('Aucun mode de connexion disponible. Contacte l’administrateur de SupraBox.','No sign-in method available. Contact your SupraBox administrator.')
    return
   }
   form.hidden=false
   status.textContent=notice
   form.elements.username.focus()
  }catch{
   status.textContent=window.supraT('Impossible de vérifier la session. Vérifie la connexion à SupraBox.','Cannot check session. Check your connection to SupraBox.')
   el('reloadLogin').hidden=false
  }
 }
 el('reloadLogin').onclick=()=>session(message)
 form.onsubmit=async e=>{
  e.preventDefault()
  const submit=form.querySelector('button')
  if(submit.disabled)return
  submit.disabled=true
  status.textContent=window.supraT('Connexion en cours…','Connecting…')
  try{
   const r=await fetch('/auth/login',{method:'POST',headers:{'Content-Type':'application/json','X-SupraBox':token},
    body:JSON.stringify({username:form.elements.username.value.trim(),password:form.elements.password.value}),
    signal:AbortSignal.timeout(15000)})
   const data=await r.json()
   if(r.ok&&data.user)return top.location.replace(data.setupPending?'/settings?section=setup':'/')
   if(r.status===403)return session(window.supraT('Connexion refusée. Vérifie ton compte et réessaie.','Sign-in denied. Check your account and try again.'))
   status.textContent=r.status===429?window.supraT('Trop de tentatives. Patiente avant de réessayer.','Too many attempts. Wait before trying again.'):window.supraT('Identifiant ou mot de passe incorrect, ou compte désactivé.','Incorrect username or password, or account disabled.')
   form.elements.password.focus()
  }catch{status.textContent=window.supraT('Connexion impossible. Réessaie dans un instant.','Cannot sign in. Try again shortly.')}
  finally{form.elements.password.value='';submit.disabled=false}
 }
 window.addEventListener('pageshow',e=>{if(e.persisted)session('')})
 session(message)
})()
