import {calibrationLabel,type Evidence} from '../calibration'
import {Play} from 'lucide-react'
export function Approval({approve,locked,resume,evidence}:{evidence?:Evidence;approve:()=>void;locked:boolean;resume:boolean}){
  const title=resume?'提交时将重新核验暂停记录':calibrationLabel({calibration_evidence:evidence})
  return <button data-approve title={title} className="primary" disabled={locked||(!resume&&evidence?.stage!=='prepared')} onClick={approve}><Play/>{resume?'继续计算':'开始计算'}</button>
}
