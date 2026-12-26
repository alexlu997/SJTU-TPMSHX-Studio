// Keep keyboard changes local until the user pauses, blurs, closes, or sends. Never save a cancelled drag.
export function effortCommit(){
  let timer:ReturnType<typeof setTimeout>|undefined
  let queued:(()=>Promise<boolean>)|undefined
  let inflight:Promise<boolean>|undefined
  let revision=0
  function cancel(){revision++;clearTimeout(timer);timer=undefined;queued=undefined}
  function submit(save:()=>Promise<boolean>,rollback:()=>void,immediate=false){
    cancel()
    const id=revision
    const run=()=>{
      clearTimeout(timer);timer=undefined;queued=undefined
      let p:Promise<boolean>
      p=(async()=>{
        let saved=false
        try{saved=await save()}catch{saved=false}
        if(id===revision&&!saved)rollback()
        return saved
      })().finally(()=>{if(inflight===p)inflight=undefined})
      inflight=p
      return p
    }
    if(immediate)return run()
    queued=run
    timer=setTimeout(()=>{void run()},280)
  }
  function flush(){
    if(queued)return queued()
    return inflight
  }
  return {submit,cancel,flush,pending:()=>!!queued||!!inflight}
}
