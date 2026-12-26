import {useEffect,useLayoutEffect,useRef,useState} from 'react'
import {gridErrorMessage} from '../Plan'
import {validationQueue,applyIntent} from './validation'
import {call,preview,resolveFlow,type Flows,type Validated} from '../bridge'
import type {Case,Session} from '../data'
import {cloneEdit,typical,fillTypical,type Repair,firstProblem,gridKey,hasDepth,massSides,mergeCounts,startEdit,type Edit,type Page,type Problem} from './editorModel'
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
  const [failure,setFailure]=useState<(Problem&{repair?:Repair;generation:number})>()
  const [page,setPage]=useState<Page>({group:'domain',side:'A'})
  const [prompt,setPrompt]=useState<Prompt>()
  const [leave,setLeave]=useState<Leave>()
  const [saving,setSaving]=useState(false)
  const start=useRef<{entry:string;scroll:number;config:Case;json:string}|undefined>(undefined)
  const recommendation=useRef<{key:string;config:Case}|undefined>(undefined)
  const [queue]=useState(validationQueue),[intent]=useState(applyIntent)
  const [waiting,setWaiting]=useState(false)
  const revoke=()=>{intent.cancel();setWaiting(false)}
  useLayoutEffect(()=>{revoke()},[session?.generation,prompt,leave])
  const activeGeneration=useRef(session?.generation)
  activeGeneration.current=session?.generation
  const generation=session?.generation

  function update(edit:Edit){
    revoke()
    const next={edit,revision:parent.revision()}
    latest.current=next
    setTrial(next)
    setFailure(undefined)
  }
  function open(page:Page,entry:string){
    const config=parent.snapshot?.config
    if(!config||trial)return
    start.current={config,json:JSON.stringify(config),entry,scroll:document.querySelector('aside .scroll')!.scrollTop}
    recommendation.current={key:gridKey(config),config}
    setPage(page)
    update(startEdit(config,parent.manual))
  }
  function change(fn:(edit:Edit)=>void,expected?:number){
    if(!latest.current||saving||leave||expected!==undefined&&latest.current.revision!==expected)return
    const edit=cloneEdit(latest.current.edit)
    fn(edit)
    update(edit)
  }
  const local=trial&&firstProblem(trial.edit)
  const problem=local??(failure?.generation===generation?failure:undefined)
  const template=session?.cases.find(t=>t.id==='shanghai-2d')?.config
  function suggest(field:string,second?:string){
    if(template&&start.current&&trial)return typical(trial.edit,start.current.config,field,template,second)
  }
  const repair=local?suggest(local.field):failure?.generation===generation?failure?.repair:undefined
  const current=parent.snapshot&&ready&&ready.generation===generation&&ready.snapshot.revision===trial?.revision?ready:undefined
  const display=ready?.generation===generation?ready?.snapshot:parent.display
  const dirty=!!trial&&(!!local||JSON.stringify(trial.edit.config)!==start.current?.json)

  useEffect(()=>{
    if(!trial||generation===undefined||firstProblem(trial.edit))return
    let active=true
    const {edit,revision}=trial
    const fieldOf=(e:unknown)=>String(e).match(/(?:geometry|solver|fluid_[AB]|bc_[AB])\.\w+/)?.[0]??''
    const valid=()=>active&&latest.current===trial&&generation===activeGeneration.current
    const validate=async()=>{
      if(!valid())return
      try{
        const key=gridKey(edit.config)
        const cached=recommendation.current
        const auto=!edit.manual&&cached?.key!==key
        const input=!edit.manual&&cached?.key===key?mergeCounts(edit.config,cached.config):edit.config
        const snapshot=await preview(revision,input,auto,true)
        if(snapshot.revision!==revision)throw Error('试算版本不一致，请重新核验。')
        if(generation!==activeGeneration.current)return
        if(!snapshot.grid.axes||snapshot.grid.errors.length)
          throw Error(snapshot.grid.errors.map(gridErrorMessage).join(' ')||'网格无效，请检查参数。')
        if(auto&&latest.current&&gridKey(latest.current.edit.config)===key)recommendation.current={key,config:snapshot.config}
        if(!valid())return
        const config=snapshot.config
        const flows=snapshot.flows??(hasDepth(config)?await resolveFlow(revision,config,massSides(config).length<2):undefined)
        if(!valid())return
        if(flows&&flows.revision!==revision)throw Error('入口换算结果已失效，请重新核验。')
        setFailure(undefined)
        setReady({snapshot,flows,generation})
      }catch(error){
        if(!valid())return
        revoke()
        const message=String(error),field=fieldOf(error)
        let repair=suggest(field)
        if(repair&&repair.changes.length===1){
          // Check for a second invalid inlet field without replacing the trial preview.
          const probe=cloneEdit(edit)
          fillTypical(probe,repair)
          try{await resolveFlow(revision,probe.config,false)}
          catch(next){repair=suggest(field,fieldOf(next))}
        }
        if(valid())setFailure({message,field,repair,generation})
      }
    }
    const cancel=queue.schedule(validate)
    return ()=>{active=false;cancel()}
  },[trial,generation])

  function cancel(after?:()=>void){
    if(saving)return
    revoke()
    latest.current=undefined
    setTrial(undefined)
    setPrompt(undefined)
    setLeave(undefined)
    setReady(undefined)
    setFailure(undefined)
    if(after){start.current=undefined;after()}
  }
  function back(after?:()=>void){
    revoke()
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
    revoke()
    if(!dirty||!current?.snapshot.grid.axes||!trial||problem||saving||leave||trial!==latest.current)return
    setSaving(true)
    try{
      await call('apply_preview',{revision:trial.revision})
      if(trial===latest.current&&generation===activeGeneration.current){
        parent.apply(current.snapshot)
        cancel()
      }
    }catch(e){
      if(latest.current===trial&&generation!==undefined&&generation===activeGeneration.current)setFailure({field:'',message:String(e),generation})
    }finally{setSaving(false)}
  }
  function enter(){
    if(!trial||!dirty||prompt||problem||saving||leave||trial!==latest.current)return
    if(current)void apply()
    else {intent.request(trial.revision);setWaiting(true);queue.flush()}
  }
  useLayoutEffect(()=>{
    if(!waiting||!trial)return
    if(problem||!session||prompt||leave){revoke();return}
    if(current&&intent.take(trial.revision))void apply()
  },[waiting,current,trial,problem,session,prompt,leave])
  function restore(){
    if(start.current&&!saving)update(startEdit(start.current.config,parent.manual))
  }
  return {trial,flush:queue.flush,enter,revoke,restore,waiting,initial:start.current?.config,open,prompt,setPrompt,page,setPage,leave,stay:()=>setLeave(undefined),back,cancel,apply,
    current,display,problem,repair,change,saving,dirty}
}
export type Controller=ReturnType<typeof useEditor>
