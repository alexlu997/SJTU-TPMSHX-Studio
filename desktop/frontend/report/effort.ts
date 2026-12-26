// Keep keyboard changes local until the user pauses, blurs, closes, or sends. Never save a cancelled drag.
export function effortCommit(){
  let timer:ReturnType<typeof setTimeout>|undefined
  let queued:(()=>Promise<boolean>)|undefined
  let revision=0
  function cancel(){revision++;clearTimeout(timer);timer=undefined;queued=undefined}
  function submit(save:()=>Promise<boolean>,rollback:()=>void,immediate=false){
    cancel()
    const id=revision
    const run=async()=>{
      clearTimeout(timer);timer=undefined;queued=undefined
      let saved=false
      try{saved=await save()}catch{saved=false}
      if(id===revision&&!saved)rollback()
      return saved
    }
    if(immediate)return run()
    queued=run
    timer=setTimeout(()=>{void run()},280)
  }
  function flush(){
    if(!queued)return
    return queued()
  }
  return {submit,cancel,flush,pending:()=>!!queued}
}
