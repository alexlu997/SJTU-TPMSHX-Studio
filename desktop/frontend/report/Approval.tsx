import {Play} from 'lucide-react'
export function Approval({approve,locked,resume}:{approve:()=>void;locked:boolean;resume:boolean}){
  return <button data-approve className="primary" disabled={locked} onClick={approve}><Play/>{resume?'继续计算':'开始计算'}</button>
}
