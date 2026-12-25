import {fileURLToPath} from 'node:url'
import {after,test} from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'vite'
const root=fileURLToPath(new URL('../',import.meta.url))
const server=await createServer({root,configFile:false,server:{middlewareMode:true,watch:null,hmr:false},optimizeDeps:{noDiscovery:true}})
after(()=>server.close())
const {FigureCache,Lease}=await server.ssrLoadModule('/frontend/report/figureCache.ts')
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
