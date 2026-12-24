import {useEffect,useRef,useState} from 'react'
import {call} from '../bridge'
import {appendPage,empty,type Entry,type Listing,type Page,type Visibility} from './historyState'

export function useHistory(generation?:number) {
  const [list,setList]=useState<Listing>(empty)
  const [loading,setLoading]=useState(false)
  const [error,setError]=useState('')
  const [undo,setUndo]=useState<Entry>()
  const seq=useRef(0)

  async function refresh(visibility:Visibility='visible',more=false):Promise<Listing|undefined> {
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
      if(other.index_revision!==page.index_revision)return refresh(visibility)
      const next={...page,visibility,other:other.total}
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

  return {list,error,loading,undo,setUndo,refresh}
}
export type HistoryState=ReturnType<typeof useHistory>
