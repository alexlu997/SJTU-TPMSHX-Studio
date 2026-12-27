import {useEffect, useRef, useState} from 'react'
import {validationQueue} from './validation'
import {gridKey,mergeCounts} from './editorModel'
import {candidate, fields} from './caseDraft'
import {preview, type Validated} from '../bridge'
import type {Case, Session, Source, Template} from '../data'
import type {Form} from './SetupInspector'

type Draft = {
  source: Source
  config: Case
  raw: Form
  gridMode: 'manual'|'auto'
  recommend: boolean
  revision: number
}

export function useDraft(session: Session | undefined, onEdit: () => void,active=true) {
  const [queue]=useState(validationQueue)
  const [draft,setDraft]=useState<Draft>()
  const [replaced,keep]=useState<{draft:Draft;saved:string}>()
  const activeGeneration=useRef(session?.generation)
  activeGeneration.current=session?.generation
  const latest=useRef<Draft|undefined>(undefined)
  const [saved,setSaved]=useState('')
  const [validated,setValidated]=useState<Validated>()
  const [display,setDisplay]=useState<Validated>()
  function receivePreview(next?:Validated){
    setValidated(next)
    if(!next||next.grid.axes&&!next.grid.errors.length)setDisplay(next)
  }
  const [gridError,setGridError]=useState('')
  const sequence=useRef(0)
  const nextId=useRef(0)
  const accepted=useRef(0)
  const recommendation=useRef<{key:string;config:Case}|undefined>(undefined)
  function revision(){return ++nextId.current}
  function apply(next:Validated,source?:Source) {
    keep(undefined)
    const prev=latest.current!
    const applied:Draft={...prev,...(source?{source,gridMode:'manual'}:{}),config:next.config,raw:{},recommend:false,revision:next.revision}
    if(source)setSaved(JSON.stringify(source.baseline))
    sequence.current=accepted.current=next.revision
    latest.current=applied
    setDraft(applied)
    receivePreview(next)
    setGridError('')
    onEdit()
  }

  function invalidate() {
    sequence.current=revision()
    recommendation.current=undefined
    receivePreview()
    setGridError('')
  }
  function update(next: Omit<Draft,'revision'>) {
    keep(undefined)
    setGridError('')
    const value={...next,revision:revision()}
    sequence.current=value.revision
    latest.current=value
    setDraft(value)
  }
  function replace(source: Source) {
    setSaved(JSON.stringify(source.baseline))
    receivePreview()
    update({source,config:source.baseline,raw:{},gridMode:source.kind==='template'?'auto':'manual',recommend:false})
  }
  function template({id,label,config}: Template) {
    replace({kind:'template',id,label,baseline:config})
  }
  function switchTemplate(t:Template){
    const previous=dirty&&latest.current?{draft:latest.current,saved}:undefined
    template(t)
    keep(previous)
  }
  function undoSwitch(){
    if(!replaced)return
    setSaved(replaced.saved)
    receivePreview()
    update(replaced.draft)
    onEdit()
  }
  function reconnect(s: Session) {
    if (latest.current) update(latest.current)
    else template(s.cases.find(t=>t.id==='shanghai-2d')!)
  }
  function change(key:string,value:string) {
    const prev=latest.current!
    const counts=['nx','ny','nz'].includes(key)
    const geometry=['tpms','cell','wall'].includes(key)
    const gridMode=counts?'manual':prev.gridMode
    update({...prev,raw:{...prev.raw,[key]:value},gridMode,recommend:gridMode==='auto'&&(geometry||prev.recommend)})
    onEdit()
  }
  function refine(){
    const prev=latest.current
    if(!prev||!originalShanghai||prev.revision!==snapshot?.revision)return
    update({...prev,raw:{...prev.raw,nx:'200',ny:'50',nz:'50'},gridMode:'manual',recommend:false})
    onEdit()
  }
  function recommend() {
    const prev=latest.current!
    const raw={...prev.raw}
    for (const k of ['nx','ny','nz']) delete raw[k]
    update({...prev,raw,gridMode:'auto',recommend:true})
    onEdit()
  }

  const [requested,request]=useState<number>()
  const waiting=useRef<{resolve:(v:Validated)=>void;reject:(e:Error)=>void}|undefined>(undefined)
  function ensure():Promise<Validated>{
    if(!session||!draft||draft.revision!==sequence.current||waiting.current)
      return Promise.reject(Error('请等工作台输入就绪后重试。'))
    if(snapshot)return snapshot.grid.axes&&!snapshot.grid.errors.length?Promise.resolve(snapshot):
      Promise.reject(Error('请先修正工作台网格。'))
    return new Promise((resolve,reject)=>{
      waiting.current={resolve,reject}
      request(draft.revision)
    })
  }
  useEffect(()=>{
    if(requested===undefined||!waiting.current)return
    if(!session||requested!==sequence.current||validated?.revision===requested){
      if(session&&requested===sequence.current&&validated?.grid.axes&&!validated.grid.errors.length)waiting.current.resolve(validated)
      else waiting.current.reject(Error('工作台输入已变更或无效，请重新核对。'))
      waiting.current=undefined
      request(undefined)
    }
  },[session,draft,requested,validated])
  useEffect(()=>{
    if((!active&&requested===undefined)||!session||!draft||draft.revision===accepted.current||draft.revision===validated?.revision)return
    const {revision}=draft
    const cancel=queue.schedule(async()=>{
      if(sequence.current!==revision||session.generation!==activeGeneration.current)return
      try {
        const input=candidate(draft),key=gridKey(input)
        const reuse=draft.recommend&&recommendation.current?.key===key
        const next=await preview(revision,reuse?mergeCounts(input,recommendation.current!.config):input,draft.recommend&&!reuse)
        if(sequence.current===revision&&draft.recommend&&next.revision===revision&&session.generation===activeGeneration.current)
          recommendation.current={key,config:next.config}
        if(sequence.current!==revision||session.generation!==activeGeneration.current)return
        if(next.revision!==revision)throw Error('试算版本不一致，请重新核验。')
        const raw={...draft.raw}
        if (draft.recommend) for (const k of ['nx','ny','nz']) delete raw[k]
        latest.current={...draft,config:next.config,recommend:false,raw}
        receivePreview(next)
      } catch (e) {
        if (sequence.current===revision&&session.generation===activeGeneration.current){
          setGridError(String(e))
          waiting.current?.reject(Error(String(e)))
          waiting.current=undefined
          request(undefined)
        }
      }
    })
    if(requested===revision)queue.flush()
    return cancel
  },[session,draft,active,queue,requested])

  const snapshot=validated?.revision===draft?.revision?validated:undefined
  const c=snapshot?.config??draft?.config
  const form:Form=c?{...Object.fromEntries(Object.entries(fields(c)).map(([k,v])=>[k,String(v)])),...draft?.raw}:{}
  const dirty=!!draft&&(snapshot?JSON.stringify(snapshot.config)!==saved:
    draft.recommend||Object.keys(draft.raw).length>0||JSON.stringify(draft.config)!==saved)
  function markSaved(revision:number) {
    if (snapshot && sequence.current===revision && snapshot.revision===revision) setSaved(JSON.stringify(snapshot.config))
  }
  const source=draft?.source
  const originalShanghai=source?.kind==='template'&&source.id==='shanghai-3d'&&snapshot&&snapshot.config.solver.Nz>1&&
    JSON.stringify(mergeCounts(snapshot.config,source.baseline))===JSON.stringify(source.baseline)
  const fine=originalShanghai&&draft?.gridMode==='manual'&&snapshot.grid.cell_count===500000&&
    snapshot.grid.actual_shape?.join(',')==='200,50,50'
  return {switchTemplate,undoSwitch:replaced?undoSwitch:undefined,refine:originalShanghai?refine:undefined,fine,apply,revision,currentRevision:()=>sequence.current,source:draft?.source,form,c,snapshot,flush:queue.flush,display,gridError,dirty,
    manual:draft?.gridMode==='manual',recommend,template,replace,reconnect,change,invalidate,markSaved,ensure}
}
