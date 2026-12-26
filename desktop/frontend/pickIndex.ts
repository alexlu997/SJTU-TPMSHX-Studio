import {Matrix4,Ray,Triangle,Vector3} from 'three'

export type PickRay={seq:number;origin:number[];direction:number[];matrix:number[];clip:number[]}
export type PickResult={face:number;point:number[];weights:number[];distance:number}
export type PickMessage={vertices:number;indices:number}|{offset:number;chunk:Float32Array|Uint32Array}|'build'|PickRay

// Store each face once. Full triangle bounds also cover faces that span several bins.
export function buildIndex(positions:Float32Array,indices:Uint32Array){
  const count=indices.length/3
  const n=Math.min(64,Math.max(1,Math.ceil(Math.cbrt(count/12))))
  const bins=n*n*n
  const bytes=4*(count+8*bins+1)
  if(bytes>32*1024*1024)throw Error('拾取索引超出内存上限')
  const low=[Infinity,Infinity,Infinity],high=[-Infinity,-Infinity,-Infinity]
  for(let i=0;i<positions.length;i+=3)for(let d=0;d<3;d++){
    low[d]=Math.min(low[d],positions[i+d]);high[d]=Math.max(high[d],positions[i+d])
  }
  const scale=high.map((v,d)=>n/((v-low[d]||1)*3))
  const offsets=new Uint32Array(bins+1),faces=new Uint32Array(count)
  const bounds=new Float32Array(6*bins)
  for(let j=0;j<bounds.length;j+=6){
    bounds[j]=bounds[j+1]=bounds[j+2]=Infinity
    bounds[j+3]=bounds[j+4]=bounds[j+5]=-Infinity
  }
  function bin(a:number,b:number,c:number){
    let id=0
    for(let d=0;d<3;d++){
      const centroid=(positions[a+d]+positions[b+d]+positions[c+d]-3*low[d])*scale[d]
      id=id*n+Math.max(0,Math.min(n-1,Math.floor(centroid)))
    }
    return id
  }
  for(let i=0;i<indices.length;i+=3){
    const a=3*indices[i],b=3*indices[i+1],c=3*indices[i+2],id=bin(a,b,c)
    offsets[id+1]++
    for(let d=0;d<3;d++){
      const j=6*id+d,x=positions[a+d],y=positions[b+d],z=positions[c+d]
      bounds[j]=Math.min(bounds[j],x,y,z)
      bounds[j+3]=Math.max(bounds[j+3],x,y,z)
    }
  }
  for(let i=1;i<offsets.length;i++)offsets[i]+=offsets[i-1]
  const cursor=offsets.slice(0,bins)
  for(let i=0;i<indices.length;i+=3){
    const id=bin(3*indices[i],3*indices[i+1],3*indices[i+2])
    faces[cursor[id]++]=i/3
  }
  function intersect({origin,direction,matrix,clip}:PickRay){
    const world=new Matrix4().fromArray(matrix),local=world.clone().invert()
    const start=new Vector3().fromArray(origin)
    const ray=new Ray(start.clone(),new Vector3().fromArray(direction)).applyMatrix4(local)
    const o=ray.origin.toArray(),v=ray.direction.toArray()
    const a=new Vector3(),b=new Vector3(),c=new Vector3(),point=new Vector3(),p=new Vector3(),weights=new Vector3()
    let best:PickResult|undefined
    outer:for(let i=0;i<bins;i++){
      if(offsets[i]===offsets[i+1])continue
      let enter=0,leave=Infinity
      for(let d=0;d<3;d++){
        const lo=bounds[6*i+d]-o[d],hi=bounds[6*i+d+3]-o[d]
        if(v[d]===0){
          if(lo>0||hi<0)continue outer
        }else{
          const l=lo/v[d],h=hi/v[d]
          enter=Math.max(enter,Math.min(l,h));leave=Math.min(leave,Math.max(l,h))
          if(leave+Number.EPSILON*Math.max(1,enter)<enter)continue outer
        }
      }
      for(let j=offsets[i];j<offsets[i+1];j++){
        const face=faces[j],offset=3*face
        a.fromArray(positions,3*indices[offset]);b.fromArray(positions,3*indices[offset+1]);c.fromArray(positions,3*indices[offset+2])
        if(!ray.intersectTriangle(a,b,c,false,point))continue
        p.copy(point).applyMatrix4(world)
        const distance=start.distanceTo(p)
        if(best&&(distance>best.distance||distance===best.distance&&face>=best.face))continue
        const result=p.toArray()
        p.applyMatrix4(local)
        if(Math.fround(p.x*clip[0]+p.y*clip[1]+p.z*clip[2])+clip[3]<0)continue
        Triangle.getBarycoord(point,a,b,c,weights)
        best={distance,point:result,face,weights:weights.toArray()}
      }
    }
    return best
  }
  return {intersect,bytes}
}
