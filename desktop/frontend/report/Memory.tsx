import {useEffect,useImperativeHandle,useMemo,useState,type Ref} from 'react'
import {FileText,FolderOpen,RefreshCw} from 'lucide-react'
import {invoke} from '@tauri-apps/api/core'
import type {MemoryView} from './protocol'

export type MemoryHandle={guard:(proceed:()=>void)=>void}
type Props={
  ref?:Ref<MemoryHandle>
  initial?:MemoryView
  busy:boolean
  onSaved:(view:MemoryView)=>Promise<void>|void
  close:()=>void
}
type ConfirmAction='template'|'reload'|'leave'
const encoder=new TextEncoder()
export function MemoryPanel({ref,initial,busy,onSaved,close}:Props){
  const [disk,setDisk]=useState<MemoryView|undefined>(initial)
  const [enabled,setEnabled]=useState(initial?.enabled??false)
  const [content,setContent]=useState(initial?.content??'')
  const [saving,setSaving]=useState(false)
  const [loading,setLoading]=useState(!initial)
  const [error,setError]=useState('')
  const [notice,setNotice]=useState('')
  const [confirmAction,setConfirmAction]=useState<ConfirmAction|null>(null)
  const [pendingLeave,setPendingLeave]=useState<{proceed:()=>void}>()

  const bytes=useMemo(()=>encoder.encode(content).length,[content])
  const limit=disk?.max_bytes??4096
  const over=bytes>limit
  const dirty=!!disk&&(enabled!==disk.enabled||content!==disk.content)

  async function doReload(){
    setLoading(true);setError('');setNotice('');setConfirmAction(null);setPendingLeave(undefined)
    try{
      const view=await invoke<MemoryView>('report_memory_read')
      setDisk(view);setEnabled(view.enabled);setContent(view.content)
      await onSaved(view)
    }catch(e){setError(String(e))}
    finally{setLoading(false)}
  }

  useEffect(()=>{
    void doReload()
  },[])

  function guard(proceed:()=>void){
    if(saving)return
    if(dirty){
      setPendingLeave({proceed})
      setConfirmAction('leave')
      return
    }
    proceed()
  }

  useImperativeHandle(ref,()=>({guard}))

  async function save(proceed?:()=>void){
    if(!disk||saving||busy||over)return
    setSaving(true);setError('');setNotice('');setConfirmAction(null);setPendingLeave(undefined)
    try{
      const next=await invoke<MemoryView>('report_memory_save',{
        enabled,content,expectedDigest:disk.digest
      })
      setDisk(next);setEnabled(next.enabled);setContent(next.content)
      await onSaved(next)
      setNotice('已保存，将在下一条消息实时生效。')
      proceed?.()
    }catch(e){setError(String(e))}
    finally{setSaving(false)}
  }

  async function reveal(){
    setError('')
    try{await invoke('report_memory_reveal')}
    catch(e){setError(String(e))}
  }

  function requestTemplate(){
    if(!disk)return
    if(content.trim()){
      setPendingLeave(undefined)
      setConfirmAction('template')
      return
    }
    setConfirmAction(null)
    setContent(disk.template)
    setNotice('已填入参考模板草稿，确认内容后点击「保存」才会写入文件。')
  }

  function requestReload(){
    if(dirty){
      setPendingLeave(undefined)
      setConfirmAction('reload')
      return
    }
    void doReload()
  }

  function requestClose(){
    guard(close)
  }

  function confirmProceed(){
    if(confirmAction==='template'&&disk){
      setConfirmAction(null)
      setContent(disk.template)
      setNotice('已填入参考模板草稿，确认内容后点击「保存」才会写入文件。')
    }else if(confirmAction==='reload'){
      void doReload()
    }else if(confirmAction==='leave'){
      const next=pendingLeave?.proceed
      setConfirmAction(null);setPendingLeave(undefined)
      next?.()
    }
  }

  const locked=saving||loading||busy
  const confirmMessage=confirmAction==='template'
    ?'当前草稿非空，是否用参考模板覆盖草稿区？（未点保存前不会改动磁盘文件）'
    :confirmAction==='reload'
    ?'刷新将丢弃当前未保存的草稿改动，确认从磁盘重新读取？'
    :'工程偏好尚未保存'
  const confirmLabel=confirmAction==='template'?'覆盖草稿':confirmAction==='reload'?'放弃草稿并刷新':'放弃更改'

  return <>
    <div className="rp-scroll memory-body">
      <label className="memory-toggle">
        <input data-memory-enabled type="checkbox" disabled={locked} checked={enabled}
          onChange={e=>{setEnabled(e.target.checked);setNotice('');setConfirmAction(null);setPendingLeave(undefined)}}/>
        <span>对话时附带工程偏好</span>
      </label>
      <p className="memory-hint">仅用于约定表达单位、分析重点与汇报风格（v1/harness/memory.md）；绝不覆写封存事实，也不替代当前提问中的算例参数原话。空文件或关闭时零输入开销。</p>
      <div className="memory-toolbar">
        <button type="button" data-memory-template disabled={locked||!disk} onClick={requestTemplate}>
          <FileText size={14}/>填入参考模板</button>
        <button type="button" data-memory-reload disabled={locked} onClick={requestReload}>
          <RefreshCw size={14}/>刷新文件</button>
        <button type="button" data-memory-reveal disabled={locked} onClick={()=>void reveal()}>
          <FolderOpen size={14}/>在文件夹中显示</button>
        <span className={over?'memory-bytes over':'memory-bytes'}>{bytes} / {limit} B</span>
      </div>
      {confirmAction&&<div className="memory-confirm" role="alert">
        <span>{confirmMessage}</span>
        {confirmAction==='leave'&&<button disabled={locked||over} onClick={()=>void save(pendingLeave?.proceed)}>保存并继续</button>}
        <button type="button" onClick={()=>{setConfirmAction(null);setPendingLeave(undefined)}}>继续编辑</button>
        <button type="button" data-memory-confirm className="danger" onClick={confirmProceed}>{confirmLabel}</button>
      </div>}
      <textarea data-memory-content disabled={locked} value={content}
        placeholder="用纯文本或 Markdown 写下你的换热器分析习惯，例如单位偏好、压降关注点、回答结构……"
        onChange={e=>{setContent(e.target.value);setNotice('');setConfirmAction(null);setPendingLeave(undefined)}}/>
      {disk?.warning&&<p className="memory-warn" role="alert">{disk.warning}</p>}
      {error&&<p className="memory-err" role="alert">{error}</p>}
      {notice&&<p className="memory-ok" role="status">{notice}</p>}
    </div>
    <div className="rp-actions">
      <span>{over?'已超出 4 KiB 上限，请精简内容':dirty?'有未保存的更改':'本地纯文本，不会写入核验导出报告'}</span>
      <button disabled={saving} onClick={requestClose}>{dirty?'取消':'关闭'}</button>
      <button data-memory-save className="primary" disabled={locked||!disk||over||(!dirty&&disk.health==='ok')} onClick={()=>void save()}>
        {saving?'正在保存…':'保存'}</button>
    </div>
  </>
}
