// Publish approved text to the live reply only. Tool steps keep their own sequence.
export function replyBuffer(){
  let value='',pending='',frame:number|undefined
  const listeners=new Set<()=>void>()
  function flush(){
    if(frame!==undefined)cancelAnimationFrame(frame)
    frame=undefined
    if(!pending)return
    value+=pending;pending=''
    listeners.forEach(fn=>fn())
  }
  return {get:()=>value,flush,
    subscribe(listener:()=>void){listeners.add(listener);return ()=>{listeners.delete(listener)}},
    append(text:string){
      pending+=text
      frame??=requestAnimationFrame(flush)
    }
  }
}
