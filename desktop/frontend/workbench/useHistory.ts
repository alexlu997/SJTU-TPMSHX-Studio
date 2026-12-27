import {useEffect,useRef,useState} from 'react'
import {call,connection,historyFind} from '../bridge'
import {appendPage,empty,upsertEntry,type Entry,type Listing,type Page,type Visibility} from './historyState'

export function useHistory(generation?:number) {
  const [list,setList]=useState<Listing>(empty)
  const [loading,setLoading]=useState(false)
  const [error,setError]=useState('')
  const [undo,setUndo]=useState<Entry>()
  const seq=useRef(0)

  async function refresh(visibility:Visibility='visible',more=false,target?:string):Promise<Listing|undefined> {
    const ticket=++seq.current
    setLoading(true)
    setError('')
    try {
      const cursor=more?list.next_cursor:null
      const page=await call<Page>('history_list',{visibility,limit:30,cursor})
      if(ticket!==seq.current)return
      if(cursor){
        const combined=appendPage(list,page,cursor)
        if(!combined)return refresh(visibility)
        setList(combined)
        return combined
      }
      const other=await call<Page>('history_list',{visibility:visibility==='visible'?'hidden':'visible',limit:1})
      if(ticket!==seq.current)return
      if(other.index_revision!==page.index_revision)return refresh(visibility,false,target)
      let next:Listing={...page,visibility,other:other.total}
      // A resumed row keeps its number and may be below the first page.
      while(target&&next.next_cursor&&!next.items.some(row=>row.root_job_id===target)){
        const part=await call<Page>('history_list',{visibility,limit:30,cursor:next.next_cursor})
        if(ticket!==seq.current)return
        const merged=appendPage(next,part,next.next_cursor)
        if(!merged)return refresh(visibility,false,target)
        next=merged
      }
      setList(next)
      return next
    }catch(e){
      if(ticket===seq.current)setError(String(e))
    }finally{if(ticket===seq.current)setLoading(false)}
  }

  useEffect(()=>{
    setList(empty)
    setUndo(undefined)
    setError('')
    setLoading(false)
    if(generation)void refresh()
    return ()=>{seq.current++}
  },[generation])

  async function locate(jobId:string,resumed?:Entry){
    let timer:ReturnType<typeof setTimeout>|undefined
    const row=await Promise.race([historyFind(jobId).catch(()=>null),new Promise<null>(resolve=>{
      timer=setTimeout(()=>resolve(null),2000)
    })])
    clearTimeout(timer)
    if(!generation||generation!==connection())return
    if(row&&row.job_id===jobId&&(!resumed||row.root_job_id===resumed.root_job_id&&row.number===resumed.number&&
      row.row_version>=resumed.row_version&&row.hidden===resumed.hidden))return row
    const page=await refresh(resumed?.hidden?'hidden':'visible',false,resumed?.root_job_id)
    return page?.items.find(item=>resumed?item.root_job_id===resumed.root_job_id:item.job_id===jobId)
  }
  function present(row:Entry) {
    if(generation&&generation===connection())setList(current=>upsertEntry(current,row))
  }
  return {list,error,loading,undo,setUndo,refresh,locate,present}
}
export type HistoryState=ReturnType<typeof useHistory>
