import {calibrationLabel,type Evidence} from '../calibration'
import {Play} from 'lucide-react'
export function Approval({approve,locked,resume,evidence}:{evidence?:Evidence;approve:()=>void;locked:boolean;resume:boolean}){
  return <button data-approve title={calibrationLabel({calibration_evidence:evidence})} className="primary" disabled={locked||evidence?.stage!=='prepared'} onClick={approve}><Play/>{resume?'继续计算':'开始计算'}</button>
}
