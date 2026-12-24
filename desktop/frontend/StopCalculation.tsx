import {useEffect,useRef,useState} from 'react'
import {Square} from 'lucide-react'

export function StopCalculation({stop}:{stop:()=>void}){
  const [confirm,ask]=useState(false)
  const trigger=useRef<HTMLButtonElement>(null)
  function keep(){
    ask(false)
    requestAnimationFrame(()=>trigger.current?.focus())
  }
  useEffect(()=>{
    if(!confirm)return
    function escape(e:KeyboardEvent){
      if(e.key!=='Escape')return
      e.preventDefault()
      e.stopPropagation()
      keep()
    }
    window.addEventListener('keydown',escape,true)
    return ()=>window.removeEventListener('keydown',escape,true)
  },[confirm])
  return confirm?<div role="group" aria-label="确认停止计算" className="stop-confirm">
    确认停止？
    <button autoFocus data-keep onClick={keep}>继续运行</button>
    <button className="stop-action" data-confirm-stop onClick={()=>{ask(false);stop()}}>确认停止</button>
  </div>:<button className="stop-action" data-stop ref={trigger} onClick={()=>ask(true)}><Square/>停止计算</button>
}
