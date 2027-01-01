// The top-level player survives navigation inside the content frame.
window.supraInstall=(()=>{
 const standalone=matchMedia('(display-mode: standalone)')
 let pending=null,installed=false
 const available=()=>isSecureContext&&!installed&&!standalone.matches&&!navigator.standalone
 const change=()=>window.dispatchEvent(new Event('supra-install-change'))
 window.addEventListener('beforeinstallprompt',event=>{
  if(!available())return
  event.preventDefault()
  pending=event
  change()
 })
 window.addEventListener('appinstalled',()=>{
  installed=true
  pending=null
  change()
 })
 standalone.addEventListener('change',change)
 return {
  available,
  async prompt(){
   if(!available()||!pending)return false
   const event=pending
   pending=null
   try{
    await event.prompt()
    return (await event.userChoice).outcome==='accepted'
   }catch{return false}
  }
 }
})()
