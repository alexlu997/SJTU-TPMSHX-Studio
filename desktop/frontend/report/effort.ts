// Keep keyboard changes local until the user pauses. Never save a cancelled drag.
export function effortCommit(){
  let timer:ReturnType<typeof setTimeout>|undefined
  let revision=0
  function cancel(){revision++;clearTimeout(timer)}
  function submit(save:()=>Promise<boolean>,rollback:()=>void,immediate=false){
    cancel()
    const id=revision
    const run=async()=>{
      let saved=false
      try{saved=await save()}catch{saved=false}
      if(id===revision&&!saved)rollback()
    }
    if(immediate)void run()
    else timer=setTimeout(run,280)
  }
  return {submit,cancel}
}
