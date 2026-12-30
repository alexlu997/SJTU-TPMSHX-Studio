// Run with Node after pnpm run build. Recycle the printed profile after Chrome exits.
import {spawn} from 'node:child_process'
import {readFile,writeFile,mkdir,mkdtemp} from 'node:fs/promises'
import {createServer} from 'node:http'
import {fileURLToPath} from 'node:url'
import {setTimeout as delay} from 'node:timers/promises'
import {resolve,extname} from 'node:path'
import assert from 'node:assert/strict'
import {fixtures,notebookIpc} from './mock.mjs'
import examples from './examples.json' with {type:'json'}

const desktop=fileURLToPath(new URL('../../../',import.meta.url))
const evidence=resolve(desktop,'../.cache/p2b/views')
await mkdir(evidence,{recursive:true})
const profile=await mkdtemp(resolve(desktop,'../.cache/p2b/chrome-'))
console.log('profile',profile)
const web=createServer(async(req,res)=>{
  const path=req.url==='/'?'index.html':req.url.slice(1)
  if(!/^(index\.html|assets\/[-a-zA-Z0-9_.]+)$/.test(path)){res.writeHead(404);res.end();return}
  try{
    const data=await readFile(resolve(desktop,'dist',path))
    res.writeHead(200,{'Content-Type':{'.js':'application/javascript','.css':'text/css','.html':'text/html','.svg':'image/svg+xml'}[extname(path)]})
    res.end(data)
  }catch{res.writeHead(404);res.end()}
})
await new Promise(done=>web.listen(0,'127.0.0.1',done))
const url='http://127.0.0.1:'+web.address().port+'/'
const child=spawn(process.env.CHROME_PATH??'C:/Program Files/Google/Chrome/Application/chrome.exe',[
  '--headless=new','--enable-unsafe-swiftshader','--disable-background-networking','--disable-default-apps','--disable-sync','--disable-component-update',
  '--disable-extensions','--no-first-run','--no-default-browser-check','--no-proxy-server','--disable-breakpad',
  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0',
  '--user-data-dir='+profile,'about:blank'],{windowsHide:true,stdio:'ignore'})
const closed=new Promise(done=>child.on('exit',done))
const errors=[],checks=[]
let ws,send
try{
  let port
  for(let i=0;!port&&i<100;i++){
    await delay(100)
    try{port=(await readFile(resolve(profile,'DevToolsActivePort'),'utf8')).split('\n')[0].trim()}catch{}
  }
  assert.ok(port,'Chrome did not start')
  const pages=await (await fetch('http://127.0.0.1:'+port+'/json/list')).json()
  ws=new WebSocket(pages.find(p=>p.type==='page').webSocketDebuggerUrl)
  await new Promise((ok,no)=>{ws.onopen=ok;ws.onerror=no})
  const pending=new Map()
  let next=0
  ws.onmessage=({data})=>{
    const frame=JSON.parse(data)
    if(frame.method==='Runtime.exceptionThrown')errors.push(frame.params.exceptionDetails.exception?.description??frame.params.exceptionDetails.text)
    if(frame.method==='Runtime.consoleAPICalled'&&frame.params.type==='error')errors.push(frame.params.args.map(a=>a.description??a.value).join(' '))
    pending.get(frame.id)?.(frame);pending.delete(frame.id)
  }
  send=(method,params={})=>new Promise((ok,no)=>{
    const id=++next
    pending.set(id,f=>f.error?no(Error(f.error.message)):ok(f.result))
    ws.send(JSON.stringify({id,method,params}))
  })
  const evaluate=async expression=>{
    const {result,exceptionDetails}=await send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true})
    if(exceptionDetails)throw Error(result.description??exceptionDetails.text)
    return result.value
  }
  await send('Page.enable');await send('Runtime.enable')
  const journal=(await readFile(resolve(desktop,'tests/fixtures/harness_v2/mixed.jsonl'),'utf8'))
    .trimEnd().split('\n').map(line=>JSON.parse(line).event)
  await send('Page.addScriptToEvaluateOnNewDocument',{source:'('+install.toString()+')('+JSON.stringify(fixtures())+','+notebookIpc.toString()+','+JSON.stringify(journal)+')'})
  const until=async expression=>{
    for(let i=0;i<80;i++){
      if(await evaluate('Boolean('+expression+')'))return
      await delay(70)
    }
    throw Error('Waiting for '+expression+' · '+await evaluate('document.body.innerText.slice(-650)'))
  }
  const click=async (name,scope='document')=>{
    const query='button('+JSON.stringify(name)+','+scope+')'
    await until(query+' && !'+query+'.disabled')
    await evaluate(query+'.focus();'+query+'.click();true')
    await delay(100)
  }
  const shot=async (name,check=true)=>{
    await delay(120)
    await evaluate("Promise.allSettled(document.getAnimations().filter(a=>a.animationName==='st-slide').map(a=>a.finished)).then(()=>true)")
    const dimensions=await evaluate('measure()')
    console.log(name,JSON.stringify(dimensions.geometry),dimensions.problems)
    const {data}=await send('Page.captureScreenshot',{format:'png'})
    await writeFile(resolve(evidence,name+'.png'),Buffer.from(data,'base64'))
    checks.push({name,...dimensions})
    if(check)assert.deepEqual(dimensions.problems,[])
  }
  for(const [width,height] of process.argv.includes('--notebook-only')?[]:[[940,610],[1300,760]]){
    const entry=width===940?'导出 nTop 逆向包':'导出与 nTop 建模'
    await send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false})
    await send('Page.navigate',{url:'about:blank'})
    await send('Page.navigate',{url:url+(width===940?'#legacy':'')})
    await delay(400)
    await until("typeof button==='function' && button('选型与优化') && window.calls.some(c=>c.name==='study')")
    await shot(width+'-report')
    await until("visible('[data-prompt]')")
    await evaluate("inputValue(visible('[data-prompt]'),'保留研究前的报告草稿');true")
    await click('选型与优化')
    await until("visible('.st-plot svg')")
    await shot(width+'-pareto')
    await click('快速选型')
    assert.equal(await evaluate("calls.some(c=>c.name==='preview')"),false)
    await click('带入工作台')
    await until("visible('[name=T_in_hot_K]')?.value==='420'")
    const cold=await evaluate("calls.filter(c=>c.name==='preview'||c.args?.request?.task?.kind==='seed').map(c=>[c.name,c.args.revision??c.args.request.task.base.revision])")
    assert.deepEqual(cold,[['preview',cold[0][1]],['study',cold[0][1]]])
    await shot(width+'-cold-seed')
    await click('多目标优化')
    await evaluate("visible('[data-point=\"2\"]').dispatchEvent(new MouseEvent('click',{bubbles:true}));true")
    await until("visible('.st-overlap')")
    assert.equal(await evaluate("document.querySelectorAll('.st-overlap>button').length"),2)
    await shot(width+'-overlap')
    await click('关闭')
    await click('取整精网格')
    await until("!visible('[data-point=\"4\"]')")
    await evaluate("visible('[data-point]').dispatchEvent(new MouseEvent('click',{bubbles:true}));true")
    await until("visible('.st-detail select')")
    assert.equal(await evaluate("!!visible('.st-detail [data-export-ntop]')"),false)
    await evaluate("visible('[aria-label=关闭候选详情]').click();true")
    await click('原始粗网格')
    await evaluate("visible('[data-point]')?.focus();true")
    await send('Input.dispatchKeyEvent',{type:'keyDown',key:'ArrowRight',code:'ArrowRight'})
    await until("document.activeElement.dataset.point==='2'")
    await shot(width+'-hover')
    await send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter'})
    await until("visible('.st-detail [data-export-ntop]')")
    await shot(width+'-candidate')
    await click(entry)
    await until("button('选择文件夹并保存')")
    assert.equal(await evaluate("button('选择文件夹并保存').disabled"),true)
    await click('检查几何并预览')
    await until("visible('[data-testid=confirm-warnings]')")
    assert.equal(await evaluate("!!visible('[data-testid=ntop-build-mode]')"),width!==940)
    const confirm=()=>evaluate("visible('[data-testid=confirm-warnings]').click();true")
    await until("button('选择文件夹并保存')")
    assert.equal(await evaluate("button('选择文件夹并保存').disabled"),true)
    assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('[aria-label=全部几何警告] li'),e=>e.textContent)"),fixtures().phase.warnings_zh)
    await confirm()
    await until("!button('选择文件夹并保存').disabled")
    await shot(width+'-ntop')
    const footer=await evaluate("visible('.st-actions').getBoundingClientRect().bottom")
    await evaluate("visible('.st-export .st-scroll').scrollTop=10000")
    await shot(width+'-ntop-checklist')
    assert.equal(await evaluate("visible('.st-actions').getBoundingClientRect().bottom"),footer)
    await evaluate("visible('.st-export .st-scroll').scrollTop=0")
    await evaluate("inputValue(visible('.st-sampling input'),'999999');true")
    await until("button('选择文件夹并保存').disabled")
    await evaluate("inputValue(visible('.st-sampling input'),'31');true")
    await click('检查几何并预览')
    await click('取消预览')
    await until("button('检查几何并预览')&&!button('检查几何并预览').disabled")
    assert.equal(await evaluate("!!visible('[data-testid=geometry-quality]')"),false)
    await evaluate("inputValue(visible('.st-sampling input'),'32');visible('[name=include_implicit]').click();true")
    await evaluate("for(const e of Array.from(document.querySelectorAll('.st-sampling input')).slice(-3))inputValue(e,'3')")
    await click('检查几何并预览')
    await until("document.body.innerText.includes('请取消勾选隐式场后重新预览')")
    assert.equal(await evaluate("button('选择文件夹并保存').disabled && visible('[name=include_implicit]').checked"),true)
    await shot(width+'-blocked')
    await evaluate("visible('[name=include_implicit]').click()")
    await click('检查几何并预览')
    await until("visible('[data-testid=confirm-warnings]')")
    assert.equal(await evaluate("button('选择文件夹并保存').disabled && !visible('[data-testid=confirm-warnings]').checked"),true)
    await confirm()
    await until("!button('选择文件夹并保存').disabled")
    assert.deepEqual(await evaluate('previews'),[20,31,32,32])
    await click('选择文件夹并保存')
    await until("document.body.innerText.includes('已取消选择')")
    await click('选择文件夹并保存')
    await until("button('打开所在文件夹')")
    assert.deepEqual(await evaluate("calls.filter(c=>c.name==='ntop_save').map(c=>c.args.request.confirmed_warning_sha256)"),
      [fixtures().phase.warning_sha256,fixtures().phase.warning_sha256])
    await shot(width+'-receipt')
    await click('打开所在文件夹');await click('完成')
    assert.equal(await evaluate("document.activeElement.innerText"),entry)
    await click('发送到报告')
    await until("visible('[data-study-chip]')")
    assert.equal(await evaluate("visible('[data-prompt]').value"),'保留研究前的报告草稿')
    assert.equal(await evaluate("calls.some(c=>c.name==='report_send')"),false)
    await shot(width+'-candidate-chip')
    await click('选型与优化')
    await until("button('载入到工作台')")
    await evaluate('window.holdLoad=true')
    await click('载入到工作台')
    await until('window.releaseLoad')
    await evaluate("visible('[aria-label=关闭候选详情]').click();true")
    await click('报告')
    await evaluate('releaseLoad()')
    await until("!visible('.st-global')")
    assert.equal(await evaluate("button('报告').getAttribute('aria-pressed')"),'true')
    assert.equal(await evaluate("calls.some(c=>c.name==='apply_preview')"),false)
    await click('选型与优化')
    await evaluate("visible('[data-point]').dispatchEvent(new MouseEvent('click',{bubbles:true}));true")
    await click('载入到工作台')
    await until("button('退出并恢复草稿')")
    await shot(width+'-locked')
    await click('发送到报告')
    await until("visible('[data-study-chip]')&&calls.filter(c=>c.name==='report_study_resolve').length===2")
    assert.equal(await evaluate("visible('[data-prompt]').value"),'保留研究前的报告草稿')
    assert.equal(await evaluate("calls.some(c=>c.name==='report_study_resolve'&&JSON.stringify(c.args).includes('study_token'))"),false)
    await click('工作台')
    await until("button('退出并恢复草稿')")
    await click('查看三维晶格')
    await until('window.releaseMesh')
    await click('关闭三维晶格')
    await evaluate("releaseMesh()")
    await until("calls.some(c=>c.name==='mesh_bytes'&&c.args.discard===true)")
    await click('查看三维晶格')
    await until("visible('.scene[data-ready=true]')")
    assert.equal(await evaluate("visible('.scene').dataset.field"),'')
    const request=await evaluate("calls.find(c=>c.name==='describe_mesh').args")
    assert.equal(request.request.source,'study')
    assert.equal(request.generation,4)
    assert.equal(request.request.study_token,fixtures().load.study_token)
    assert.equal(request.request.config_sha256,fixtures().load.source.config_sha256)
    assert.equal(Object.hasOwn(request.request,'field'),false)
    assert.equal(request.viewId,'study')
    if(width===1300){
      const id=await evaluate("visible('.scene').dataset.geometry")
      const before=await evaluate('tm1GPU()')
      const count=await evaluate("calls.filter(c=>c.name==='describe_mesh').length")
      for(const [name,field] of [['温度','Ts'],['压力','P_report_A'],['速度','vmag_A'],['几何',''],['温度','Ta']]){
        await click(name,"visible('[aria-label=晶格着色]')")
        await until("visible('.scene[data-ready=true]')?.dataset.field==="+JSON.stringify(field))
        assert.equal(await evaluate("visible('.scene').dataset.geometry"),id)
      }
      assert.equal(await evaluate("calls.filter(c=>c.name==='describe_mesh').length"),count)
      assert.equal(await evaluate("calls.filter(c=>c.name==='describe_study_field').length"),1)
      assert.equal(await evaluate("calls.filter(c=>c.name==='describe_study_group').length"),2)
      assert.equal(await evaluate("calls.filter(c=>c.name.startsWith('describe_study')).every(c=>c.args.viewId==='study'&&c.args.generation===4)"),true)
      await until("visible('[data-qc=worst] circle')")
      await evaluate("visible('.surface canvas').scrollIntoView({block:'center'})")
      const hit=await evaluate("(()=>{const r=visible('[data-qc=worst] circle').getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()")
      for(const type of ['mousePressed','mouseReleased'])await send('Input.dispatchMouseEvent',{type,...hit,button:'left',clickCount:1})
      await until("visible('[data-testid=study-probe]')?.innerText.includes('所在胞心')")
      await click('清除探针')
      await evaluate("visible('[data-locate=worst]').click()")
      await until("visible('.clip-controls output')?.textContent==='45 mm'")
      await click('Y',"visible('.clip-controls')")
      await until("!visible('[data-qc=worst] circle')")
      await evaluate("visible('[data-locate=worst]').click()")
      await until("visible('.clip-controls output')?.textContent==='45 mm' && visible('[data-qc=worst] circle')")
      await shot('study-thermal-qc')
      await click('剖切')
      await evaluate("visible('[data-testid=paraview] summary').click()")
      await click('另存为 .vtr')
      await until("document.body.innerText.includes('已保存 study.vtr')")
      const saved=await evaluate("calls.find(c=>c.name==='export_paraview').args")
      assert.equal(saved.source.kind,'study')
      assert.equal(saved.options.compression,'none')
      assert.equal(saved.source.expected_result_id,fixtures().load.result_id)
      assert.equal(Object.hasOwn(saved,'path'),false)
      assert.equal(await evaluate("tm1GPU().geometries"),before.geometries)
      assert.equal(await evaluate("tm1GPU().textures"),before.textures+1)
    }
    await click('流体 A')
    await until("visible('.scene[data-ready=true][data-phase=A]')")
    await click('剖切')
    await until("visible('.clip-controls')")
    await shot(width+'-lattice')
    if(width===1300){
      await click('关闭三维晶格')
      await until("tm1GPU().geometries===0 && tm1GPU().textures===0")
    }
    await click('退出并恢复草稿')
    await until("visible('.project')")
    await shot(width+'-workbench')
    if(width===940)await click('检查器')
    await until("visible('.counts input') && !visible('.counts input').disabled")
    await evaluate("inputValue(visible('.counts input'),'27')")
    if(width===940)await evaluate("visible('[aria-label=收起面板]').click()")
    await delay(380)
    await click('选型与优化')
    if(await evaluate("!!visible('.st-detail')"))await evaluate("visible('[aria-label=关闭候选详情]').click();true")
    await click('研究记录');await shot(width+'-history')
    await evaluate("visible('.st-modal-head button').click();true")
    await click('快速选型')
    await click('带入工作台')
    await until("visible('[name=T_in_hot_K]')?.value==='420'")
    await evaluate("for(const name of ['Q_W','dp_hot','dp_cold'])inputValue(visible('[name='+name+']'),'5')")
    await shot(width+'-quick')
    await click('开始选型')
    await until("visible('.st-bar button.stop-action')")
    await shot(width+'-running')
    await click('报告')
    await until("visible('.st-global')")
    await shot(width+'-global')
    await click('返回任务')
    await click('停止')
    await until("!visible('.st-bar button.stop-action')")
    assert.match(await evaluate("visible('.st-bar strong').innerText"),/已取消/)
    await click('多目标优化')
    await click('带入工作台基准')
    await until("visible('[name=topology]')")
    await shot(width+'-optimization')
    assert.equal(await evaluate("calls.some(c=>['simulate','describe','report_send'].includes(c.name))"),false)
    assert.equal(await evaluate("calls.filter(c=>c.name==='ntop_reveal').length"),1)
    assert.equal(await evaluate("calls.find(c=>c.args?.request?.task?.kind==='quick').args.request.task.based_on_sha256"),'d'.repeat(64))
    await evaluate("window.editable=true;visible('[data-point]').dispatchEvent(new MouseEvent('click',{bubbles:true}));true")
    await click('载入到工作台')
    await until("button('替换草稿')")
    await shot(width+'-dirty')
    await click('取消')
    await click('载入到工作台')
    await click('替换草稿')
    await until("visible('.project')?.innerText.includes('已核验构型')")
    assert.equal(await evaluate("calls.some(c=>c.name==='simulate')"),false)
    if(width===940)await evaluate("visible('.history-trigger').click()")
    await until("visible('[data-run=\"1\"]')")
    await evaluate("visible('[data-run=\"1\"]').click()")
    await until("visible('.result-view canvas')")
    await shot(width+'-selected-run')
    if(width===940)await click('检查器')
    await until("visible('[data-export-ntop]')&&!visible('[data-export-ntop]').disabled")
    assert.equal(await evaluate("visible('[data-export-ntop]').textContent"),width===940?'导出 nTop 逆向包':'导出与 nTop 建模')
    await evaluate("visible('[data-export-ntop]').click()")
    await until("visible('.st-sampling input:nth-last-child(1)')")
    await shot(width+'-2d-depth')
    await evaluate("inputValue(visible('[name=extrusion_depth_mm]'),'30')")
    await click('检查几何并预览')
    await until("!button('选择文件夹并保存').disabled")
    assert.deepEqual(await evaluate("calls.filter(c=>c.args?.request?.task?.kind==='preview').at(-1).args.request.task.source"),fixtures().preview.stamp.source)
    await evaluate("visible('[name=include_implicit]').click()")
    await evaluate("for(const e of Array.from(document.querySelectorAll('.st-sampling input')).slice(-3))inputValue(e,'97')")
    assert.equal(await evaluate("button('选择文件夹并保存').disabled"),true)
    await click('检查几何并预览')
    await until("!button('选择文件夹并保存').disabled")
    assert.equal(await evaluate("!!visible('[data-testid=confirm-warnings]')"),false)
    await evaluate('window.unknownSave='+(width!==940))
    await click('选择文件夹并保存')
    const last=await evaluate("calls.filter(c=>c.name==='ntop_save').at(-1).args.request")
    assert.equal(Object.hasOwn(last,'confirmed_warning_sha256'),false)
    if(width===940){
      await until("document.body.innerText.includes('已发布 15 个文件')")
      assert.equal(await evaluate("visible('.st-export').innerText.includes('tpms_implicit.csv')"),true)
      await shot(width+'-receipt-15')
      await click('完成')
    }else{
      await until("document.body.innerText.includes('切勿重复发布')")
      assert.equal(await evaluate("document.body.innerText.includes('"+last.request_id+"') && button('选择文件夹并保存').disabled && button('检查几何并预览').disabled"),true)
      assert.equal(await evaluate("calls.filter(c=>c.name==='ntop_save').length"),3)
      await shot(width+'-publish-unknown')
      await click('关闭')
    }
    if(width===940)await evaluate("visible('[aria-label=收起面板]').click()")
    await click('选型与优化')
    if(await evaluate("!!visible('.st-detail')"))await evaluate("visible('[aria-label=关闭候选详情]').click();true")
    await click('快速选型')
    assert.equal(await evaluate("visible('[name=Q_W]').value"),'5')
    await send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',modifiers:2})
    await click('工作台')
    await until("visible('.result-view canvas')")
    assert.equal(await evaluate("calls.filter(c=>c.name==='describe').length"),1)
    assert.equal(await evaluate("calls.filter(c=>c.name==='simulate').length"),0)
    await evaluate("window.nextQuick=true")
    await click('选型与优化')
    await click('开始选型')
    await until("document.body.innerText.includes('工作台已变更')")
    assert.equal(await evaluate("calls.filter(c=>c.args?.request?.task?.kind==='quick').length"),1)
    await click('解除工作台关联')
    await click('开始选型')
    await until("visible('.st-results tbody tr')")
    await shot(width+'-ranking')
    await evaluate("visible('.st-results tbody tr:nth-child(2) button').click()")
    await until("button('直接 3D 复核（选中行）')")
    await shot(width+'-screening')
    await click('直接 3D 复核（选中行）')
    await until("calls.some(c=>c.args?.request?.task?.kind==='quick_verify')")
    assert.equal(await evaluate("calls.find(c=>c.args?.request?.task?.kind==='quick_verify').args.request.task.key.index"),2)
    await until("!visible('.st-detail')")
    await click('工作台')
    await evaluate('startActive()')
    await click('选型与优化')
    await until("button('暂停')")
    await click('返回任务')
    await shot(width+'-recovered')
    await click('暂停')
    await until("button('继续优化')")
    await shot(width+'-paused')
    await click('继续优化')
    await until("calls.some(c=>c.args?.request?.task?.kind==='resume')")
    assert.deepEqual(await evaluate("calls.find(c=>c.args?.request?.task?.kind==='resume').args.request.task.ref"),fixtures().view.ref)
  }
  const launch=async hash=>{
    await send('Emulation.setDeviceMetricsOverride',{width:940,height:660,deviceScaleFactor:1,mobile:false})
    await send('Page.navigate',{url:'about:blank'})
    await send('Page.navigate',{url:url+hash})
    await delay(350)
    await until("typeof button==='function'&&button('选型与优化')&&calls.some(c=>c.name==='study')")
  }
  if(!process.argv.includes('--notebook-only')){
    await launch('#report-v5')
    await send('Emulation.setDeviceMetricsOverride',{width:1400,height:850,deviceScaleFactor:1,mobile:false})
    const selectReport=async i=>{
      const query='visible(\'[data-thread="\'+reports['+i+'].id+\'"] .rp-select\')'
      await until(query+'&&!'+query+'.disabled')
      await evaluate(query+'.click();true')
    }
    await selectReport(0)
    await until("visible('[data-prompt]')&&visible('[data-thread] .rp-select')&&!visible('[data-prompt]').disabled")
    await click('选型与优化')
    await until("visible('[data-point]')")
    await evaluate("visible('[data-point]').dispatchEvent(new MouseEvent('click',{bubbles:true}));true")
    await click('发送到报告')
    await until("visible('[data-study-chip]')")
    await evaluate("inputValue(visible('[data-prompt]'),'离线预览 pick1，采样=2×2×2，最小壁厚=1 mm');true")
    await until("visible('[data-send]')&&!visible('[data-send]').disabled")
    await evaluate("visible('[data-send]').click();true")
    await until('window.finishTurn')
    assert.equal(await evaluate("calls.find(c=>c.name==='report_send').args.message.direct"),false)
    await selectReport(1)
    await until("document.body.innerText.includes('另一份报告的内容')")
    await shot('report-parallel-read')
    await selectReport(0)
    await until("visible('[data-abort]')")
    await evaluate('finishTurn();true')
    await until("visible('[data-study-approve]')&&!visible('[data-study-approve]').disabled")
    assert.equal(await evaluate("calls.some(c=>c.name==='report_study_approve'||c.name==='report_abort')"),false)
    await shot('report-manual-approval')
    await click('批准并执行')
    await until("document.body.innerText.includes('已收到回执')")
    assert.equal(await evaluate("calls.filter(c=>c.name==='report_study_approve'&&c.args.token==='single-use'&&c.args.selectedPicks.length===1).length"),1)
    await evaluate("visible('[data-evidence=\\\"14\\\"]').scrollIntoView();true")
    await click('在 nTop 对话框中打开')
    await until("button('检查几何并预览')")
    assert.equal(await evaluate("calls.some(c=>['ntop_save','ntop_build','ntop_configure','ntop_recover'].includes(c.name))"),false)
    assert.equal(await evaluate("button('选择文件夹并保存').disabled"),true)
    await shot('report-human-handoff')
    await launch('#report-v5-home')
    await send('Emulation.setDeviceMetricsOverride',{width:1400,height:850,deviceScaleFactor:1,mobile:false})
    await until("visible('[data-prompt]')&&!visible('[data-prompt]').disabled")
    await evaluate("inputValue(visible('[data-prompt]'),'新报告首轮');true")
    await until("visible('[data-send]')&&!visible('[data-send]').disabled")
    await evaluate("visible('[data-send]').click();true")
    await until('window.finishTurn')
    assert.equal(await evaluate("calls.filter(c=>c.name==='report_threads'&&c.args.action.kind==='create').length"),1)
    await selectReport(1)
    await until("document.body.innerText.includes('另一份报告的内容')")
    await selectReport(2)
    await until("visible('[data-abort]')")
    await evaluate("visible('[data-abort]').click();true")
    await until("calls.some(c=>c.name==='report_abort')")
    assert.equal(await evaluate("calls.some(c=>c.name==='report_abort'&&c.args.generation===4&&c.args.id===reports[2].id&&c.args.requestId===calls.find(x=>x.name==='report_send').args.message.request_id)"),true)
    await evaluate('finishTurn();true')
    await until("!visible('[data-abort]')")
    await shot('report-first-send-stop')
    await launch('#compute')
    await send('Emulation.setDeviceMetricsOverride',{width:1400,height:850,deviceScaleFactor:1,mobile:false})
    await click('工作台')
    await click('开始计算')
    await until('window.completeRun')
    await until("visible('[data-run=\"1\"]') && !visible('[data-run=\"1\"]').disabled")
    await evaluate("visible('[data-run=\"1\"]').click()")
    await until("visible('.result-view canvas') && visible('[data-load-case]')?.disabled")
    await evaluate("visible('[data-testid=paraview] summary').click()")
    await click('另存为 .vtr')
    await until("document.body.innerText.includes('已保存 history.vtr')")
    assert.equal(await evaluate("calls.find(c=>c.name==='export_paraview').args.source.job_id"),fixtures().preview.stamp.source.job_id)
    const refreshes=await evaluate("calls.filter(c=>c.name==='history_list').length")
    await evaluate("completeRun()")
    await until("calls.filter(c=>c.name==='history_list').length>"+refreshes+" && !visible('[data-load-case]').disabled")
    assert.equal(await evaluate("visible('[data-run=\"1\"]').ariaPressed"),'true')
    assert.equal(await evaluate("calls.filter(c=>c.name==='describe').length"),1)
    assert.equal(await evaluate("calls.filter(c=>c.name==='simulate').length"),1)
    await shot('compute-keeps-inspection')
  }
  const route='生成并保存 .ntop（含逆向包）',generate='选择文件夹并生成'
  const modal="visible('.st-export')"
  const begin=async(implicit=false)=>{
    await click('导出与 nTop 建模')
    if(implicit){
      await until("visible('[name=include_implicit]')")
      await evaluate("visible('[name=include_implicit]').click()")
      await until("document.querySelectorAll('.st-sampling input').length>=8")
      await evaluate("for(const e of Array.from(document.querySelectorAll('.st-sampling input')).slice(-3))inputValue(e,'97')")
    }
    await click('检查几何并预览')
    await until("visible('[data-testid=confirm-warnings]')")
    await evaluate("visible('[data-testid=confirm-warnings]').click()")
    await click(route)
    await until("!button('检查环境').disabled")
  }
  const remote=async()=>{
    await click('远程工位')
    if(await evaluate("button('输入访问令牌').disabled"))await click('设置工位地址')
    await click('输入访问令牌')
  }
  const inspect=async()=>{
    await click('核对状态')
    await until("visible('.ntop-recovery').innerText.includes('记录状态')")
  }
  const check=async()=>{
    await click('检查环境')
    await until("visible('[data-testid=ntop-checked]')")
  }
  const transfer=async()=>{
    await until("visible('[data-testid=confirm-transfer]')")
    await evaluate("visible('[data-testid=confirm-transfer]').click()")
    await until("!button('选择文件夹并生成').disabled")
  }
  const callsOf=name=>evaluate("calls.filter(c=>c.name==='"+name+"').map(c=>c.args.request)")
  const delivered=async()=>{
    await until("visible('[data-testid=ntop-receipt]')")
    return evaluate("visible('[data-testid=ntop-receipt]').innerText")
  }
  await launch('#base')
  await click('选型与优化')
  await until("visible('[data-point]')")
  await evaluate("visible('[data-point]').dispatchEvent(new MouseEvent('click',{bubbles:true}));true")
  await begin(true)
  assert.equal(await evaluate("!!button('仅保存逆向包（15 件）')"),true)
  assert.equal(await evaluate("visible('[name=t_shell_mm]').value"),'1.5')
  assert.equal(await evaluate("button('本机 nTop').ariaPressed"),'true')
  assert.equal(await evaluate("visible('[data-testid=ntop-build]').contains(document.activeElement)"),true)
  await send('Input.dispatchKeyEvent',{type:'rawKeyDown',key:'Tab',code:'Tab',windowsVirtualKeyCode:9})
  await send('Input.dispatchKeyEvent',{type:'keyUp',key:'Tab',code:'Tab',windowsVirtualKeyCode:9})
  assert.equal(await evaluate("document.activeElement.innerText"),'本机 nTop')
  for(const v of ['0.2','Infinity','-4']){
    await evaluate("inputValue(visible('[name=t_shell_mm]'),'"+v+"')")
    await until("button('检查环境').disabled")
  }
  await evaluate("inputValue(visible('[name=t_shell_mm]'),'1.5');window.checkFailure='engine_untrusted'")
  await click('检查环境')
  await until("visible('.ntop-build').innerText.includes('engine_untrusted')")
  assert.ok((await callsOf('ntop_configure')).every(r=>r.mode==='local'))
  await click('选择 ntopcl.exe')
  await click('选择模板目录')
  await evaluate("window.checkFailure='build_changed'")
  await click('检查环境')
  await until("!button('检查环境').disabled&&visible('.ntop-build').innerText.includes('build_changed')")
  assert.equal(await evaluate("button('选择文件夹并生成').disabled"),true)
  await check()
  assert.equal((await callsOf('ntop_build')).length,0)
  await evaluate("window.cancelConfig=true")
  await click('选择模板目录')
  assert.ok(await evaluate("!!visible('[data-testid=ntop-checked]')"))
  await evaluate("visible('[data-testid=ntop-build]').scrollIntoView()")
  await shot('build-local-options')
  await send('Emulation.setPageScaleFactor',{pageScaleFactor:1.5})
  await until("Math.abs(visualViewport.scale-1.5)<.01")
  await send('Input.dispatchKeyEvent',{type:'rawKeyDown',key:'Tab',code:'Tab',windowsVirtualKeyCode:9})
  await send('Input.dispatchKeyEvent',{type:'keyUp',key:'Tab',code:'Tab',windowsVirtualKeyCode:9})
  assert.equal(await evaluate("document.activeElement.innerText"),'重置')
  await send('Emulation.setPageScaleFactor',{pageScaleFactor:1})
  await until("visualViewport.scale===1")
  await evaluate("inputValue(visible('[name=t_shell_mm]'),'2.1')")
  await until("!visible('[data-testid=ntop-checked]')&&button('选择文件夹并生成').disabled")
  await check()
  await click('重置')
  await until("!visible('[data-testid=ntop-checked]')")
  await evaluate('window.checkTTL=650')
  await check()
  await until("visible('.ntop-build').innerText.includes('检查已过期')&&button('选择文件夹并生成').disabled")
  await evaluate('window.checkTTL=undefined')
  await check()
  await click('裸芯体')
  assert.equal(await evaluate("!visible('[name=t_shell_mm]')&&button('选择文件夹并生成').disabled"),true)
  await check()
  await evaluate('window.cancelFolder=true')
  await click(generate)
  await until("visible('.ntop-build').innerText.includes('已取消选择')")
  await evaluate("const buttonBuild=button('选择文件夹并生成');buttonBuild.click();buttonBuild.click();true")
  await until("visible('.st-export .st-actions').innerText.includes('正在核对保存结果')")
  assert.equal(await evaluate("!!button('取消建模')"),false)
  const bare=await delivered()
  for(const term of ['裸芯体','15 件逆向包','CoreFluidA','CoreFluidB','16 / 16','已提供','未提供','0.125%'])assert.ok(bare.includes(term),term)
  assert.ok(!bare.includes('Outer'))
  const local=await callsOf('ntop_build')
  assert.equal(local.length,2)
  assert.deepEqual(local[1].target,{stage:'phase_ntop'})
  assert.notEqual(local[0].request_id,local[1].request_id)
  assert.equal(local[0].check_id,local[1].check_id)
  assert.equal('confirmed_transfer_sha256' in local[1],false)
  assert.equal(await evaluate("previews.length"),1)
  await shot('build-local-16')
  await click('打开所在文件夹')
  assert.deepEqual((await callsOf('ntop_reveal')).at(-1),{v:1,reveal_token:'8'.repeat(64)})
  await click('完成',modal)
  assert.equal(await evaluate("document.activeElement.innerText"),'导出与 nTop 建模')
  await begin()
  await remote()
  await check()
  assert.equal(await evaluate("button('选择文件夹并生成').disabled"),true)
  await transfer()
  await click('清除凭据')
  await until("button('检查环境').disabled&&!visible('[data-testid=confirm-transfer]')")
  await click('设置工位地址')
  await click('输入访问令牌')
  await check()
  await transfer()
  await click('本机 nTop')
  await click('远程工位')
  await check()
  assert.equal(await evaluate("visible('[data-testid=confirm-transfer]').checked"),false)
  await transfer()
  await send('Emulation.setDeviceMetricsOverride',{width:680,height:520,deviceScaleFactor:1.5,mobile:false})
  await evaluate("button('选择文件夹并生成').scrollIntoView({block:'center'})")
  await shot('build-remote-150')
  await evaluate('window.dropResponse=true;window.failReveal=true')
  await click(generate)
  const shell=await delivered()
  for(const term of ['远程工位','加壳与四口','Core','Final','FluidA','FluidB','Outer','15 / 15','0.125%'])assert.ok(shell.includes(term),term)
  assert.equal((await callsOf('ntop_build')).length,3)
  assert.equal((await callsOf('ntop_build')).at(-1).confirmed_transfer_sha256,fixtures().check.transfer_sha256)
  assert.equal((await callsOf('ntop_build')).at(-1).confirmed_warning_sha256,fixtures().phase.warning_sha256)
  assert.equal(await evaluate("calls.filter(c=>c.args?.request?.op==='lookup').at(-1).args.request.request_id===calls.filter(c=>c.name==='ntop_build').at(-1).args.request.request_id"),true)
  await shot('build-shell-15')
  await click('打开所在文件夹')
  await until("visible('.ntop-recovery')?.innerText.includes('delivery_unverified')")
  await inspect()
  await evaluate('window.wrongTree=true')
  await click('复核本地交付')
  await until("visible('.ntop-recovery [role=alert]')?.innerText.includes('delivery_unverified')")
  assert.equal(await evaluate("!!button('打开所在文件夹')"),false)
  await inspect()
  await click('复核本地交付')
  await delivered()
  assert.equal((await callsOf('ntop_build')).length,3)
  await click('完成',modal)
  await send('Emulation.setDeviceMetricsOverride',{width:940,height:660,deviceScaleFactor:1,mobile:false})
  await begin()
  await check()
  await evaluate("inputValue(visible('[name=min_wall_mm]'),'0.32')")
  await until("!visible('[data-testid=ntop-build-mode]')&&!visible('[data-testid=geometry-quality]')")
  await evaluate('window.previewTTL=600')
  await click('检查几何并预览')
  await until("visible('.st-export').innerText.includes('预览已过期')")
  await evaluate('window.previewTTL=undefined')
  await click('关闭',modal)
  await begin()
  await evaluate('window.holdCheck=true')
  await click('检查环境')
  await click('取消检查',modal)
  await until("visible('.ntop-build').innerText.includes('已取消')")
  await evaluate('window.holdCheck=false;window.holdBuild=true')
  await check()
  await click(generate)
  await until("visible('.st-export .st-actions').innerText.includes('正在建模')")
  assert.equal(await evaluate("!!button('暂停',visible('.st-export'))"),false)
  await click('取消建模',modal)
  await until("visible('.st-export').innerText.includes('已取消')")
  await click('关闭',modal)
  await evaluate('window.holdBuild=false')
  for(const {code,details} of examples.ntop_failures){
    await evaluate("window.buildFailure='"+code+"';window.auditDetails="+JSON.stringify(details))
    await begin();await check();await click(generate)
    const text=details.metric?'数据第 '+details.row_index+' 行（0 起）':details.condition==='count'?'应有 3 个，实有 2 个':'体积闭合相对误差'
    await until("visible('.st-export').innerText.includes('"+text+"')")
    assert.equal(await evaluate("!!button('打开所在文件夹')||visible('.st-export').innerText.includes('不应展示底层文本')"),false)
    await click('关闭',modal)
  }
  for(const code of ['submit_unknown','cancel_unknown','save_cancelled','download_pending','disk_full','publish_unknown','delivery_unverified']){
    await begin()
    if(!['publish_unknown','delivery_unverified'].includes(code))await remote()
    await check()
    if(await evaluate("!!visible('[data-testid=confirm-transfer]')"))await transfer()
    await evaluate("window.buildFailure='"+code+"'")
    await click(generate)
    await until("visible('.ntop-recovery')?.innerText.includes('"+code+"')")
    assert.equal(await evaluate("!!button('打开所在文件夹')||!!button('选择文件夹并生成')"),false)
    const builds=await callsOf('ntop_build')
    await inspect()
    if(['delivery_unverified','publish_unknown'].includes(code)){
      assert.equal(await evaluate("!!button('继续下载保存')"),false)
      if(code==='publish_unknown'){
        await evaluate('window.wrongPlan=true')
        await click('复核本地交付')
        await until("visible('.ntop-recovery')?.innerText.includes('delivery_unverified')")
        assert.equal(await evaluate("!!button('打开所在文件夹')"),false)
        await inspect()
      }
      await click('复核本地交付')
    }else if(code==='disk_full'){
      await until("visible('.ntop-recovery')?.innerText.includes('暂存目录 .tm1-')")
      assert.equal(await evaluate("!!button('撤销工位作业')"),false)
      await click('选择新位置保存原作业')
    }else if(code==='cancel_unknown'){
      await click('撤销工位作业')
      await until("visible('.st-export').innerText.includes('已确认作业取消')")
    }else{
      if(code==='download_pending'){
        await evaluate("window.cancelFolder=true")
        await click('继续下载保存')
        await until("visible('.st-export').innerText.includes('未下载')")
        await shot('build-recovery')
      }
      await click('继续下载保存')
    }
    const last=(await callsOf('ntop_recover')).at(-1)
    assert.equal(last.request_id,builds.at(-1).request_id)
    assert.deepEqual(Object.keys(last).sort(),['action','request_id','v'])
    if(code!=='cancel_unknown'){
      await delivered()
      await click('打开所在文件夹')
      assert.deepEqual((await callsOf('ntop_reveal')).at(-1),{v:1,reveal_token:'9'.repeat(64)})
      await click('完成',modal)
    }else await click('关闭',modal)
    assert.equal((await callsOf('ntop_build')).length,builds.length)
  }
  assert.ok((await callsOf('ntop_configure')).every(r=>Object.keys(r).every(k=>['action','mode','v','profile_id'].includes(k))))
  assert.equal(await evaluate("sessionStorage.length"),0)
  await launch('#cold')
  await until("visible('[data-testid=ntop-pending]')")
  await evaluate("visible('[data-testid=ntop-pending]').click()")
  await inspect()
  assert.equal(await evaluate("button('继续下载保存').disabled"),true)
  await click('设置工位地址')
  await click('输入访问令牌')
  await click('继续下载保存')
  await delivered()
  assert.equal((await callsOf('ntop_build')).length,0)
  assert.equal(await evaluate("calls.filter(c=>c.name==='ntop_recover').every(c=>c.args.generation===5&&c.args.request.request_id===coldID)"),true)
  assert.equal(await evaluate("calls.filter(c=>c.args?.request?.op==='status').at(-1).args.request.job.request_id!==coldID"),true)
  await click('完成',modal)
  assert.deepEqual(errors,[])
  console.log('PASS',checks.length)
}finally{
  if(errors.length)console.error(errors.slice(0,5))
  await writeFile(resolve(evidence,'rects.json'),JSON.stringify({checks,errors},null,2))
  if(ws?.readyState===1)ws.send(JSON.stringify({id:100000,method:'Browser.close'}))
  await Promise.race([closed,delay(3000)])
  ws?.close();web.close()
}

function install(m,notebookIpc,journal){
  const w=window
  const calls=w.calls=[],previews=w.previews=[]
  w.__TM1_WORKSPACE__='study-browser'
  const ok=data=>({v:1,ok:true,data})
  let saved=0,active=null
  const statuses=new Map()
  const notebook=notebookIpc(m,w,ok,statuses)
  if(location.hash==='#legacy')delete m.caps.ntop_build_v1
  else{
    m.caps.features.study_fields=m.available
    m.load.thermal={inletsK:[600,300],converged:true,result_sha256:'b'.repeat(64),metrics_sha256:'d'.repeat(64)}
  }
  const studyBlocks=new Map()
  if(location.hash==='#base')m.caps.features.bo={enabled:false,reason_zh:'未安装贝叶斯优化组件。'}
  if(location.hash==='#cold')w.coldID=w.coldNotebook('download_pending')
  let studyView=m.view
  w.startActive=()=>{
    active={request_id:crypto.randomUUID(),job_id:crypto.randomUUID()}
    statuses.set(active.job_id,{...m.snap,job:active,state:'running',progress:m.progress})
  }
  const row={...m.preview.stamp.source,read_only:false,physics_label:'desktop_hx_v1',calibration_summary:m.solved.overall,root_job_id:m.preview.stamp.source.job_id,number:1,label:'已选历史 · 较早结果',state:'completed',
    dimension:2,topology:'Gyroid',hidden:false,actual_shape:[2,2],fluid_A:'air',fluid_B:'air',same_build:true,
    eligibility:{physical:'passed',applicability:'passed',design:'eligible'},converged:true,nu_only_applicability:false,Q:{value:20,unit:'W/m',status:'valid'}}
  const grid={dimension:2,domain_m:[0.182,0.042],actual_shape:[2,2],requested_shape:[2,2],cell_count:4,ports:[],warnings:[],errors:[],
    axes:{x:{edges:[0,0.091,0.182],breaks:[]},y:{edges:[0,0.021,0.042],breaks:[]}}}
  const metrics=Object.fromEntries(['Q','T_out_A','T_out_B','dP_A','dP_B','energy_imbalance_rel'].map(k=>[k,row.Q]))
  const research=['#report-v5','#report-v5-home'].includes(location.hash)
  const primary=journal[0].thread_id,other='89d8a9b4-5028-4e97-b227-e1883b13a208'
  const threads=w.reports=[primary,other].map((id,i)=>({id,title:i?'并行读取':'研究审批',status:'active',hidden:false,utc_ms:Date.now(),seq:1,hash:id,health:'ok'}))
  const events=new Map([[primary,[]],[other,[{seq:1,kind:'user',payload:JSON.stringify({text:'另一份报告的内容'})}]]])
  const appendReport=end=>{
    const rows=journal.filter(e=>e.seq>=14&&e.seq<=end).map(e=>structuredClone(e))
    const col=JSON.parse(rows[0].payload)
    col.columns[0].reference.pick=m.pick
    rows[0].payload=JSON.stringify(col)
    events.set(primary,rows)
    threads[0].hash=String(end).repeat(32);threads[0].seq=end
  }
  w.__TAURI_EVENT_PLUGIN_INTERNALS__={unregisterListener:()=>{}}
  w.__TAURI_INTERNALS__={transformCallback:()=>1,invoke:async(name,args)=>{
    calls.push({name,args})
    const request=args?.request
    if(name==='connect')return {generation:location.hash==='#cold'?5:4,workspace_id:w.__TM1_WORKSPACE__,workspace_mode:'test',cases:m.templates,hello:{...m.hello,package_version:'test',native_libraries:[]}}
    if(name==='simulate'&&location.hash==='#compute')return {id:m.job.job_id,state:'running',warnings:[],progress:10}
    if(name==='job'&&location.hash==='#compute'){
      await new Promise(resolve=>{w.completeRun=resolve})
      return {id:m.job.job_id,state:'completed',warnings:[],progress:100}
    }
    if(name==='history_list')return {index_revision:1,next_cursor:null,items:args.visibility==='hidden'?[]:
      [{...row,number:2,job_id:m.job.job_id,root_job_id:m.job.job_id,label:'较新结果'},row],total:args.visibility==='hidden'?0:2}
    if(name==='history_open')return {item:row,calibration_evidence:m.solved,job_id:row.job_id,result_id:row.result_id,grid,config:m.templates[0].config,resolved:m.templates[0].config,warnings:[]}
    if(name==='study_cached_quality'){
      const qc=structuredClone(m.qc)
      Object.assign(qc.wall,{worst_xyz_mm:[45,6,9],min_normal_xyz_mm:[20,8,18],clearance_pair_mm:[[10,9,4],[10,11,4]]})
      return {source:'study',pick:request.pick,config_sha256:request.config_sha256,result_id:m.load.result_id,
        quality:{...m.load.thermal,qc,config_sha256:request.config_sha256,domain_mm:m.load.domain_mm,depth_source:'archive',
          ports:m.load.ports,source_sha256:'c'.repeat(64),phase_plan_sha256:m.mesh.phase_plan_sha256,qc_sha256:'e'.repeat(64)}}
    }
    if(name==='describe_study_field'||name==='describe_study_group'){
      const shape=m.load.shape,group=request.group,resource_id=crypto.randomUUID()
      const values=[],edges=[],fields=[]
      shape.forEach((n,i)=>{
        edges.push({axis:'xyz'[i],offset_bytes:values.length*8})
        for(let j=0;j<=n;j++)values.push(m.load.domain_mm[i]*1e-3*(j/n)**2)
      })
      const names=group==='pressure'?['P_report_A','P_report_B']:group?['vmag_A','vmag_B']:['Ta','Tb','Ts']
      for(const name of names){
        fields.push({name,offset_bytes:values.length*8,provenance:'stored'})
        for(let i=0;i<800;i++)values.push((group==='pressure'?1e7:group?5:300)+i/1000)
      }
      const bytes=new Float64Array(values).buffer
      studyBlocks.set(resource_id,bytes)
      const descriptor={format:'tm1.field-block/'+(group?1:0),cell_shape:shape,group,edges,fields,resource_id,byte_length:bytes.byteLength,
        job_id:m.job.job_id,result_id:m.load.result_id}
      return {available:true,source:'study',pick:request.pick,config_sha256:request.config_sha256,
        producer_job_id:m.job.job_id,result_id:m.load.result_id,...m.load.thermal,descriptor}
    }
    if((name==='fields'||name==='field_group')&&studyBlocks.has(args.id)){
      const bytes=studyBlocks.get(args.id)
      studyBlocks.delete(args.id)
      return args.discard?new ArrayBuffer(0):bytes
    }
    if(name==='export_paraview')return {label:args.source.kind+'.'+args.options.format,bytes:400,sha256:'e'.repeat(64)}
    if(name==='describe')return {metrics,inletsK:[600,300],requirements:{physical:true,applicability:true},converged:true,status:'eligible',
      nuOnlyApplicability:false,descriptor:{format:'tm1.field-block/0',cell_shape:[2,2],byte_length:144,job_id:row.job_id,result_id:row.result_id,resource_id:'field'}}
    if(name==='fields')return new Float64Array([...grid.axes.x.edges,...grid.axes.y.edges,...Array.from({length:12},(_,i)=>310+i)]).buffer
    if(name==='report_study_resolve'){
      if(Object.keys(args).some(k=>!['generation','pick','expected'].includes(k)))throw Error('invalid report selection')
      return {kind:'study',pick:args.pick,config_sha256:m.load.source.config_sha256,result_id:m.load.result_id,
        result_sha256:'1'.repeat(64),metrics_sha256:'2'.repeat(64)}
    }
    if(research){
      if(name==='report_threads'){
        if(args.action.kind==='list')return structuredClone({items:threads,rebuilt:false})
        if(args.action.kind==='create'){
          const t={...threads[0],id:crypto.randomUUID(),title:'新报告',status:'empty',hash:'f'.repeat(64)}
          threads.push(t);events.set(t.id,[])
          return {...t,events:[]}
        }
        const id=args.action.id
        return structuredClone({...threads.find(t=>t.id===id),events:events.get(id)})
      }
      if(name==='report_settings')return {active:'openai',services:[{health:'ok',mask:'••••',service:{provider_id:'openai',display_name:'模拟服务',model:'gpt-4.1',
        protocol:'openai_chat_completions',models:[{id:'gpt-4.1',display_name:'测试模型',reasoning:false}]}}]}
      if(name==='report_abort')return true
      if(name==='report_reconcile')return {hash:args.hash,attempts:[],next_seq:null,studies:[]}
      if(name==='report_send'){
        await new Promise(resolve=>{w.finishTurn=resolve})
        if(location.hash==='#report-v5-home')throw Error('生成已停止')
        appendReport(17)
        return {token:'single-use',hash:threads[0].hash,format:'StudyCard/v1',study_proposal:JSON.parse(journal[16].payload)}
      }
      if(name==='report_verify')return JSON.parse(events.get(args.id).find(e=>e.seq===args.seq).payload)
      if(name==='report_study_approve'){
        appendReport(19)
        return {hash:threads[0].hash,state:'completed',settled:true,study_job:JSON.parse(journal[18].payload)}
      }
    }
    if(name==='report_threads')return {items:[],rebuilt:false}
    if(name==='report_settings')return {active:'',services:[]}
    if(name==='report_memory_read')return {enabled:false,content:{length:0}}
    if(name==='preview')return {revision:args.revision,config:args.config,resolved:args.config,report:{warnings:[],calibration_evidence:m.prepared},
      grid:{dimension:2,domain_m:[0.182,0.042],actual_shape:[2,2],requested_shape:[2,2],cell_count:4,ports:[],warnings:[],errors:[],
        axes:{x:{edges:[0,0.091,0.182],breaks:[]},y:{edges:[0,0.021,0.042],breaks:[]}}}}
    if(name==='describe_mesh'){
      if(!w.releaseMesh)await new Promise(resolve=>{w.releaseMesh=resolve})
      return {...m.mesh,pick:request.pick,config_sha256:request.config_sha256,study_result_id:m.load.result_id,
        phase:args.phase,detail:args.detail,domain_m:m.load.domain_mm.map(x=>x/1000),vertex_count:3,triangle_count:1,byte_length:84}
    }
    if(name==='mesh_bytes'){
      if(args.discard)return new ArrayBuffer(0)
      const block=new ArrayBuffer(84)
      new Float32Array(block).set([0,0,0,.1,0,0,.05,.04,0,0,0,1,0,0,1,0,0,1])
      new Uint32Array(block,72).set([0,1,2])
      return block
    }
    if(name==='ntop_reveal'){
      if(w.failReveal){w.failReveal=false;return {v:1,ok:false,error:{code:'delivery_unverified'}}}
      return ok({shown:true})
    }
    if(name==='ntop_save'){
      if(!saved++)return ok(null)
      if(w.unknownSave)return {v:1,ok:false,error:{code:'publish_unknown',message_zh:'发布结果未知'}}
      const receipt=request.confirmed_warning_sha256?
        {...m.receipt,plan_sha256:m.phase.plan_sha256,warning_sha256:m.phase.warning_sha256,warnings_zh:m.phase.warnings_zh}:
        {...m.receipt,include_implicit:true,files:m.phase.ordered_names.map(name=>({...m.receipt.files[0],name}))}
      const job={request_id:request.request_id,job_id:crypto.randomUUID()}
      const frame={...m.snap,job,kind:'export',state:'publishing',actions:[]}
      statuses.set(job.job_id,{...frame,state:'completed',seq:2,settled:true,result:{type:'export',value:{...receipt,request_id:job.request_id}}})
      return ok(frame)
    }
    const reply=notebook(name,request)
    if(reply)return reply
    if(name!=='study')return null
    const {op,key,task}=request
    if(op==='caps')return ok(structuredClone({...m.caps,active,owner:active?'study':'idle'}))
    if(op==='list')return ok({items:[{...m.item,study_id:crypto.randomUUID(),integrity:'invalid',label_zh:'损坏记录'},m.item],next_cursor:null})
    if(op==='open')return ok(studyView)
    if(op==='detail'){
      const quick=studyView.item.family==='quick'
      const selection=quick?{...m.pick,key,condition_id:'1',grid:'screening',variant:'screening'}:{...m.pick,key}
      const row=studyView.rows.items.find(r=>r.key.index===key.index)
      return ok({...m.detail,row:quick?row:{...row,rank:null},
        metrics:[{...m.detail.metrics[0],calibration_evidence:quick?{...m.solved,stage:'screening'}:m.solved,grid:selection.grid,variant:selection.variant,condition_id:selection.condition_id}],
        choices:[{...m.detail.choices[0],pick:selection}]})
    }
    if(op==='control'){
      active=null
      const pause=request.action==='pause'
      if(pause)studyView={...m.view,item:{...m.item,state:'paused'},attempt_state:'paused',can_resume:true,
        attempts:m.view.attempts.map(a=>({...a,state:'paused'}))}
      const frame={...statuses.get(request.job.job_id),state:pause?'paused':'cancelled',settled:true,seq:5,actions:[],
        pause_requested:pause,cancel_requested:!pause,
        result:pause?{type:'record',item:studyView.item}:null}
      statuses.set(request.job.job_id,frame)
      return ok(frame)
    }
    if(op==='status')return ok(statuses.get(request.job.job_id))
    if(op==='submit'){
      const job={request_id:request.request_id,job_id:crypto.randomUUID()}
      const done=value=>{
        if(task.kind==='preview'){
          if(m.caps.ntop_build_v1)value.qc=m.qc
          if(w.previewTTL)value.expires_utc=new Date(Date.now()+w.previewTTL).toISOString()
          w.lastPlan=value
        }
        return ok({...m.snap,actions:[],kind:task.kind,job,state:'completed',settled:true,result:{type:task.kind,value}})
      }
      if(task.kind==='resume'||task.kind==='quick_verify'||w.nextQuick&&task.kind==='quick'){
        if(task.kind==='resume')studyView=m.view
        if(task.kind==='quick')studyView={...m.view,item:{...m.item,mode:null,family:'quick',label_zh:'工况一 · 长工况名与构型结果'.repeat(7)},
          attempts:m.view.attempts.map(a=>({...a,kind:'quick'})),
          axes:null,points:[],front_order:[],verified_order:[],search:null,track:null,conditions:['1'],input:task,
          rows:{items:m.rows.map((r,i)=>({...r,volume_m3:i===2?1.01234567e-123:r.volume_m3,
            mark:{...r.mark,check:'not_run',recommended:false,formal_front:false,formal_eligible:null}})),next_cursor:null}}
        return ok({...m.snap,actions:[],kind:task.kind,job,state:'completed',settled:true,result:{type:'record',item:studyView.item}})
      }
      if(task.kind==='load'&&w.holdLoad){
        w.holdLoad=false
        await new Promise(resolve=>{w.releaseLoad=resolve})
      }
      if(task.kind==='load')return done({...m.load,...(w.editable?{mode:'editable',config:m.templates[0].config,shape:[2,2,1]}:{}),
        base_revision:task.base.revision,source:{...m.load.source,pick:task.pick}})
      if(task.kind==='seed')return done({...m.seed,base_revision:task.base.revision})
      if(task.kind==='preview'){
        const {source,sample}=task
        previews.push(sample.counts[0])
        if(sample.counts[0]===31){
          const frame={...m.snap,job,kind:'preview',state:'running',actions:['cancel']}
          statuses.set(job.job_id,frame)
          return ok(frame)
        }
        if(source.kind==='run')return done({...m.preview,sample,point_count:sample.counts.reduce((a,b)=>a*b),
          ...(sample.implicit_counts?{implicit:m.phase.implicit,ordered_names:m.phase.ordered_names}:{})})
        return done({...m.preview,plan_sha256:m.phase.plan_sha256,sample,dimension:3,source_dimension:3,control_dimension:3,
          warning_sha256:m.phase.warning_sha256,warnings_zh:m.phase.warnings_zh,
          ...(sample.implicit_counts?sample.implicit_counts.every(v=>v===97)?{implicit:m.phase.implicit,ordered_names:m.phase.ordered_names}:
            {...m.blocked,implicit:{...m.phase.implicit,eligible:false}}:{}),depth_source:'archive',point_count:sample.counts.reduce((a,b)=>a*b),
          ranges_mm:[[2.5,97.5],[2,38],[3.75,26.25]],stamp:{...m.preview.stamp,source}})
      }
      active=job
      const frame={...m.snap,job,kind:task.kind,state:'running',actions:['cancel'],progress:m.progress}
      statuses.set(job.job_id,frame)
      return ok(frame)
    }
    return ok(null)
  }}
  const all=(selector,root=document)=>Array.from(root.querySelectorAll(selector)).filter(e=>e.getClientRects().length)
  w.visible=selector=>all(selector)[0]
  w.button=(name,root=document)=>all('button',root).find(e=>e.innerText.trim()===name)
  w.inputValue=(el,value)=>{
    Object.getOwnPropertyDescriptor(el instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:HTMLInputElement.prototype,'value').set.call(el,value)
    el.dispatchEvent(new Event('input',{bubbles:true}))
  }
  w.measure=()=>{
    const d=document.documentElement,problems=[]
    if(d.scrollWidth>d.clientWidth||d.scrollHeight>d.clientHeight)problems.push('document overflow')
    const rect=e=>{const {x,y,width,height}=e.getBoundingClientRect();return [x,y,width,height].map(Math.round)}
    const controls=all('.mode-switch button,.app-bar>button,.st-nav button,.st-submit button,.st-bar button,.st-actions button,.st-modal-head button,.bar-more>button')
    const entries=controls.map(e=>[e.innerText||e.ariaLabel,...rect(e)])
    if(controls.filter(e=>e.closest('.mode-switch')).length!==3)problems.push('tab count')
    for(const [i,[label,x,y,width,height]] of entries.entries()){
      if(x<0||y<0||x+width>innerWidth+1||y+height>innerHeight+1)problems.push('outside '+label)
      for(const [j,[other,a,b,c,h]] of entries.entries()){
        if(j<=i||controls[i].closest('dialog')!==controls[j].closest('dialog'))continue
        if(Math.min(a+c,x+width)>Math.max(a,x)&&Math.min(b+h,y+height)>Math.max(b,y))problems.push(label+' intersects '+other)
      }
    }
    const geometry=Object.fromEntries(['.app-bar','.st-body','.st-form','.st-output','.st-detail','.st-export','.st-actions','.st-plot','.st-tooltip'].flatMap(k=>w.visible(k)?[[k,rect(w.visible(k))]]:[]))
    if(geometry['.app-bar']?.[3]!==48)problems.push('bar height')
    for(const name of ['.st-body','.st-detail','.st-export','.st-actions']){
      if(!geometry[name])continue
      const [x,y,width,height]=geometry[name]
      if(x<0||y<0||x+width>innerWidth+1||y+height>innerHeight+1)problems.push('outside '+name)
    }
    if(geometry['.st-tooltip']){
      const [x,y,width,height]=geometry['.st-tooltip'],[left,top,dx,dy]=geometry['.st-plot']
      if(x<left||x+width>left+dx||y<top||y+height>top+dy)problems.push('tooltip bounds')
    }
    for(const e of all('.st-form,.st-grid,.st-scroll,.st-actions,.st-body,.st-modal,.app-bar,.st-nav,.st-bar,.st-results'))
      if(e.scrollWidth>e.clientWidth+1)problems.push(e.className+' overflow '+(e.scrollWidth-e.clientWidth))
    return {window:[innerWidth,innerHeight],geometry,entries,problems}
  }
}
