import {ProjectionCache,projectCellField,type ProjectionMessage,type ProjectionResult} from './recolor'

const plans=new ProjectionCache(),fields=new Map<number,Float64Array>()
let bytes=0
self.onmessage=({data}:MessageEvent<ProjectionMessage>)=>{
  if('retain' in data){
    plans.retain(data.retain)
    return
  }
  const {mesh,field,origin,edges,positions}=data
  const start=performance.now()
  const plan=plans.get(mesh,edges,positions)
  const planMs=performance.now()-start
  const values=data.values??fields.get(field)
  if(!values)throw Error('缺少投影场数据')
  if(fields.delete(field))bytes-=values.byteLength
  while(fields.size&&bytes+values.byteLength>48*1024*1024){
    const [id,old]=fields.entries().next().value!
    fields.delete(id);bytes-=old.byteLength
  }
  if(values.byteLength<=48*1024*1024){fields.set(field,values);bytes+=values.byteLength}
  const out=data.out??new Float32Array(plan.base.length)
  const ready=performance.now()
  projectCellField(plan,values,out,origin)
  const projectMs=performance.now()-ready
  const result:ProjectionResult={meshes:plans.keys,fields:[...fields.keys()],out,planMs,projectMs}
  self.postMessage(result,{transfer:[out.buffer]})
}
