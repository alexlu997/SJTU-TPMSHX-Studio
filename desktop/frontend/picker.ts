import {Vector3,type Intersection,type Mesh,type Ray,type Vector4} from 'three'
import type {PickRay,PickResult} from './pickIndex'

export function picker(obj:Mesh,hit:(h?:Intersection)=>void,status:(text:string)=>void){
  const worker=new Worker(new URL('./pick.worker.ts',import.meta.url),{type:'module'})
  const positions=obj.geometry.getAttribute('position').array as Float32Array
  const index=obj.geometry.index!.array as Uint32Array
  let seq=0,busy=true,waiting:PickRay|undefined,disposed=false,timer:number
  function pump(){
    if(!waiting||busy||disposed)return
    worker.postMessage(waiting);waiting=undefined;busy=true
  }
  worker.onmessage=({data}:MessageEvent<'ready'|{seq:number;result?:PickResult}>)=>{
    if(disposed)return
    busy=false
    if(data==='ready')status('')
    else if(data.seq===seq){
      const r=data.result
      if(!r)hit()
      else{
        const i=3*r.face
        hit({object:obj,point:new Vector3().fromArray(r.point),distance:r.distance,faceIndex:r.face,
          barycoord:new Vector3().fromArray(r.weights),face:{a:index[i],b:index[i+1],c:index[i+2],normal:new Vector3(),materialIndex:0}})
      }
    }
    pump()
  }
  const dispose=()=>{disposed=true;clearTimeout(timer);worker.terminate();waiting=undefined}
  worker.onmessageerror=worker.onerror=()=>{dispose();status('拾取暂不可用，请切换到外表面。')}
  status('正在准备拾取')
  worker.postMessage({vertices:positions.length,indices:index.length})
  // Copy at most 4 MiB per task. The renderer still owns the source buffers.
  let offset=0,source:Float32Array|Uint32Array=positions
  function upload(){
    if(disposed)return
    const chunk=source.slice(offset,offset+1024*1024)
    const end=offset+chunk.length
    worker.postMessage({offset,chunk},[chunk.buffer])
    offset=end
    if(offset===source.length){
      if(source===index){worker.postMessage('build');return}
      source=index;offset=0
    }
    timer=window.setTimeout(upload,0)
  }
  timer=window.setTimeout(upload,0)
  return {dispose,cancel(){seq++;waiting=undefined},pick(ray:Ray,clip:Vector4){
    waiting={seq:++seq,origin:ray.origin.toArray(),direction:ray.direction.toArray(),matrix:obj.matrixWorld.toArray(),clip:clip.toArray()}
    pump()
  }}
}
