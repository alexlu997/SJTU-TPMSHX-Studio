type Stroke=Pick<KeyboardEvent,'key'|'repeat'|'isComposing'|'keyCode'|'ctrlKey'|'altKey'|'shiftKey'|'metaKey'>
export function actionFor(e:Stroke,blocked:boolean){
  if(blocked||e.repeat||e.isComposing||e.keyCode===229||e.altKey||e.metaKey||e.shiftKey)return
  const key=e.key.toLowerCase()
  if(e.ctrlKey)return key==='enter'?'run':key==='s'?'save':undefined
  if(['1','2','3','r','i','[',']'].includes(key))return key
}

export function workbenchKeys(ready:boolean,run:()=>void,save:()=>void){
  return (e:KeyboardEvent)=>{
    if(e.defaultPrevented)return
    if(e.ctrlKey&&e.key.toLowerCase()==='s')e.preventDefault()
    const blocked=!!(e.target instanceof Element&&e.target.closest('input,textarea,select,[contenteditable]'))||
      !!document.querySelector('dialog[open],[role=dialog],.drawer,.menu,.replace-case,.stop-confirm,[data-confirm],[data-discard],[role=menu],.export-pick')
    const key=actionFor(e,blocked)
    if(!key)return
    if(key==='save'||key==='run'){
      if(ready){e.preventDefault();(key==='run'?run:save)()}
      return
    }
    if((key==='['||key===']')&&document.querySelector('.field-tools input[type=range]')){
      e.preventDefault()
      window.dispatchEvent(new CustomEvent('tm1-step',{detail:key==='['?-1:1}))
      return
    }
    const button=document.querySelector<HTMLButtonElement>('[data-key="'+key+'"]')
    if(button&&!button.disabled){e.preventDefault();button.click()}
  }
}
