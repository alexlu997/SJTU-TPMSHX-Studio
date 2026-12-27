import {useState} from 'react'
import {parameters,type Original} from './history'
import type {Entry} from './historyState'
import type {Migration} from '../data'

export function ArchiveParameters({row}:{row:Entry}){
  const [doc,show]=useState<Original>()
  const [error,fail]=useState('')
  const [busy,setBusy]=useState(false)
  async function read(){
    setBusy(true)
    fail('')
    try{show(await parameters(row))}catch(e){fail(String(e))}
    finally{setBusy(false)}
  }
  return <div className="archive-parameters">
    <button disabled={busy} data-testid="history-parameters" onClick={()=>doc?show(undefined):read()}>
      {doc?'收起原参数':busy?'正在读取…':'查看原参数（只读）'}</button>
    {error&&<p role="alert">{error}</p>}
    {doc&&<><p>{doc.physics_label} · 原配置 SHA-256 {doc.config_sha256}</p>
      <pre>{JSON.stringify({config:doc.config,resolved:doc.resolved},null,2)}</pre></>}
  </div>
}

export function MigrationNotice({migration,changes}:Migration){
  if(!migration&&!changes?.length)return null
  return <details className="migration" data-testid="migration">
    <summary>{migration||'配置规范化'} · {changes?.length??0} 项变更</summary>
    {changes?.map(({field,before,after})=><p key={field}>{field} · {JSON.stringify(before)} → {JSON.stringify(after)}</p>)}
  </details>
}
