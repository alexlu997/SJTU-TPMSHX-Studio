type Stroke=Pick<KeyboardEvent,'key'|'repeat'|'isComposing'|'keyCode'|'ctrlKey'|'altKey'|'shiftKey'|'metaKey'>
export function actionFor(e:Stroke,blocked:boolean){
  if(blocked||e.repeat||e.isComposing||e.keyCode===229||e.altKey||e.metaKey||e.shiftKey)return
  const key=e.key.toLowerCase()
  if(e.ctrlKey)return key==='enter'?'run':key==='s'?'save':key===','?'settings':undefined
  if(['1','2','3','r','i','[',']'].includes(key))return key
}

const MODAL_SELECTOR='dialog[open],[role=dialog],.drawer,.menu,.rp-menu,.rp-compact-menu,.replace-case,.stop-confirm,[data-confirm],[data-discard],[role=menu]:not([popover]),.export-pick,select:open,:popover-open'

export function modalOpen(){
  for(const node of document.querySelectorAll(MODAL_SELECTOR)){
    if(node.getClientRects().length>0)return true
  }
  return false
}

export function workbenchKeys(ready:boolean,run:()=>void,save:()=>void){
  return (e:KeyboardEvent)=>{
    if(e.defaultPrevented)return
    if(e.ctrlKey&&e.key.toLowerCase()==='s')e.preventDefault()
    const key=actionFor(e,false)
    if(!key||key==='settings')return
    if(typeof Element!=='undefined'&&e.target instanceof Element&&e.target.closest('input,textarea,select,[contenteditable]'))return
    if(modalOpen())return
    if(key==='save'||key==='run'){
      if(ready){e.preventDefault();(key==='run'?run:save)()}
      return
    }
    if((key==='['||key===']')&&document.querySelector('.field-tools input[type=range]')){
      e.preventDefault()
      window.dispatchEvent(new CustomEvent('tm1-step',{detail:key==='['?-1:1}))
      return
    }
    for(const button of document.querySelectorAll<HTMLButtonElement>('[data-key="'+key+'"]')){
      if(button.getClientRects().length>0){
        if(!button.disabled){e.preventDefault();button.click()}
        return
      }
    }
  }
}
