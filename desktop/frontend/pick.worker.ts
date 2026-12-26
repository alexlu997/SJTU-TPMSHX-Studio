import {buildIndex,type PickMessage} from './pickIndex'

let positions:Float32Array,indices:Uint32Array,index:ReturnType<typeof buildIndex>
self.onmessage=({data}:MessageEvent<PickMessage>)=>{
  if(data==='build'){
    index=buildIndex(positions,indices)
    self.postMessage('ready')
  }else if('vertices' in data){
    positions=new Float32Array(data.vertices)
    indices=new Uint32Array(data.indices)
  }else if('chunk' in data){
    const dst=data.chunk instanceof Float32Array?positions:indices
    dst.set(data.chunk,data.offset)
  }else self.postMessage({seq:data.seq,result:index.intersect(data)})
}
