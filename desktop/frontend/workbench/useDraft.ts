import {useEffect, useRef, useState} from 'react'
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

export function useDraft(session: Session | undefined, onEdit: () => void) {
  const [draft,setDraft]=useState<Draft>()
  const activeGeneration=useRef(session?.generation)
  activeGeneration.current=session?.generation
  const latest=useRef<Draft|undefined>(undefined)
  const [saved,setSaved]=useState('')
  const [validated,setValidated]=useState<Validated>()
  const [gridError,setGridError]=useState('')
  const sequence=useRef(0)
  const nextId=useRef(0)
  const accepted=useRef(0)
  const recommendation=useRef<{key:string;config:Case}|undefined>(undefined)
  function revision(){return ++nextId.current}
  function apply(next:Validated) {
    const prev=latest.current!
    const applied={...prev,config:next.config,raw:{},recommend:false,revision:next.revision}
    sequence.current=accepted.current=next.revision
    latest.current=applied
    setDraft(applied)
    setValidated(next)
    setGridError('')
    onEdit()
  }

  function invalidate() {
    sequence.current=revision()
    recommendation.current=undefined
    setValidated(undefined)
    setGridError('')
  }
  function update(next: Omit<Draft,'revision'>) {
    setGridError('')
    const value={...next,revision:revision()}
    sequence.current=value.revision
    latest.current=value
    setDraft(value)
  }
  function replace(source: Source) {
    setSaved(JSON.stringify(source.baseline))
    setValidated(undefined)
    update({source,config:source.baseline,raw:{},gridMode:source.kind==='template'?'auto':'manual',recommend:false})
  }
  function template({id,label,config}: Template) {
    replace({kind:'template',id,label,baseline:config})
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
  function recommend() {
    const prev=latest.current!
    const raw={...prev.raw}
    for (const k of ['nx','ny','nz']) delete raw[k]
    update({...prev,raw,gridMode:'auto',recommend:true})
    onEdit()
  }

  useEffect(()=>{
    if (!session||!draft||draft.revision===accepted.current) return
    const {revision}=draft
    const timer=setTimeout(async()=>{
      try {
        const input=candidate(draft),key=gridKey(input)
        const reuse=draft.recommend&&recommendation.current?.key===key
        const next=await preview(revision,reuse?mergeCounts(input,recommendation.current!.config):input,draft.recommend&&!reuse)
        if(draft.recommend&&next.revision===revision&&session.generation===activeGeneration.current)
          recommendation.current={key,config:next.config}
        if (sequence.current!==revision||next.revision!==revision) return
        const raw={...draft.raw}
        if (draft.recommend) for (const k of ['nx','ny','nz']) delete raw[k]
        latest.current={...draft,config:next.config,recommend:false,raw}
        setValidated(next)
      } catch (e) {
        if (sequence.current===revision) setGridError(String(e))
      }
    },180)
    return ()=>clearTimeout(timer)
  },[session,draft])

  const snapshot=validated?.revision===draft?.revision?validated:undefined
  const c=snapshot?.config??draft?.config
  const form:Form=c?{...Object.fromEntries(Object.entries(fields(c)).map(([k,v])=>[k,String(v)])),...draft?.raw}:{}
  const dirty=!!draft&&(!snapshot||JSON.stringify(snapshot.config)!==saved)
  function markSaved(revision:number) {
    if (snapshot && sequence.current===revision && snapshot.revision===revision) setSaved(JSON.stringify(snapshot.config))
  }
  const stable=validated&&draft&&!gridError&&validated.config.geometry.tpms===form.tpms&&
    validated.config.geometry.L_cell_mm===Number(form.cell)&&validated.config.geometry.t_wall_mm===Number(form.wall)
  return {apply,revision,currentRevision:()=>sequence.current,source:draft?.source,form,c,snapshot,display:stable?validated:undefined,gridError,dirty,
    manual:draft?.gridMode==='manual',recommend,template,replace,reconnect,change,invalidate,markSaved}
}
