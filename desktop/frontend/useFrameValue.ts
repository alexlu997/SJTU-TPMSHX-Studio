import {useLayoutEffect,useRef} from 'react'

// Keep only the last slider sample. Commit it before a discrete action.
export function useFrameValue(apply:(value:number)=>void){
  const pending=useRef<{id:number;value:number}>(undefined)
  const latest=useRef(apply)
  useLayoutEffect(()=>{latest.current=apply})
  const cancel=()=>{
    if(pending.current)cancelAnimationFrame(pending.current.id)
    pending.current=undefined
  }
  useLayoutEffect(()=>cancel,[])
  const flush=()=>{
    if(!pending.current)return
    const {value}=pending.current
    cancel()
    latest.current(value)
  }
  return {flush,cancel,pending,queue(value:number){
    if(pending.current)pending.current.value=value
    else pending.current={id:requestAnimationFrame(flush),value}
  }}
}
