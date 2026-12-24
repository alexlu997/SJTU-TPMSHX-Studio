import {useEffect,useLayoutEffect,useRef,useState} from 'react'
import {call,preview,resolveFlow,type Flows,type Validated} from '../bridge'
import type {Case,Session} from '../data'
import {firstProblem,gridKey,hasDepth,massSides,mergeCounts,startEdit,type Edit,type Page,type Problem} from './editorModel'
import type {useDraft} from './useDraft'

type Trial={edit:Edit;revision:number}
type Ready={snapshot:Validated;flows?:Flows;generation:number}
export type Prompt={kind:'up'|'depth'}|{kind:'down';dirs:Partial<Record<'A'|'B',number>>}|{kind:'direction';dir:number}
type Leave={after?:()=>void}
type Parent=ReturnType<typeof useDraft>

export function useEditor(parent:Parent,session?:Session){
  const [trial,setTrial]=useState<Trial>()
  const latest=useRef<Trial|undefined>(undefined)
  const [ready,setReady]=useState<Ready>()
  const [failure,setFailure]=useState<Problem>()
  const [page,setPage]=useState<Page>({group:'domain',side:'A'})
  const [prompt,setPrompt]=useState<Prompt>()
  const [leave,setLeave]=useState<Leave>()
  const [saving,setSaving]=useState(false)
  const start=useRef<{entry:string;scroll:number;config:Case}|undefined>(undefined)
  const recommendation=useRef<{key:string;config:Case}|undefined>(undefined)
  const flight=useRef(Promise.resolve())
  const activeGeneration=useRef(session?.generation)
  activeGeneration.current=session?.generation
  const generation=session?.generation

  function update(edit:Edit){
    const next={edit,revision:parent.revision()}
    latest.current=next
    setTrial(next)
    setFailure(undefined)
  }
  function open(page:Page,entry:string){
    const config=parent.snapshot?.config
    if(!config||trial)return
    start.current={config,entry,scroll:document.querySelector('aside .scroll')!.scrollTop}
    recommendation.current={key:gridKey(config),config}
    setPage(page)
    update(startEdit(config,parent.manual))
  }
  function change(fn:(edit:Edit)=>void,expected?:number){
    if(!latest.current||saving||leave||expected!==undefined&&latest.current.revision!==expected)return
    const edit=structuredClone(latest.current.edit)
    fn(edit)
    update(edit)
  }
  const local=trial&&firstProblem(trial.edit)
  const problem=local??failure
  const current=parent.snapshot&&ready&&ready.generation===generation&&ready.snapshot.revision===trial?.revision?ready:undefined
  const last=ready?.generation===generation?ready?.snapshot:parent.snapshot
  const display=trial&&last&&gridKey(last.config)===gridKey(trial.edit.config)&&
    JSON.stringify([last.config.bc_A,last.config.bc_B])===JSON.stringify([trial.edit.config.bc_A,trial.edit.config.bc_B])?last:undefined
  const dirty=!!trial&&(!!local||JSON.stringify(trial.edit.config)!==JSON.stringify(start.current?.config))

  useEffect(()=>{
    if(!trial||generation===undefined||firstProblem(trial.edit))return
    let active=true
    const {edit,revision}=trial
    const valid=()=>active&&latest.current===trial&&generation===activeGeneration.current
    const validate=async()=>{
      if(!valid())return
      try{
        const key=gridKey(edit.config)
        const cached=recommendation.current
        const auto=!edit.manual&&cached?.key!==key
        const input=!edit.manual&&cached?.key===key?mergeCounts(edit.config,cached.config):edit.config
        const snapshot=await preview(revision,input,auto,true)
        if(snapshot.revision!==revision||generation!==activeGeneration.current)return
        if(auto&&latest.current&&gridKey(latest.current.edit.config)===key)recommendation.current={key,config:snapshot.config}
        if(!valid())return
        const config=snapshot.config
        const flows=hasDepth(config)?await resolveFlow(revision,config,massSides(config).length<2):undefined
        if(!valid()||flows&&flows.revision!==revision)return
        setFailure(undefined)
        setReady({snapshot,flows,generation})
      }catch(error){
        if(!valid())return
        const message=String(error)
        const field=message.match(/(?:geometry|solver|fluid_[AB]|bc_[AB])\.\w+/)?.[0]??''
        setFailure({message,field})
      }
    }
    const timer=setTimeout(()=>{flight.current=flight.current.then(validate)},180)
    return ()=>{active=false;clearTimeout(timer)}
  },[trial,generation])

  function cancel(after?:()=>void){
    if(saving)return
    latest.current=undefined
    setTrial(undefined)
    setPrompt(undefined)
    setLeave(undefined)
    setReady(undefined)
    setFailure(undefined)
    if(after){start.current=undefined;after()}
  }
  function back(after?:()=>void){
    if(saving)return
    if(!trial){after?.();return}
    if(dirty)setLeave({after})
    else cancel(after)
  }
  useLayoutEffect(()=>{
    if(trial||!start.current)return
    const {entry,scroll}=start.current
    start.current=undefined
    const el=document.querySelector<HTMLElement>('aside .scroll')
    if(!el)return
    el.scrollTop=scroll
    el.querySelector<HTMLElement>(`[data-edit="${entry}"]`)?.focus({preventScroll:true})
  },[trial])

  async function apply(){
    if(!dirty||!current||!trial||problem||saving||leave||trial!==latest.current)return
    setSaving(true)
    try{
      await call('apply_preview',{revision:trial.revision})
      if(trial===latest.current&&generation===activeGeneration.current){
        parent.apply(current.snapshot)
        cancel()
      }
    }catch(e){
      if(latest.current===trial)setFailure({field:'',message:String(e)})
    }finally{setSaving(false)}
  }
  return {trial,open,prompt,setPrompt,page,setPage,leave,stay:()=>setLeave(undefined),back,cancel,apply,
    current,display,problem,change,saving,dirty}
}
export type Controller=ReturnType<typeof useEditor>
