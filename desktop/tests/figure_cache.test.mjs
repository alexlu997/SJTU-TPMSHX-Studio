import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false,ws:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
globalThis.window??={addEventListener(){}}
const {FigureCache,Lease}=await server.ssrLoadModule('/frontend/report/figureCache.ts')
const {initialView,mixedDimensions}=await server.ssrLoadModule('/frontend/viewSpec.ts')
const tick=()=>new Promise(r=>setImmediate(r))

test('A cancelled decode retains its bytes but cannot update a new image',async()=>{
  const c=new FigureCache(),seen=[]
  let resolve
  const first=c.reserve(4000,2000,async live=>{
    await new Promise(ok=>{resolve=ok})
    if(live())seen.push('late')
  },()=>seen.push('closed'))
  const second=c.reserve(1400,600,async()=>seen.push('new'),()=>seen.push('done'))
  first()
  assert.equal(c.bytes,32000000)
  assert.equal(c.size,1)
  assert.deepEqual(seen,[])
  resolve()
  await tick()
  assert.deepEqual(seen,['closed','new'])
  assert.equal(c.peakBytes,32000000)
  second()
  assert.equal(c.bytes,0)
  for(const w of [-1,0,NaN,4097])assert.throws(()=>c.reserve(w,60))
  assert.throws(()=>c.reserve(4000,2001))
})
test('50 chapters share three reservations. Errors and queued cancellations release all slots',async()=>{
  const c=new FigureCache(),shown=[]
  const slots=Array.from({length:50},(_,i)=>c.reserve(1300,800,async()=>{
    shown.push(i)
    if(i===0)throw Error('damaged')
  },()=>{}))
  slots[3]()
  await tick()
  assert.deepEqual(shown,[0,1,2,4])
  assert.equal(c.peakSlots,3)
  for(const close of slots)close()
  await tick()
  assert.equal(c.size,0)
  assert.equal(c.bytes,0)
})
test('One active viewport. An old owner cannot release a later epoch',()=>{
  const pool=new Lease()
  const a=pool.acquire('report')
  assert.throws(()=>pool.acquire('inspection'))
  a.release()
  const b=pool.acquire('inspection')
  a.release()
  assert.ok(b.epoch>a.epoch&&!a.live()&&b.live())
  b.release()
  assert.ok(pool.acquire('workbench').live())
})
test('Mixed 2D and 3D comparisons default the 3D slot to a middle 2D slice',()=>{
  assert.equal(mixedDimensions([2,3]),true)
  assert.equal(mixedDimensions([3,2]),true)
  assert.equal(mixedDimensions([3,3]),false)
  assert.equal(mixedDimensions([2,2]),false)
  assert.equal(mixedDimensions([3]),false)
  assert.deepEqual(initialView([8,6,3]),{quantity:'temperature',phase:0,mode:1,k:1,camera:'iso',axis:1,fraction:.5})
  assert.deepEqual(initialView([8,6,3],true),{quantity:'temperature',phase:0,mode:3,k:1,camera:'iso',axis:1,fraction:.5})
  assert.deepEqual(initialView([132,31],false),{quantity:'temperature',phase:0,mode:3,k:0,camera:'iso',axis:1,fraction:.5})
})
