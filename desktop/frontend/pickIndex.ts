import {Matrix4,Ray,Triangle,Vector3} from 'three'

export type PickRay={seq:number;origin:number[];direction:number[];matrix:number[];clip:number[]}
export type PickResult={face:number;point:number[];weights:number[];distance:number}
export type PickMessage={vertices:number;indices:number}|{offset:number;chunk:Float32Array|Uint32Array}|'build'|PickRay

const MAX_BYTES=32*1024*1024
const MAX_CELL_SPAN=8

// Index each triangle in every grid cell its bounds overlap, and traverse rays with exact 3D DDA.
export function buildIndex(positions:Float32Array,indices:Uint32Array){
  const count=indices.length/3
  let n=Math.min(64,Math.max(1,Math.ceil(Math.cbrt(count/12))))
  if(4*(count+n*n*n+1)>MAX_BYTES)throw Error('拾取索引超出内存上限')
  if(!count||!positions.length)return {intersect:()=>undefined as PickResult|undefined,bytes:0}

  let lowX=Infinity,lowY=Infinity,lowZ=Infinity
  let highX=-Infinity,highY=-Infinity,highZ=-Infinity
  for(let i=0;i<positions.length;i+=3){
    const x=positions[i],y=positions[i+1],z=positions[i+2]
    if(x<lowX)lowX=x; if(x>highX)highX=x
    if(y<lowY)lowY=y; if(y>highY)highY=y
    if(z<lowZ)lowZ=z; if(z>highZ)highZ=z
  }
  const extX=highX-lowX,extY=highY-lowY,extZ=highZ-lowZ
  const epsX=extX*1e-6,epsY=extY*1e-6,epsZ=extZ*1e-6

  let nx=1,ny=1,nz=1,bins=1
  let invX=0,invY=0,invZ=0,cellX=0,cellY=0,cellZ=0
  let offsets!:Uint32Array,totalRefs=0,overflowCount=0,bytes=0

  while(true){
    nx=extX>0?n:1; ny=extY>0?n:1; nz=extZ>0?n:1
    bins=nx*ny*nz
    invX=extX>0?nx/extX:0; invY=extY>0?ny/extY:0; invZ=extZ>0?nz/extZ:0
    cellX=extX>0?extX/nx:0; cellY=extY>0?extY/ny:0; cellZ=extZ>0?extZ/nz:0
    offsets=new Uint32Array(bins+1)
    totalRefs=0; overflowCount=0
    for(let f=0;f<count;f++){
      const o=3*f,a=3*indices[o],b=3*indices[o+1],c=3*indices[o+2]
      const ax=positions[a],bx=positions[b],cx=positions[c]
      const ay=positions[a+1],by=positions[b+1],cy=positions[c+1]
      const az=positions[a+2],bz=positions[b+2],cz=positions[c+2]
      const minX=ax<bx?(ax<cx?ax:cx):(bx<cx?bx:cx)
      const maxX=ax>bx?(ax>cx?ax:cx):(bx>cx?bx:cx)
      const minY=ay<by?(ay<cy?ay:cy):(by<cy?by:cy)
      const maxY=ay>by?(ay>cy?ay:cy):(by>cy?by:cy)
      const minZ=az<bz?(az<cz?az:cz):(bz<cz?bz:cz)
      const maxZ=az>bz?(az>cz?az:cz):(bz>cz?bz:cz)
      let ix0=0,ix1=0,iy0=0,iy1=0,iz0=0,iz1=0
      if(nx>1){
        ix0=Math.floor((minX-lowX-epsX)*invX); if(ix0<0)ix0=0; else if(ix0>=nx)ix0=nx-1
        ix1=Math.floor((maxX-lowX+epsX)*invX); if(ix1<0)ix1=0; else if(ix1>=nx)ix1=nx-1
      }
      if(ny>1){
        iy0=Math.floor((minY-lowY-epsY)*invY); if(iy0<0)iy0=0; else if(iy0>=ny)iy0=ny-1
        iy1=Math.floor((maxY-lowY+epsY)*invY); if(iy1<0)iy1=0; else if(iy1>=ny)iy1=ny-1
      }
      if(nz>1){
        iz0=Math.floor((minZ-lowZ-epsZ)*invZ); if(iz0<0)iz0=0; else if(iz0>=nz)iz0=nz-1
        iz1=Math.floor((maxZ-lowZ+epsZ)*invZ); if(iz1<0)iz1=0; else if(iz1>=nz)iz1=nz-1
      }
      const span=(ix1-ix0+1)*(iy1-iy0+1)*(iz1-iz0+1)
      if(span<=MAX_CELL_SPAN){
        totalRefs+=span
        for(let ix=ix0;ix<=ix1;ix++){
          const bxOff=ix*ny
          for(let iy=iy0;iy<=iy1;iy++){
            const byOff=(bxOff+iy)*nz
            for(let iz=iz0;iz<=iz1;iz++)offsets[byOff+iz+1]++
          }
        }
      }else overflowCount++
    }
    bytes=4*(totalRefs+overflowCount+bins+1)
    if(bytes<=MAX_BYTES)break
    if(n===1)throw Error('拾取索引超出内存上限')
    n=Math.max(1,n>>1)
  }

  for(let i=1;i<=bins;i++)offsets[i]+=offsets[i-1]
  const cursor=offsets.slice(0,bins)
  const faces=new Uint32Array(totalRefs)
  const overflow=new Uint32Array(overflowCount)
  let ov=0
  for(let f=0;f<count;f++){
    const o=3*f,a=3*indices[o],b=3*indices[o+1],c=3*indices[o+2]
    const ax=positions[a],bx=positions[b],cx=positions[c]
    const ay=positions[a+1],by=positions[b+1],cy=positions[c+1]
    const az=positions[a+2],bz=positions[b+2],cz=positions[c+2]
    const minX=ax<bx?(ax<cx?ax:cx):(bx<cx?bx:cx)
    const maxX=ax>bx?(ax>cx?ax:cx):(bx>cx?bx:cx)
    const minY=ay<by?(ay<cy?ay:cy):(by<cy?by:cy)
    const maxY=ay>by?(ay>cy?ay:cy):(by>cy?by:cy)
    const minZ=az<bz?(az<cz?az:cz):(bz<cz?bz:cz)
    const maxZ=az>bz?(az>cz?az:cz):(bz>cz?bz:cz)
    let ix0=0,ix1=0,iy0=0,iy1=0,iz0=0,iz1=0
    if(nx>1){
      ix0=Math.floor((minX-lowX-epsX)*invX); if(ix0<0)ix0=0; else if(ix0>=nx)ix0=nx-1
      ix1=Math.floor((maxX-lowX+epsX)*invX); if(ix1<0)ix1=0; else if(ix1>=nx)ix1=nx-1
    }
    if(ny>1){
      iy0=Math.floor((minY-lowY-epsY)*invY); if(iy0<0)iy0=0; else if(iy0>=ny)iy0=ny-1
      iy1=Math.floor((maxY-lowY+epsY)*invY); if(iy1<0)iy1=0; else if(iy1>=ny)iy1=ny-1
    }
    if(nz>1){
      iz0=Math.floor((minZ-lowZ-epsZ)*invZ); if(iz0<0)iz0=0; else if(iz0>=nz)iz0=nz-1
      iz1=Math.floor((maxZ-lowZ+epsZ)*invZ); if(iz1<0)iz1=0; else if(iz1>=nz)iz1=nz-1
    }
    if((ix1-ix0+1)*(iy1-iy0+1)*(iz1-iz0+1)<=MAX_CELL_SPAN){
      for(let ix=ix0;ix<=ix1;ix++){
        const bxOff=ix*ny
        for(let iy=iy0;iy<=iy1;iy++){
          const byOff=(bxOff+iy)*nz
          for(let iz=iz0;iz<=iz1;iz++){
            const id=byOff+iz
            faces[cursor[id]++]=f
          }
        }
      }
    }else overflow[ov++]=f
  }

  const padX=extX*1e-5+1e-6,padY=extY*1e-5+1e-6,padZ=extZ*1e-5+1e-6
  function intersect({origin,direction,matrix,clip}:PickRay){
    const world=new Matrix4().fromArray(matrix),local=world.clone().invert()
    const start=new Vector3().fromArray(origin)
    const ray=new Ray(start.clone(),new Vector3().fromArray(direction)).applyMatrix4(local)
    const ox=ray.origin.x,oy=ray.origin.y,oz=ray.origin.z
    const vx=ray.direction.x,vy=ray.direction.y,vz=ray.direction.z
    if(!Number.isFinite(ox+oy+oz+vx+vy+vz)||(vx===0&&vy===0&&vz===0))return undefined

    // Clip the ray to the padded mesh bounding box before starting DDA.
    let tEnter=0,tLeave=Infinity
    if(vx===0){
      if(ox<lowX-padX||ox>highX+padX)return undefined
    }else{
      const l=(lowX-padX-ox)/vx,h=(highX+padX-ox)/vx
      tEnter=Math.max(tEnter,Math.min(l,h)); tLeave=Math.min(tLeave,Math.max(l,h))
      if(tLeave<tEnter)return undefined
    }
    if(vy===0){
      if(oy<lowY-padY||oy>highY+padY)return undefined
    }else{
      const l=(lowY-padY-oy)/vy,h=(highY+padY-oy)/vy
      tEnter=Math.max(tEnter,Math.min(l,h)); tLeave=Math.min(tLeave,Math.max(l,h))
      if(tLeave<tEnter)return undefined
    }
    if(vz===0){
      if(oz<lowZ-padZ||oz>highZ+padZ)return undefined
    }else{
      const l=(lowZ-padZ-oz)/vz,h=(highZ+padZ-oz)/vz
      tEnter=Math.max(tEnter,Math.min(l,h)); tLeave=Math.min(tLeave,Math.max(l,h))
      if(tLeave<tEnter)return undefined
    }

    const a=new Vector3(),b=new Vector3(),c=new Vector3(),point=new Vector3(),p=new Vector3(),weights=new Vector3()
    const c0=clip[0],c1=clip[1],c2=clip[2],c3=clip[3]
    let best:PickResult|undefined,bestT=Infinity

    function testFace(face:number){
      const offset=3*face
      a.fromArray(positions,3*indices[offset])
      b.fromArray(positions,3*indices[offset+1])
      c.fromArray(positions,3*indices[offset+2])
      if(!ray.intersectTriangle(a,b,c,false,point))return
      p.copy(point).applyMatrix4(world)
      const distance=start.distanceTo(p)
      if(best&&(distance>best.distance||distance===best.distance&&face>=best.face))return
      const result=p.toArray()
      p.applyMatrix4(local)
      if(Math.fround(p.x*c0+p.y*c1+p.z*c2)+c3<0)return
      Triangle.getBarycoord(point,a,b,c,weights)
      best={distance,point:result,face,weights:weights.toArray()}
      bestT=point.distanceTo(ray.origin)
    }

    for(let i=0;i<overflowCount;i++)testFace(overflow[i])

    const px=ox+tEnter*vx,py=oy+tEnter*vy,pz=oz+tEnter*vz
    let ix=0,iy=0,iz=0
    if(nx>1){ix=Math.floor((px-lowX)*invX); if(ix<0)ix=0; else if(ix>=nx)ix=nx-1}
    if(ny>1){iy=Math.floor((py-lowY)*invY); if(iy<0)iy=0; else if(iy>=ny)iy=ny-1}
    if(nz>1){iz=Math.floor((pz-lowZ)*invZ); if(iz<0)iz=0; else if(iz>=nz)iz=nz-1}

    // Step only across internal grid planes (1..n-1); outer exit stays bounded by exact tLeave.
    const nextT=(plane:number,o:number,v:number)=>{
      const t=(plane-o)/v
      return t===-Infinity?tEnter:t
    }
    const stepX=nx>1?(vx>0?1:vx<0?-1:0):0
    let tMaxX=stepX>0?(ix<nx-1?nextT(lowX+(ix+1)*cellX,ox,vx):Infinity):stepX<0?(ix>0?nextT(lowX+ix*cellX,ox,vx):Infinity):Infinity

    const stepY=ny>1?(vy>0?1:vy<0?-1:0):0
    let tMaxY=stepY>0?(iy<ny-1?nextT(lowY+(iy+1)*cellY,oy,vy):Infinity):stepY<0?(iy>0?nextT(lowY+iy*cellY,oy,vy):Infinity):Infinity

    const stepZ=nz>1?(vz>0?1:vz<0?-1:0):0
    let tMaxZ=stepZ>0?(iz<nz-1?nextT(lowZ+(iz+1)*cellZ,oz,vz):Infinity):stepZ<0?(iz>0?nextT(lowZ+iz*cellZ,oz,vz):Infinity):Infinity

    // Step across grid cells along the ray in non-decreasing t order (Amanatides-Woo 3D DDA).
    while(true){
      const id=(ix*ny+iy)*nz+iz
      for(let j=offsets[id],end=offsets[id+1];j<end;j++)testFace(faces[j])
      const stop=best?Math.min(tLeave,bestT*(1+1e-5)+1e-6):tLeave
      if(tMaxX<=tMaxY&&tMaxX<=tMaxZ){
        if(!Number.isFinite(tMaxX)||tMaxX>stop)break
        ix+=stepX
        tMaxX=stepX>0?(ix<nx-1?nextT(lowX+(ix+1)*cellX,ox,vx):Infinity):(ix>0?nextT(lowX+ix*cellX,ox,vx):Infinity)
      }else if(tMaxY<=tMaxZ){
        if(!Number.isFinite(tMaxY)||tMaxY>stop)break
        iy+=stepY
        tMaxY=stepY>0?(iy<ny-1?nextT(lowY+(iy+1)*cellY,oy,vy):Infinity):(iy>0?nextT(lowY+iy*cellY,oy,vy):Infinity)
      }else{
        if(!Number.isFinite(tMaxZ)||tMaxZ>stop)break
        iz+=stepZ
        tMaxZ=stepZ>0?(iz<nz-1?nextT(lowZ+(iz+1)*cellZ,oz,vz):Infinity):(iz>0?nextT(lowZ+iz*cellZ,oz,vz):Infinity)
      }
    }
    return best
  }
  return {intersect,bytes}
}
