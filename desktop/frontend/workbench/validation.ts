// Replace the waiting revision, even when the previous request has not returned.
export function validationQueue(delay=180){
  let pending:(()=>Promise<void>)|undefined,running=false,due=false
  let timer:ReturnType<typeof setTimeout>|undefined
  async function pump(){
    if(running||!pending||!due)return
    const task=pending
    pending=undefined;running=true;due=false
    try{await task()}finally{running=false;void pump()}
  }
  function flush(){clearTimeout(timer);due=true;void pump()}
  function cancel(){clearTimeout(timer);pending=undefined;due=false}
  return {flush,cancel,schedule(task:()=>Promise<void>){
    cancel();pending=task;timer=setTimeout(flush,delay)
    return cancel
  }}
}

export function applyKey(e:Pick<KeyboardEvent,'key'|'keyCode'|'isComposing'|'repeat'|'ctrlKey'|'metaKey'|'altKey'|'shiftKey'>){
  return e.key==='Enter'&&!e.isComposing&&e.keyCode!==229&&!e.repeat&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!e.shiftKey
}
export function applyIntent(){
  let pending:number|undefined
  return {
    request(revision:number){pending=revision},
    cancel(){pending=undefined},
    take(revision:number){
      if(pending!==revision)return false
      pending=undefined
      return true
    }
  }
}
