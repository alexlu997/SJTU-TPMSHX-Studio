// Test the installed WebView2 through the loopback port of the isolated test profile.
import {createInterface} from 'node:readline'
const port=Number(process.argv[2])
if(!Number.isInteger(port)||port<1||port>65535)throw Error('Missing test port')
const pages=await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()
const print=process.argv[3]==='--offline-print'
const page=print?pages.find(x=>x.type==='page'&&x.url.startsWith('file:///')&&x.url.endsWith('/print-start.html')):pages.find(x=>x.type==='page'&&/^https?:\/\/tauri.localhost\//.test(x.url))
if(!page)throw Error('No local TM1 page')
const endpoint=new URL(page.webSocketDebuggerUrl)
if(!['localhost','127.0.0.1'].includes(endpoint.hostname)||Number(endpoint.port)!==port)throw Error('Unexpected debugger')
const ws=new WebSocket(endpoint)
let id=0
const request=(method,params)=>new Promise((resolve,reject)=>{
  const pending=++id
  const timer=setTimeout(()=>reject(Error(method+' timeout')),30000)
  function receive(e){
    const msg=JSON.parse(e.data)
    if(msg.id!==pending)return
    clearTimeout(timer);ws.removeEventListener('message',receive)
    if(msg.error||msg.result?.exceptionDetails)reject(Error(JSON.stringify(msg.error||msg.result.exceptionDetails)))
    else resolve(msg.result)
  }
  ws.addEventListener('message',receive);ws.send(JSON.stringify({id:pending,method,params}))
})
await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject})
const failures=[]
if(print){
  ws.addEventListener('message',e=>{
    const {method,params:p}=JSON.parse(e.data)
    if(method==='Network.requestWillBeSent'&&!/^(file|data):/.test(p.request.url))failures.push('external request')
    if(method==='Runtime.exceptionThrown'||(method==='Runtime.consoleAPICalled'&&p.type==='error')||
      (method==='Log.entryAdded'&&p.entry.level==='error'))failures.push(method)
  })
  for(const domain of ['Page','Runtime','Log','Network'])await request(domain+'.enable',{})
  await request('Network.emulateNetworkConditions',{offline:true,latency:0,downloadThroughput:0,uploadThroughput:0})
}
console.log(JSON.stringify({page:page.url}))
for await(const line of createInterface({input:process.stdin})){
  try{
    const msg=JSON.parse(line)
    if(print&&msg.method==='audit'){console.log(JSON.stringify({data:failures}));continue}
    const data=typeof msg==='string'?(await request('Runtime.evaluate',{expression:msg,returnByValue:true,awaitPromise:true})).result.value:await request(msg.method,msg.params)
    console.log(JSON.stringify({data}))
  }catch(error){console.log(JSON.stringify({error:String(error)}))}
}
ws.close()
