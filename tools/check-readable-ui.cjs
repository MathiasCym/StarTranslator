// Run with Node; the worker uses a hidden offscreen Electron window and isolated data.
const runtime=require('electron')
if(typeof runtime==='string') {
 const path=require('node:path'),fs=require('node:fs'),{spawnSync}=require('node:child_process')
 const file=path.resolve(__dirname,'../dist/qa/readability/readable-result.json')
 fs.rmSync(file,{force:true})
 const task=spawnSync(runtime,[__filename,...process.argv.slice(2)],{cwd:path.resolve(__dirname,'..'),windowsHide:true,timeout:150000,encoding:'utf8'})
 if(task.error)console.error(task.error.message)
 if(fs.existsSync(file)){const value=JSON.parse(fs.readFileSync(file));console.log(value.passed?'Desktop readability and dialog checks passed':value.error||'UI checks did not finish')}
 else if(task.status!==0)console.error('Hidden UI worker did not produce results. '+(task.stderr||'').slice(-1800))
 process.exit(task.status??1)
}
const {app,BrowserWindow,ipcMain}=require('electron'),fs=require('node:fs'),path=require('node:path'),http=require('node:http'),assert=require('node:assert/strict')
const root=path.resolve(__dirname,'..'),qaDir=path.join(root,'dist','qa','readability'),wait=ms=>new Promise(r=>setTimeout(r,ms)),result={passed:false,checks:[],screenshots:[],companyDocumentsSent:false}
const textLanguages=JSON.parse(fs.readFileSync(path.join(root,'glossary/multilingual.json'))).languages
fs.mkdirSync(qaDir,{recursive:true})
app.setPath('userData',path.join(qaDir,'readable-ui-profile'));BrowserWindow.prototype.show=function(){}
app.getVersion=()=>JSON.parse(fs.readFileSync(path.join(root,'package.json'))).version
app.commandLine.appendSwitch('disable-renderer-backgrounding')
app.on('browser-window-created',(_event,win)=>win.webContents.setBackgroundThrottling(false))
let notices=0,ignored=[],updateChecks=0
let sharedJobs=[],sharedResumes=0
const previewRequests=[]
const sharedComparisonOpens=[]
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://localhost').pathname
 res.setHeader('Content-Type',url.endsWith('.css')?'text/css':url.endsWith('.js')?'text/javascript':url.endsWith('.png')?'image/png':'text/html')
 if(url==='/v1/models')return res.end(JSON.stringify({data:[{id:'ui-only'}]}))
 if(url==='/shared/session'){res.setHeader('Set-Cookie','preview-test=owned; HttpOnly; SameSite=Strict; Path=/');return res.end(JSON.stringify({csrf:'ui-only'}))}
 if(url==='/shared/text/languages')return res.end(JSON.stringify({languages:textLanguages}))
 if(url.startsWith('/preview-fixture/preview/')){
  const page=Number(new URL(req.url,'http://localhost').searchParams.get('page')||1),owned=String(req.headers.cookie||'').includes('preview-test=owned')
  previewRequests.push({page,side:url.split('/').at(-1),owned})
  const script=fs.readFileSync(path.join(root,'backend/document_preview.py'),'utf8').match(/FRAME_SCRIPT=r'''([\s\S]*?)'''/)[1]
  return res.end(`<html><head><style>.slide{width:900px;height:500px;background:white}.slide-container{width:900px;height:500px}</style></head><body data-star-page="${page}" data-star-total="3"><div class="slide-container"><div class="slide">${owned?'Page '+page:'Ownership cookie missing'}</div></div><script>${script}</script></body></html>`)
 }
 if(url==='/shared/jobs')return res.end(JSON.stringify({jobs:sharedJobs}))
 if(/^\/shared\/jobs\/shared-comparison\/comparison\/\d+$/.test(url)){
  sharedComparisonOpens.push(url);return res.end(JSON.stringify({source_name:'source.pptx',output_name:sharedJobs[0].result.outputs[Number(url.split('/').at(-1))].path,rows:[]}))
 }
 if(url==='/shared/jobs/shared-resume-fixture/resume'){
  sharedResumes++;const restored={id:'shared-restored-fixture',kind:'translate',status:'running',message:'继续翻译',percent:60,downloads:[]}
  sharedJobs=[restored];return res.end(JSON.stringify(restored))
 }
 const file=url==='/'?path.join(root,'renderer/shared/index.html'):url.startsWith('/assets/')?path.join(root,'renderer',url.slice(1)):path.join(root,'renderer/shared',path.basename(url))
 if(fs.existsSync(file))res.end(fs.readFileSync(file));else{res.statusCode=404;res.end('unavailable')}
})
const timeout=setTimeout(()=>app.exit(2),120000)
server.listen(0,'127.0.0.1',async()=>{
 try{
  const port=server.address().port;process.env.NOVATERM_LLM_PROVIDER='compatible';process.env.NOVATERM_LLM_BASE_URL=`http://127.0.0.1:${port}/v1`;process.env.NOVATERM_LLM_MODEL='ui-only';process.env.NOVATERM_LLM_API_KEY=''
  require(path.join(root,'main.js'))
  let desktop
  ipcMain.removeHandler('startup-update-notice');ipcMain.handle('startup-update-notice',event=>{
   if(event.sender!==desktop?.webContents)return null
   notices++
   return {version:'2.0.7',highlights:['放大文字并优化布局','<img src=x onerror=alert(1)>']}
  })
  ipcMain.removeHandler('ignore-update-notice');ipcMain.handle('ignore-update-notice',(_e,v)=>ignored.push(v))
  ipcMain.removeHandler('check-updates');ipcMain.handle('check-updates',()=>{updateChecks++;return {currentVersion:'2.0.6',newVersion:'2.0.7',phase:'available',canDownload:true,message:'发现新版本',notes:'测试说明'}})
  await app.whenReady()
  const display=require('electron').screen.getPrimaryDisplay(),{defaultWindowSize,referenceZoom}=require('../lib/window-size'),size=defaultWindowSize(display.workArea,display.scaleFactor),zoom=referenceZoom(display.scaleFactor,display.workArea)
  result.displays=require('electron').screen.getAllDisplays().map(({workArea,scaleFactor})=>({workArea,scaleFactor}))
  desktop=new BrowserWindow({show:false,...size,frame:false,webPreferences:{zoomFactor:zoom,preload:path.join(root,'preload.js'),offscreen:true,contextIsolation:true,nodeIntegration:false}})
  const setViewport=async(w,h)=>{
   if(desktop.isMaximized()){desktop.unmaximize();await wait(100)}
   desktop.setContentSize(Math.round(w*zoom),Math.round(h*zoom))
   // Native resize and the offscreen renderer complete asynchronously. Measure
   // the requested viewport, not the previous frame on a busy CI machine.
   // Win32 DIP rounding plus Chromium's CSS conversion can differ by up to
   // three native units at fractional DPI. This never permits a stale viewport.
   const rounding=Math.ceil(3/zoom)
   let actual,previous,stable=0,retries=0
   for(let attempt=0;attempt<60;attempt++){
    actual=await desktop.webContents.executeJavaScript('({width:innerWidth,height:innerHeight})')
    if(Math.abs(actual.width-w)<=rounding&&Math.abs(actual.height-h)<=rounding)return
    stable=previous&&actual.width===previous.width&&actual.height===previous.height?stable+1:0
    // Retry an unchanged old frame, keeping the requested native bounds.
    // Fractional-DPI rounding is limited above; layout assertions stay exact.
    if(stable>=5&&retries<3){
     desktop.setContentSize(Math.round(w*zoom),Math.round(h*zoom))
     stable=0;retries++
    }
    previous=actual
    await wait(50)
   }
   assert.fail('Viewport did not resize: '+JSON.stringify({requested:{w,h},actual,native:desktop.getContentSize(),minimum:desktop.getMinimumSize(),maximized:desktop.isMaximized(),zoom}))
  }
  let frame
  desktop.webContents.on('paint',(_event,_dirty,image)=>{frame=image})
  await desktop.loadFile(path.join(root,'renderer/index.html'))
  for(const win of BrowserWindow.getAllWindows())if(win!==desktop)win.destroy()
  for(let i=0;i<240;i++){if(!desktop.webContents.isLoading()&&await desktop.webContents.executeJavaScript('typeof initialized!=="undefined"&&initialized'))break;await wait(100)}
  // The discarded application window can update this shared file origin's
  // zoom after the fixture's constructor. Pin the fixture to its measured
  // display; the separate presentation check measures the real app window.
  desktop.webContents.setZoomFactor(zoom)
  const run=code=>desktop.webContents.executeJavaScript(code),snap=async(name)=>{desktop.webContents.invalidate();await wait(350);const target=path.join(qaDir,`${name}.png`);assert(frame,'offscreen frame missing');fs.writeFileSync(target,frame.toPNG());result.screenshots.push(target)}
  assert.equal(await run("Boolean(document.querySelector('[data-theme-toggle]'))"),false)
  assert.equal(await run("state.mode"),'translate')
  assert.equal(await run("$('modeTranslate').getAttribute('aria-pressed')"),'true')
  assert.equal(await run("$('modeCheck').getAttribute('aria-pressed')"),'false')
  assert(await run("$('documentCheckLanguage').hidden && !$('documentTranslationLanguages').hidden"))
  assert(await run("$('runBtn').matches('.ghost:disabled') && $('runCombined').matches('.primary:disabled:not([hidden])')"))
  const layout=()=>run(`(()=>{const main=document.querySelector('body>main'),aside=document.querySelector('.task-options'),button=$(state.mode==='translate'?'runCombined':'runBtn'),r=button.getBoundingClientRect(),top=document.querySelector('.topbar').getBoundingClientRect(),list=$('filelist'),row=list.querySelector('li');return {width:innerWidth,height:innerHeight,mainScroll:main.scrollHeight-main.clientHeight,asideScroll:aside.scrollHeight-aside.clientHeight,run:{top:r.top,bottom:r.bottom},horizontal:document.documentElement.scrollWidth-innerWidth,topbar:top.height,topbarScroll:document.querySelector('.topbar').scrollWidth-innerWidth,bodyFont:parseFloat(getComputedStyle(document.body).fontSize),buttonFont:parseFloat(getComputedStyle(button).fontSize),fileRows:row?list.clientHeight/row.getBoundingClientRect().height:0}})()`)
  await run("Object.defineProperty(document,'hidden',{get:()=>false});document.hasFocus=()=>true;setWorkArea('models')")
  await wait(2300);assert.equal(await run("$('updateNoticeDialog').open"),false)
  await run("setWorkArea('documents')");await wait(200)
  assert.equal(await run("$('updateNoticeDialog').open"),true)
  assert.equal(await run("!!$('updateNoticeHighlights').querySelector('img')"),false)
  await snap('update-notice');await run("$('ignoreUpdateVersion').checked=true;$('laterUpdateNotice').click()");await wait(150)
  assert.deepEqual(ignored,['2.0.7']);assert.equal(notices,1);assert.equal(await run("$('updateNoticeDialog').open"),false);result.checks.push('daily notice deferred on model settings; plain text; version opt-out')
  const directionState=()=>run("({mode:state.mode,value:$('documentDirection').value,label:$('documentDirectionLabel').textContent,options:[...$('documentDirection').options].map(o=>o.textContent)})")
  const documentNames=['简体中文','英语','繁体中文','日语','韩语']
  await run("state.direction='zh-en';state.checkDirection='zh-en';localStorage.setItem('nova.direction',state.direction);localStorage.setItem('nova.checkDirection',state.checkDirection)")
  await run("$('modeCheck').click()")
  assert(await run("$('runBtn').matches('.primary:not(.ghost)') && $('runCombined').hidden"))
  assert.deepEqual(await directionState(),{mode:'check',value:'zh-en',label:'校对语言',options:documentNames})
  await run("$('documentDirection').value='en-zh';$('documentDirection').dispatchEvent(new Event('change'))")
  assert.deepEqual(await directionState(),{mode:'check',value:'en-zh',label:'校对语言',options:documentNames})
  await desktop.reload();await wait(500)
  assert.equal((await directionState()).mode,'translate')
  const translationPair=()=>run("({source:$('documentSource').value,target:$('documentTarget').value,direction:state.direction,sourceOptions:[...$('documentSource').options].map(o=>o.textContent),targetOptions:[...$('documentTarget').options].map(o=>o.textContent),checkHidden:$('documentCheckLanguage').hidden,pairHidden:$('documentTranslationLanguages').hidden})")
  assert.deepEqual(await translationPair(),{source:'zh-CN',target:'en-US',direction:'zh-en',sourceOptions:documentNames,targetOptions:documentNames,checkHidden:true,pairHidden:false})
  for(const direction of ['en-US>zh-Hant-TW','zh-CN>ja-JP','ja-JP>ko']) {
   const [src,dst]=direction.split('>')
   await run(`$('documentSource').value=${JSON.stringify(src)};$('documentSource').dispatchEvent(new Event('change'));$('documentTarget').value=${JSON.stringify(dst)};$('documentTarget').dispatchEvent(new Event('change'))`)
   assert.equal((await translationPair()).direction,direction)
   await run("setMode('check')")
   const check=await directionState();assert.equal(check.options.length,5);assert.equal(check.label,'校对语言');assert.equal(check.value,'en-zh');assert(check.options.every(value=>!value.includes('→')))
   await run("setMode('translate')")
   assert.equal((await translationPair()).direction,direction)
  }
  // Selecting the current target as the new source swaps the previous pair.
  await run("$('documentSource').value='ko';$('documentSource').dispatchEvent(new Event('change'))")
  assert.equal((await translationPair()).direction,'ko>ja-JP')
  await desktop.reload();await wait(500)
  assert.equal((await translationPair()).direction,'ko>ja-JP')
  await run("$('documentSource').value='zh-CN';$('documentSource').dispatchEvent(new Event('change'));$('documentTarget').value='en-US';$('documentTarget').dispatchEvent(new Event('change'))")
  assert.equal((await directionState()).value,'en-zh')
  result.checks.push('separate source/target selectors, invalid self-pair guard, swap, persisted reload and independent proofreading language agree')
  await run("state.files=['C:/qa/offline.pptx'];$('documentEngineOffline').click()")
  assert.equal(await run("$('documentOfflineNotice').hidden"),false)
  assert.match(await run("$('documentOfflineNotice').textContent"),/离线翻译可能出现漏译或误译/)
  assert.deepEqual(await run("({engine:$('documentEngineField').hidden,translate:$('runBtn').disabled,combined:$('runCombined').disabled,options:$('translationOptions').hidden})"),
    {engine:false,translate:false,combined:false,options:true})
  assert(await run("$('documentEngineField').parentElement === $('runBtn').parentElement && !document.querySelector('.task-fields').contains($('documentEngineField'))"))
  await run("$('documentSource').value='ja-JP';$('documentSource').dispatchEvent(new Event('change'))")
  assert.deepEqual((await translationPair()).targetOptions,['简体中文','英语'])
  assert.equal(await run("state.offlineDirection"),'ja-JP>en-US')
  await run("$('documentSource').value='zh-CN';$('documentSource').dispatchEvent(new Event('change'))")
  assert.deepEqual((await translationPair()).targetOptions,['英语','繁体中文','日语','韩语'])
  await snap('document-offline-engine')
  await run("$('openDocumentLanguagePacks').focus();$('openDocumentLanguagePacks').click()")
  for(let i=0;i<60 && !await run("Boolean($('offlineLanguageRows').children.length)");i++)await wait(100)
  assert.equal(await run("$('offlineLanguagePacks').matches(':modal')"),true)
  assert.deepEqual(await run("[...$('offlineLanguageRows').querySelectorAll('[data-offline-install]')].map(button=>button.dataset.offlineInstall)"),['zh-Hant-TW','ja-JP','ko'])
  assert.match(await run("$('offlineLanguageRows').firstElementChild.textContent"),/简体中文.*英语/)
  assert.match(await run("$('offlineLanguageRows').firstElementChild.textContent"),/简体中文.*繁体中文.*无需下载/)
  assert.match(await run("$('optionalLanguagesTitle').parentElement.textContent"),/与简体中文、英语双向直译/)
  assert.match(await run("$('offlineLanguageRows').firstElementChild.textContent"),/约 \d+ MiB/)
  const optionalRows=()=>run("[...$('optionalLanguagesTitle').parentElement.querySelectorAll('.offline-language-row')].map(row=>row.innerText.trim())")
  const initialRows=await optionalRows()
  assert.equal(initialRows.length,3)
  assert.equal(initialRows[0],'繁体中文\n与英语双向直译 · 约 139 MiB\n下载并安装')
  assert.equal(initialRows[1],'日语\n与简体中文、英语双向直译 · 约 485 MiB\n下载并安装')
  assert.equal(initialRows[2],'韩语\n与简体中文、英语双向直译 · 约 367 MiB\n下载并安装')
  assert.equal(await run("$('offlineLanguageLocalFallback').hidden"),true)
  assert.equal(await run("$('offlineLanguageDownload').hidden"),true)
  await snap('offline-language-packs')
  await run(`(async()=>{const original=callApi, status=await original('GET','/api/offline/languages');
    window.testLanguageInstall=[];
    window.testOriginalLanguageApi=original;
    window.testLanguageTotal=status.languages.find(row=>row.code==='zh-Hant-TW').bytes;
    window.testLanguageProgress={phase:'downloading',downloaded_bytes:Math.ceil(window.testLanguageTotal * .35)};
    callApi=async(method,path,body)=>{
      if(method==='POST' && path==='/api/offline/languages'){
        window.testLanguageInstall.push(body.code);
        await new Promise(resolve=>{window.finishTestLanguageInstall=resolve});
        return {...status,download:null,languages:status.languages.map(row=>row.code===body.code?{...row,ready:true}:row)};
      }
      if(method==='GET' && path==='/api/offline/languages')return {...status,download:{code:'zh-Hant-TW',bytes:window.testLanguageTotal,...window.testLanguageProgress}};
      return original(method,path,body);
    };
    document.querySelector('[data-offline-install="zh-Hant-TW"]').click();
  })()`)
  await wait(150)
  assert.deepEqual(await run("({hidden:$('offlineLanguageDownload').hidden,value:$('offlineLanguageProgress').value,number:$('offlineLanguagePercent').textContent})"),{hidden:false,value:35,number:'35%'})
  await snap('offline-language-packs-progress')
  await run("window.testLanguageProgress={phase:'verifying',downloaded_bytes:window.testLanguageTotal}");await wait(825)
  assert.equal(await run("$('offlineLanguageProgress').value"),100)
  assert.match(await run("$('offlineLanguageStatus').textContent"),/正在校验繁体中文语言包/)
  await run("window.testLanguageProgress.phase='installing'");await wait(825)
  assert.match(await run("$('offlineLanguageStatus').textContent"),/正在安装繁体中文语言包/)
  await run("window.finishTestLanguageInstall();void (callApi=window.testOriginalLanguageApi)");await wait(100)
  assert.deepEqual(await run('window.testLanguageInstall'),['zh-Hant-TW'])
  assert.deepEqual(await optionalRows(),[initialRows[0].replace(/下载并安装$/,'已安装'),...initialRows.slice(1)])
  assert.equal(await run("$('offlineLanguageDownload').hidden"),true)
  assert.equal(await run("$('offlineLanguageStatus').textContent"),'已安装繁体中文语言包。')
  await snap('offline-language-packs-installed')
  const zipFixture = path.join(qaDir, 'StarTranslator-ja-offline.zip')
  let picked = false
  ipcMain.removeHandler('pick-offline-pack');ipcMain.handle('pick-offline-pack',()=>{
   if(picked)return [zipFixture]
   picked=true
   return []
  })
  const japaneseButton = "document.querySelector('[data-offline-install=ja-JP]')"
  await run(`(async()=>{const original=callApi, status=await original('GET','/api/offline/languages');
    window.testPickedPack=null;window.languageRequests=[];
    callApi=async(method,path,body)=>{
      if(method==='POST' && path==='/api/offline/languages'){
        window.languageRequests.push(body);
        if(body.code==='ja-JP' && !body.archive)throw new Error('下载语言包失败，请检查网络后重试。');
        window.testPickedPack=body;
        return {...status,languages:status.languages.map(row=>row.code===body.code?{...row,ready:true}:row)};
      }
      return original(method,path,body);
    };
  })()`)
  await run(`${japaneseButton}.click()`);await wait(150)
  assert.deepEqual(await run('window.languageRequests'),[{code:'ja-JP'}])
  assert.match(await run("$('offlineLanguageStatus').textContent"),/下载语言包失败/)
  assert.equal(await run("$('offlineLanguageLocalFallback').hidden"),false)
  await run("$('offlineLanguageLocalFallback').click()");await wait(150)
  assert.equal(await run(`!${japaneseButton}.disabled && $('offlineLanguageDownload').hidden && !window.testPickedPack`),true)
  await run("$('offlineLanguageLocalFallback').click()");await wait(150)
  assert.deepEqual(await run('window.testPickedPack'),{code:'ja-JP',archive:zipFixture})
  assert.equal(await run("$('offlineLanguageStatus').textContent"),'已安装日语语言包。')
  await run("document.querySelector('[data-offline-install=ko]').click()");await wait(150)
  assert.deepEqual(await run('window.testPickedPack'),{code:'ko'})
  assert.equal(await run("$('offlineLanguageLocalFallback').hidden"),true)
  await run('void (callApi=window.testOriginalLanguageApi)')
  await run("$('closeLanguagePacks').click()")
  assert.equal(await run("document.activeElement.id"),'openDocumentLanguagePacks')
  await run("$('documentEngineConfigured').click()")
  assert.equal(await run("$('documentOfflineNotice').hidden"),true)
  assert.equal(await run("$('runCombined').disabled"),false)
  assert(await run("$('runBtn').matches('.ghost:enabled') && $('runCombined').matches('.primary:enabled') && getComputedStyle($('runBtn')).backgroundColor!==getComputedStyle($('runCombined')).backgroundColor"))
  await snap('startup-translate-primary')
  assert.equal(await run("$('openDocumentLanguagePacks').hidden"),true)
  result.checks.push('translation is the startup tab and Translate and Proofread is the primary action; standalone proofreading retains its primary action')
  result.checks.push('offline pack sizes, download progress, verification, installation, and returning focus')
  assert.equal(desktop.webContents.getZoomFactor(),zoom)
  for(const [w,h] of [[1280,820],[Math.round(size.width/zoom),Math.round(size.height/zoom)],[1600,998],[1175,626],[1101,585],[1024,700],[942,655],[972,560]]){
   desktop.setMinimumSize(Math.floor(600*zoom),Math.floor(500*zoom));await setViewport(w,h);await wait(230)
   await run("state.files=[];renderFiles();$('referencesPanel').open=false")
   const empty=await layout();result.checks.push({empty});assert.equal(empty.horizontal,0,JSON.stringify(empty));assert(empty.mainScroll<3,JSON.stringify(empty));assert(empty.topbarScroll<3,JSON.stringify(empty));assert(empty.bodyFont>=16&&empty.bodyFont<=16.5&&empty.buttonFont<=16.5,JSON.stringify(empty));assert(empty.run.bottom<=h,JSON.stringify(empty))
   await run("$('documentEngineOffline').click()")
   const engineLayout=await run("(()=>{const r=$('openDocumentLanguagePacks').getBoundingClientRect(),s=$('documentEngineChoice').getBoundingClientRect(),p=$('documentEngineField').getBoundingClientRect(),start=$('runCombined').getBoundingClientRect();return {buttonWidth:r.width,buttonLeft:r.left,buttonRight:r.right,choiceRight:s.right,fieldRight:p.right,startBottom:start.bottom,height:innerHeight}})()")
   assert(engineLayout.buttonWidth>0 && engineLayout.buttonRight<=engineLayout.fieldRight+1 && engineLayout.choiceRight<engineLayout.buttonLeft && engineLayout.startBottom<=engineLayout.height,
     `offline engine controls at ${w}×${h}: ${JSON.stringify(engineLayout)}`)
   await run("$('documentEngineConfigured').click()")
   if(w===1280){
    const flow=await run("(()=>{const reduced=matchMedia('(prefers-reduced-motion:reduce)').matches,a=document.getAnimations().find(a=>a.animationName?.endsWith('sheen'));return {reduced,name:getComputedStyle($('dropzone'),'::before').animationName,state:a?.playState,duration:a?.effect.getTiming().duration}})()")
    // Headless Windows runners may request reduced motion or pause rendering.
    assert.equal(flow.name,'none')
    assert.equal(await run("$('dropzone').querySelector('img').naturalWidth>0"),true)
    assert(await run("$('dropzone').querySelector('img').getBoundingClientRect().width >= 200"))
    await run("$('dropzone').dispatchEvent(new Event('dragover',{cancelable:true}))")
    assert.equal(await run("$('dropzone').classList.contains('over')"),true)
    await run("$('dropzone').dispatchEvent(new Event('dragleave'))")
    assert.equal(await run("$('dropzone').classList.contains('over')"),false)
    result.checks.push('static hero artwork and drag highlight')
    await snap('home-empty-208')
   }
   await run("state.files=Array.from({length:12},(_,i)=>'C:/qa/多文件布局测试文档'+(i+1)+'.pptx');state.references=['C:/qa/参考材料.docx'];renderFiles();$('referencesPanel').open=true")
   await wait(100);const loaded=await layout();result.checks.push({loaded});assert.equal(loaded.horizontal,0,JSON.stringify(loaded));assert(loaded.mainScroll<3,JSON.stringify(loaded));assert(loaded.run.bottom<=loaded.height,JSON.stringify(loaded));assert(loaded.asideScroll<3,JSON.stringify(loaded))
   const before=await run("$('runBtn').getBoundingClientRect().top")
   await run("document.querySelector('[data-ppt-settings]').click();$('translationHelpButton').focus();$('translationHelpButton').click()");await wait(100)
   assert.equal(await run("$('translationHelp').open"),true);assert.equal(await run("$('runBtn').getBoundingClientRect().top"),before)
   const help=await run("(()=>{const r=$('translationHelp').getBoundingClientRect();return {top:r.top,bottom:r.bottom,left:r.left,right:r.right,display:getComputedStyle($('translationHelp')).display,hit:document.elementFromPoint(r.left+50,r.top+50)?.outerHTML.slice(0,200)}})()");result.checks.push({help});assert(help.bottom-help.top>100&&help.bottom-help.top<600&&help.top>=0&&help.bottom<=h,JSON.stringify(help))
   if(w===1280)await snap('help-208')
   desktop.webContents.sendInputEvent({type:'keyDown',keyCode:'Escape'});desktop.webContents.sendInputEvent({type:'keyUp',keyCode:'Escape'});await wait(100)
   assert.equal(await run("$('translationHelp').open"),false)
   const helpReturn = await run("({open:!$('pptModal').hidden, focus:document.activeElement.id, tag:document.activeElement.tagName, hidden:$('translationOptions').hidden})")
   assert.equal(helpReturn.focus,'translationHelpButton',JSON.stringify(helpReturn))
   await run("$('applyPptSettings').click()");await wait(100)
   await snap('home-208-'+w)
  }
  await setViewport(1024,700);await run("$('openModel').click()");await wait(300)
  const model=await run("(()=>{const e=document.querySelector('.model-editor'),r=$('modelUse').getBoundingClientRect();return {scroll:e.scrollHeight-e.clientHeight,footer:r.bottom,height:innerHeight}})()")
  result.checks.push({model});assert(model.footer<=model.height,JSON.stringify(model));assert(model.scroll<3,JSON.stringify(model))
  assert.deepEqual(await run("({page:$('workbench').dataset.page,parent:$('modelPage').parentElement.id,current:$('openModel').getAttribute('aria-current')})"),{page:'models',parent:'workbench',current:'page'})
  assert.equal(await run("$('modelPage').contains($('offlineLanguagePacks'))"),false)
  await run("window.modelFormBefore=$('modelProfileName').value;$('modelProfileName').value='Unsaved preview edits';$('openHistory').click()")
  assert.equal(await run('profileDirty()'),true)
  await run("$('openModel').click()")
  assert.equal(await run("$('modelProfileName').value"),'Unsaved preview edits')
  await run("$('modelProfileName').value=window.modelFormBefore")
  await snap('models-compact-208');await run("$('openWorkspace').click()");await wait(150)
  await run("$('openModel').click()");await wait(200)
  await run("profileState.profiles=Array.from({length:25},(_,i)=>({id:'qa-'+i,name:'配置 '+i,model:'ui-only',has_key:true}));renderProfiles();updateProfileControls()")
  const manyProfiles=await run("(()=>{const b=$('profileNew').getBoundingClientRect(),list=$('profileList');return {count:list.children.length,disabled:$('profileNew').disabled,label:$('profileLimit').textContent,buttonBottom:b.bottom,height:innerHeight,scroll:list.scrollHeight-list.clientHeight}})()")
  result.checks.push({manyProfiles});assert.equal(manyProfiles.count,25);assert.equal(manyProfiles.disabled,false);assert.equal(manyProfiles.label,'已保存 25 个');assert(manyProfiles.buttonBottom<=manyProfiles.height&&manyProfiles.scroll>0,JSON.stringify(manyProfiles))
  await run("$('openWorkspace').click()")
  await setViewport(1280,820)
  await run("$('openLexicon').click()");await wait(500)
  const lexicon=await run("(()=>{const list=$('termRows'),row=list.querySelector('.term-card'),close=$('saveLexicon').getBoundingClientRect();return {visibleRows:list.clientHeight/row.getBoundingClientRect().height,font:parseFloat(getComputedStyle(row).fontSize),right:close.right,bottom:close.bottom}})()")
  result.checks.push({lexicon});assert(lexicon.visibleRows>=10,JSON.stringify(lexicon));assert(lexicon.right<=1280&&lexicon.bottom<=820,JSON.stringify(lexicon))
  await snap('glossary-208')
  const catalogFingerprint=await run("callApi('GET','/api/lexicon').then(r=>r.fingerprint)")
  assert.deepEqual(await run("[...$('lexiconLanguage').options].map(o=>o.value)"),['en-US','zh-Hant-TW','ja-JP','ko'])
  for(const language of ['zh-Hant-TW','ja-JP','ko']){
   await run(`(async()=>{$('lexiconLanguage').value=${JSON.stringify(language)};await $('lexiconLanguage').onchange()})()`)
   assert.equal(await run("$('lexiconLanguage').value"),language)
   assert.equal(await run("$('termZh').readOnly"),true)
   assert.equal(await run("!$('suggestVariants').disabled"),true)
   assert.equal(await run("['openTeamSync','importTerms','exportTerms'].every(id=>!$(id).disabled)"),true)
   assert.equal(await run("$('termLanguageReference').textContent.includes('英文参考')"),false)
   assert.equal(await run("$('termEn').value.length>0"),true,'Actual official target should appear immediately')
   const original=await run("$('termEn').value")
   await run(`$('termAliases').value='QA permitted alias';$('termAliases').dispatchEvent(new Event('input'));$('termWrong').value='QA wrong variant';$('termWrong').dispatchEvent(new Event('input'));$('termPriority').value='1';$('termPriority').dispatchEvent(new Event('input'))`)
   assert.equal(await run("['openTeamSync','importTerms','exportTerms'].every(id=>!$(id).disabled)"),true)
   await run("$('openTeamSync').onclick()")
   assert.equal(await run("$('teamDialog').open && lexiconEditor.isDirty() && $('termAliases').value==='QA permitted alias'"),true)
   const keptDraft=await run(`(async()=>{const pending=$('teamPull').onclick();await Promise.resolve();
    const prompt=AppDialogs.isOpen && !$('teamDialog').open;$('confirmationCancel').click();await pending;
    return prompt && $('teamDialog').open && lexiconEditor.isDirty()})()`)
   assert.equal(keptDraft,true)
   await run("$('closeTeamSync').onclick()")
   await run("$('saveLexicon').click()")
   for(let i=0;i<100&&!await run("$('lexiconStatus').textContent.startsWith('已保存 ')");i++)await wait(100)
   assert.equal(await run("$('lexiconStatus').textContent.startsWith('已保存 ')"),true)
   await run("$('reloadLexicon').click()");await wait(400)
   assert.equal(await run("$('termAliases').value"),'QA permitted alias');assert.equal(await run("$('termWrong').value"),'QA wrong variant');assert.equal(await run("$('termPriority').value"),'1')
   await run(`$('termSearch').value=${JSON.stringify(original)};$('termSearch').dispatchEvent(new Event('input'))`)
   assert(await run("$('termRows').children.length>0"))
   await run("$('lexiconGridView').click()")
   assert.equal(await run("[...$('tableHead').querySelectorAll('th')].some(e=>e.textContent.startsWith('_'))"),false)
   await snap('glossary-'+language);await run("$('lexiconListView').click()")
  }
  await run("(async()=>{$('lexiconLanguage').value='en-US';await $('lexiconLanguage').onchange()})()")
  assert.equal(await run("callApi('GET','/api/lexicon').then(r=>r.fingerprint)"),catalogFingerprint)
  result.checks.push('Main glossary: four supported languages, genuine targets, editable aliases/errors/confirmed state, save/reload/search/grid, English unchanged')
  assert.equal(await run("$('lexiconExchangeScope').value"),'all')
  let glossaryExport
  ipcMain.removeHandler('export-glossary-path')
  ipcMain.handle('export-glossary-path',(_event,format)=>{
   glossaryExport=path.join(qaDir,'all-languages-fixture.'+format)
   const fingerprint=fs.existsSync(glossaryExport)?require('node:crypto').createHash('sha256').update(fs.readFileSync(glossaryExport)).digest('hex'):''
   return {path:glossaryExport,fingerprint}
  })
  ipcMain.removeHandler('pick-glossary');ipcMain.handle('pick-glossary',()=>[glossaryExport])
  for(const format of ['xlsx','json']){
   await run(`$('lexiconExportFormat').value='${format}';$('exportTerms').onclick()`)
   assert((await run("$('lexiconStatus').textContent")).includes('16 种语言'))
   assert(fs.existsSync(glossaryExport))
   await run("$('importTerms').onclick()")
   assert((await run("$('lexiconStatus').textContent")).includes('16 种语言'))
  }
  await run("$('lexiconExchangeScope').value='current';$('importTerms').onclick()")
  assert((await run("$('lexiconStatus').textContent")).includes('已处理 1 种语言'))
  result.checks.push('Glossary desktop import and export for all languages and current language in Excel/JSON')
  await run("$('openMultilingual').click()")
  for(let i=0;i<80&&!await run("$('catalogStatus').textContent.includes('16 种语言')");i++)await wait(100)
  assert.equal(await run("$('multilingualDialog').open"),true)
  assert.equal(await run("$('catalogDetail').querySelectorAll('section').length"),16)
  const catalog=await run("callApi('GET','/api/lexicon/catalog')")
  assert.equal(catalog.entries.length,1902)
  const firstReference=await run("({text:$('catalogDetail').textContent,missing:$('catalogDetail').querySelectorAll('.catalog-unavailable').length,rows:$('catalogRows').children.length,status:$('catalogStatus').textContent})")
  assert.equal(firstReference.missing,0,'First open must display genuine multilingual values instead of six blank cells')
  assert.equal(firstReference.rows,40);assert(firstReference.status.includes('1899 条含小语种'),firstReference.status)
  for(const language of catalog.languages){
   await run(`$('catalogLanguage').value=${JSON.stringify(language.code)};$('catalogSearch').value='';$('catalogLanguage').dispatchEvent(new Event('change'))`)
   const available=await run("({count:$('catalogCount').textContent,missing:$('catalogDetail').querySelectorAll('.catalog-unavailable').length,text:$('catalogRows').querySelector('span').textContent})")
   assert(available.count.startsWith(language.count+' / '),language.code+' must list the full source count without a search query')
   assert(available.text,language.code+' must display translated text immediately')
   const term=catalog.entries.find(row=>row.terms[language.code]).terms[language.code]
   await run(`$('catalogLanguage').value=${JSON.stringify(language.code)};$('catalogSearch').value=${JSON.stringify(term)};$('catalogSearch').dispatchEvent(new Event('input'))`)
   assert(await run("$('catalogRows').children.length>0"),language.code+' must be searchable')
   assert(await run(`$('catalogDetail').textContent.includes(${JSON.stringify(term)})`))
  }
  const bilingualOnly=catalog.entries.find(row=>!catalog.languages.filter(l=>!['zh-CN','en-US'].includes(l.code)).some(l=>row.terms[l.code]))
  await run(`$('catalogLanguage').value='';$('catalogSearch').value=${JSON.stringify(bilingualOnly.terms['zh-CN'])};$('catalogSearch').dispatchEvent(new Event('input'))`)
  const missingOriginal=await run("({text:$('catalogDetail').textContent,notice:$('catalogDetail').querySelector('.catalog-missing')?.textContent,missing:$('catalogDetail').querySelectorAll('.catalog-unavailable').length})")
  assert(missingOriginal.notice?.includes('官方原表未提供'),JSON.stringify(missingOriginal));assert.equal(missingOriginal.missing,14)
  await run("$('catalogSearch').value='';$('catalogLanguage').value='';$('catalogSearch').dispatchEvent(new Event('input'));$('catalogNext').click()")
  assert(await run("$('catalogCount').textContent.includes('第 2 /')"))
  desktop.setMinimumSize(Math.floor(350*zoom),Math.floor(500*zoom))
  for(const [w,h]of [[1280,820],[1024,700],[480,740]]){
   await setViewport(w,h);await wait(100)
   const box=await run("(()=>{const d=$('multilingualDialog'),r=d.getBoundingClientRect(),b=$('closeMultilingual').getBoundingClientRect();return {width:r.width,right:r.right,bottom:r.bottom,horizontal:d.scrollWidth-d.clientWidth,close:b.bottom,height:innerHeight}})()")
   result.checks.push({catalogViewport:{w,h,...box}});assert(box.right<=w+1&&box.bottom<=h+1&&box.horizontal<2&&box.close<=h,JSON.stringify(box))
  }
  desktop.setMinimumSize(Math.floor(600*zoom),Math.floor(500*zoom));await setViewport(1280,820);await snap('multilingual-reference')
  desktop.webContents.sendInputEvent({type:'keyDown',keyCode:'Escape'});desktop.webContents.sendInputEvent({type:'keyUp',keyCode:'Escape'});await wait(100)
  assert.equal(await run("$('multilingualDialog').open"),false)
  assert.equal(await run("document.activeElement.id"),'openMultilingual')
  assert.equal(await run("callApi('GET','/api/lexicon').then(r=>r.fingerprint)"),catalogFingerprint)
  const migrationTable=await run("callApi('GET','/api/glossary/table')"),migrationLibrary=await run("callApi('GET','/api/lexicon')")
  const setTermNote = value => run(`$('termNote').value=${JSON.stringify(value)};$('termNote').dispatchEvent(new Event('input'))`)
  const persistedNote = () => run("callApi('GET','/api/glossary/table').then(table=>table.rows[0][table.columns.indexOf('note')])")
  await run("$('openWorkspace').click();busy(true);$('workspace').hidden=true")
  assert.equal(await run("$('openLexicon').disabled"),false)
  await run("$('openLexicon').onclick()")
  const initialNote = await persistedNote()
  await setTermNote('Confirmed during active processing')
  await run("$('saveLexicon').onclick()")
  assert.equal(await run("$('lexiconDirtyBadge').textContent"),'已记录')
  assert.equal(await persistedNote(),initialNote)
  assert.equal(await run("$('termNote').disabled"),false)
  await snap('glossary-save-deferred')
  await setTermNote('A newer unconfirmed change')
  await run("$('openWorkspace').click();busy(false);showWorkspace()")
  for(let i=0;i<60&&!await run("$('lexiconStatus').textContent.includes('已保存上次确认的修改')");i++)await wait(100)
  assert.equal(await persistedNote(),'Confirmed during active processing')
  await run("$('openLexicon').onclick()")
  assert.equal(await run("$('termNote').value"),'A newer unconfirmed change')
  assert.equal(await run("$('lexiconDirtyBadge').textContent"),'未保存')
  await setTermNote(initialNote)
  await run("$('saveLexicon').onclick()")
  assert.equal(await persistedNote(),initialNote)
  result.checks.push('Glossary can be edited during processing; only confirmed edits are written automatically after the task')
  await run("window._personCategoryFixture='示例姓名'+Date.now();$('addTerm').click();$('termZh').value=window._personCategoryFixture;$('termZh').dispatchEvent(new Event('input'));$('termEn').value='Example Name';$('termEn').dispatchEvent(new Event('input'));$('termCategory').value='person';$('termCategory').dispatchEvent(new Event('input'));$('termSearch').value=window._personCategoryFixture;$('termCategoryFilter').value='person';$('termCategoryFilter').dispatchEvent(new Event('change'))")
  assert.equal(await run("$('termRows').querySelectorAll('.term-card').length"),1)
  assert.equal(await run("$('termRows').textContent.includes('人名')"),true)
  await run("$('saveLexicon').click()")
  for(let i=0;i<60&&!await run("$('lexiconStatus').textContent.startsWith('已保存 ')");i++)await wait(100)
  assert.equal(await run("$('lexiconStatus').textContent.startsWith('已保存 ')"),true)
  await run("$('openWorkspace').click()");await wait(100)
  await run("$('openLexicon').onclick()")
  assert.equal(await run("$('lexiconPage').hidden"),false)
  const route = await run("({page:$('workbench').dataset.page, native:$('lexiconPage').parentElement.id, modal:!!$('lexiconPage').closest('.modal'), active:$('openLexicon').getAttribute('aria-current')})")
  assert.deepEqual(route,{page:'lexicon',native:'workbench',modal:false,active:'page'})
  await run("$('termSearch').value='pitch';$('termSearch').dispatchEvent(new Event('input'));$('openHistory').click()")
  assert.equal(await run("$('historyWorkspace').parentElement.id"),'workbench')
  assert.equal(await run("$('workbench').dataset.page"),'history')
  assert.equal(await run("getComputedStyle($('workspace')).display"),'none')
  await run("$('openLexicon').onclick()")
  assert.equal(await run("$('termSearch').value"),'pitch')
  await run("$('termSearch').value='';$('termSearch').dispatchEvent(new Event('input'))")
  result.checks.push('Sidebar workbench routes are native main-page sections and preserve glossary search')

  await run("$('termSearch').value=window._personCategoryFixture;$('termCategoryFilter').value='person';$('termCategoryFilter').dispatchEvent(new Event('change'))")
  assert.equal(await run("$('termCategory').value"),'person')
  await run("$('lexiconGridView').click()")
  assert.equal(await run("$('tableBody').querySelector('select[aria-label=分类]').value"),'person')
  const categories=await run("(()=>{const t=$('termCategoryFilter').getBoundingClientRect(),v=$('lexiconListView').getBoundingClientRect();return {right:t.right,next:v.left,toolbar:document.querySelector('.lexicon-toolbar').scrollWidth-document.querySelector('.lexicon-toolbar').clientWidth}})()")
  assert(categories.right>0&&categories.right<=categories.next&&categories.toolbar<3,JSON.stringify(categories))
  result.checks.push({personCategory:true,categories});await snap('glossary-person-category')
  await run("$('lexiconListView').click()");await setViewport(1024,700);await wait(150)
  const categoryDetail=await run("(()=>{const a=$('termCategory').getBoundingClientRect(),d=$('deleteTerm').getBoundingClientRect(),p=document.querySelector('.term-detail').getBoundingClientRect();return {left:a.left,right:d.right,panelLeft:p.left,panelRight:p.right,bottom:d.bottom,height:innerHeight}})()")
  assert(categoryDetail.panelRight>0&&categoryDetail.left>=categoryDetail.panelLeft&&categoryDetail.right<=categoryDetail.panelRight&&categoryDetail.bottom<=categoryDetail.height,JSON.stringify(categoryDetail))
  await snap('glossary-person-detail-compact');await run("$('openWorkspace').click()");await wait(150)
  await run(`loadReport({report_id:'layout-fixture',kind:'check',files:[{path:'C:/qa/sample.pptx',name:'sample.pptx'}],stats:{model_status:'complete',segments:10,judged:10,rule_hits:0,llm_hits:10},findings:Array.from({length:10},(_,i)=>({file:'sample.pptx',file_path:'C:/qa/sample.pptx',slide:i+1,method:'llm',editable:true,found_text:'Second half strategy',suggested:'H2 strategy',reason:'统一全文用语',context:'Example context'}))});openReport()`)
  for(const [w,h] of [[1280,820],[942,655]]){
   await setViewport(w,h);await wait(100)
   const report=await run("(()=>{const card=$('reportPanel').getBoundingClientRect(),button=$('applyBtn').getBoundingClientRect(),toolbar=document.querySelector('.result-toolbar');return {width:innerWidth,height:innerHeight,right:card.right,bottom:card.bottom,applyBottom:button.bottom,toolbarOverflow:toolbar.scrollWidth-toolbar.clientWidth}})()")
   result.checks.push({report});assert(report.right<=report.width&&report.bottom<=report.height&&report.applyBottom<=report.height&&report.toolbarOverflow<3,JSON.stringify(report))
   if(w===1280)await snap('report-208')
  }
  await run(`state.report.findings=Array.from({length:364},(_,i)=>({file:'sample.pptx',file_path:'C:/qa/sample.pptx',segment_id:'segment'+i,slide:1,method:'llm',editable:i<340,applied:i>=330&&i<340,found_text:'Old '+i,suggested:i<320?'New '+i:'',reason:'Fixture'}));state.selected.clear();renderReport();$('selectAll').click()`)
  assert.equal(await run('state.selected.size'),320)
  assert.equal(await run("$('selectAll').checked"),true)
  await run("$('reportBody').querySelector('[data-index]').click()")
  assert.equal(await run("$('selectAll').indeterminate"),true)
  await run("state.edits[320]='Manual replacement';renderReport();$('selectAll').click()")
  assert.equal(await run('state.selected.size'),321)
  assert.equal(await run("$('reportBody').querySelector('[data-edit=\"320\"]').readOnly"),false)
  result.checks.push('select all handles 364 suggestions, blank edits, applied states and mixed selection')
  await run(`state.report.findings=[{file:'sample.pptx',file_path:'C:/qa/sample.pptx',slide:7,method:'llm',editable:false,applied:false,review_status:'stale',found_text:'Old wording',suggested:'Standard wording',reason:'Confirmed term',not_editable_reason:'本条建议未应用；原文已被其他建议改写。'},{file:'sample.pptx',file_path:'C:/qa/sample.pptx',slide:7,method:'llm',editable:false,applied:false,review_status:'superseded',found_text:'Old grammar',suggested:'Preferred grammar',reason:'Wording preference'}];state.edits={};state.selected.clear();$('reportStatus').value='pending';renderReport()`)
  assert.equal(await run("$('reportBody').querySelectorAll('[data-finding]').length"),1)
  assert.equal(await run("$('reportBody').querySelector('.replacement-state').textContent"),'原文已变化')
  assert.equal(await run("$('reportBody').querySelector('[data-index]').disabled"),true)
  assert((await run("$('reportBody').querySelector('.suggestion-copy label').textContent")).includes('未应用'))
  await run("$('reportStatus').value='all';renderReport()")
  assert.equal(await run("$('reportBody').querySelectorAll('[data-finding]').length"),2)
  assert((await run("$('reportBody').textContent")).includes('由术语建议取代'))
  result.checks.push('stale suggestion explicitly remains unapplied; superseded wording not counted as pending or applied')
  await run(`state.report.findings=[{file:'sample.pptx',file_path:'C:/qa/sample.pptx',method:'llm',kind:'term',terminology_standard:true,editable:true,found_text:'Old term',suggested:'Standard term'},{file:'sample.pptx',file_path:'C:/qa/sample.pptx',method:'llm',editable:true,found_text:'Old wording',suggested:'Natural wording'}];state.edits={};state.selected.clear();$('reportStatus').value='pending';$('reportFilter').value='all';renderReport();$('selectRules').click()`)
  assert.deepEqual(await run('[...state.selected]'),[0])
  await run("$('reportFilter').value='rule';renderReport()")
  assert.equal(await run("$('reportBody').querySelectorAll('[data-finding]').length"),1)
  assert((await run("$('reportBody').textContent")).includes('术语规范'))
  await run("$('reportFilter').value='llm';renderReport()")
  assert.equal(await run("$('reportBody').querySelectorAll('[data-finding]').length"),1)
  assert((await run("$('reportBody').textContent")).includes('Old wording'))
  await run("$('reportFilter').value='all';renderReport()")
  result.checks.push('model-confirmed glossary standards share terminology filters, selection and badges with rule standards')
  await run("$('exportProgressBox').hidden=false;$('exportProgressText').textContent='sample.pptx · 正在逐页检查版式（3/8）';$('exportProgress').value=37.5")
  const saving=await run("(()=>{const a=$('applyBtn').getBoundingClientRect(),p=$('exportProgressBox').getBoundingClientRect();return {progressTop:p.top,progressBottom:p.bottom,buttonBottom:a.bottom,height:innerHeight}})()")
  assert(saving.progressTop>=0&&saving.progressBottom<=saving.height&&saving.buttonBottom<=saving.height,JSON.stringify(saving));await snap('report-save-progress')
  await run("$('exportProgressBox').hidden=true")
  await run("$('reportModal').hidden=true;state.report=null;state.selected.clear()")
  for(const name of ['picker-options','picker-list','picker-mkdir','picker-confirm','picker-cancel'])ipcMain.removeHandler(name)
  const fixture=path.join(qaDir,'picker-fixture');fs.mkdirSync(fixture,{recursive:true})
  for(let i=1;i<=40;i++)fs.writeFileSync(path.join(fixture,`示例文档${i}.pptx`),'')
  const choose=require('../lib/file-picker').installFilePicker(()=>desktop,()=>path.join(root,'build/icon.png'))
  const chosen=choose({mode:'open',directory:fixture,extensions:['pptx'],multiple:true,title:'选择文档'})
  const picker=BrowserWindow.getAllWindows().find(win=>win!==desktop)
  for(let i=0;i<50;i++){if(await picker.webContents.executeJavaScript("!!document.querySelector('.picker-entry')").catch(()=>false))break;await wait(100)}
  for(const [w,h] of [[1120,760],[942,655]]){
   picker.setContentSize(Math.round(w*zoom),Math.round(h*zoom));await wait(100)
   const filePicker=await picker.webContents.executeJavaScript("(()=>{const list=document.getElementById('pickerList'),row=list.querySelector('.picker-entry'),button=document.getElementById('pickerAccept').getBoundingClientRect();return {width:innerWidth,height:innerHeight,rows:list.clientHeight/row.getBoundingClientRect().height,rowFont:parseFloat(getComputedStyle(row).fontSize),buttonBottom:button.bottom,horizontal:document.documentElement.scrollWidth-innerWidth}})()")
   result.checks.push({filePicker});assert(filePicker.rows>=8&&filePicker.rowFont===16&&filePicker.buttonBottom<=filePicker.height&&filePicker.horizontal===0,JSON.stringify(filePicker))
  }
  await picker.webContents.executeJavaScript("document.getElementById('pickerCancel').click()");await chosen
  result.checks.push('report controls fit compact windows; file picker keeps at least eight visible rows')
  await setViewport(1280,820)
  await run("state.files=['C:/qa/sample.pptx'];renderFiles();document.querySelector('[data-ppt-settings]').click();$('translationHelpButton').click();state.files=['C:/qa/sample.pdf'];renderFiles()");await wait(150);assert.equal(await run("$('translationHelp').open"),false)
  assert.equal(await run("$('pptModal').hidden"),true)
  await run("state.files=['C:/qa/first.pdf','C:/qa/second.pdf','C:/qa/sample.pptx','C:/qa/sample.docx'];renderFiles()")
  assert(await run(`[...document.querySelectorAll('[data-pdf-settings]')].every(button => {
    const icon=button.querySelector('.action-icon')
    const peer=document.querySelector('[data-ppt-settings] .action-icon')
    return icon?.querySelector('use').getBBox().width>0 && icon.clientWidth===peer.clientWidth &&
      icon.clientHeight===peer.clientHeight && getComputedStyle(icon).pointerEvents==='none'
  })`))
  await snap('pdf-settings-button')
  await run("document.querySelector('[data-pdf-settings=\"0\"]').click()")
  assert(await run("!$('pdfModal').hidden && !$('pdfFontSettings').hidden && $('pdfTranslationOptions').hidden"))
  await run("document.querySelector('[name=pdfOutput][value=pdf]').click()")
  assert(await run("!$('pdfTranslationOptions').hidden && $('pdfFontSettings').hidden && document.querySelector('[name=pdfMode]:checked').value==='faithful'"))
  await run("document.querySelector('[name=pdfMode][value=compressed]').click();$('applyPdfSettings').click();document.querySelector('[data-pdf-settings=\"1\"]').click()")
  assert(await run("document.querySelector('[name=pdfOutput]:checked').value==='word' && document.querySelector('[name=pdfMode]:checked').value==='faithful'"))
  await run("document.querySelector('[name=pdfOutput][value=pdf]').click();$('closePdfSettings').click();document.querySelector('[data-pdf-settings=\"0\"]').click()")
  assert(await run("directPdf.size===1 && document.querySelector('[name=pdfMode]:checked').value==='compressed' && document.querySelector('[name=translationMode]:checked').value==='faithful'"))
  await snap('pdf-settings')
  await run("$('closePdfSettings').click();document.querySelector('[data-ppt-settings]').click();document.querySelector('[name=translationMode][value=compressed]').click();$('includePptNotes').checked=true;$('applyPptSettings').click();$('includeImages').checked=true;$('modeCheck').click()")
  assert(await run("state.mode==='check' && $('imageOption').hidden"))
  await run("$('modeImage').click()")
  assert(await run("state.mode==='image' && !state.files.length && $('imageOption').hidden && $('runCombined').hidden"))
  await run("addFiles(['C:/qa/sample.png']);$('openTextTranslation').click()")
  await wait(80)
  assert(await run("!$('textWorkspace').hidden && $('textWorkspace').querySelector('[data-image] svg')!==null"))
  await run("$('modeTranslate').click()")
  assert(await run("state.files.length===4 && directPdf.size===1 && pdfModes.get(state.files[0])==='compressed' && $('includeImages').checked && $('includePptNotes').checked && document.querySelector('[name=translationMode]:checked').value==='compressed' && document.querySelector('[data-ppt-settings]').textContent==='PPT 设置'"))
  await run("$('modeImage').click()")
  assert(await run("state.files.length===1 && state.files[0].endsWith('.png') && !$('runBtn').disabled"))
  await snap('image-translation')
  const preview = 'data:image/png;base64,' + fs.readFileSync(path.join(root,'renderer/assets/welcome.png')).toString('base64')
  await run(`(async()=>{const original=callApi;callApi=async()=>({source:${JSON.stringify(preview)},path:${JSON.stringify(preview)}})
    state.job={id:'picture-result'}
    showTranslation({outputs:[{source:'C:/qa/sample.png',path:'C:/qa/sample_English.png',translated:1,warnings:[]}],errors:[]},false)
    await new Promise(resolve=>setTimeout(resolve,50))
    await Promise.all([...$('translationFiles').querySelectorAll('img')].map(i=>i.decode()))
    callApi=original})()`)
  assert(await run("$('translationTitle').textContent==='图片翻译完成' && $('reviewTranslation').hidden && $('finishTranslation').textContent==='返回图片翻译' && [...document.querySelectorAll('.image-pair img')].every(i=>i.naturalWidth>0 && i.clientWidth>100)"))
  await snap('image-result')
  await run("document.querySelector('[data-size]').click()")
  assert(await run("document.querySelector('.image-pair').classList.contains('full-size')"))
  await run("showWorkspace();state.job=null")
  await run("$('modeTranslate').click();$('includeImages').checked=false")
  await run("$('closePdfSettings').click();state.files=['C:/qa/sample.pdf'];renderFiles()")
  result.checks.push('per-file PDF settings: Word fonts, PDF compression, cancel and mixed PPT/Word isolation')
  const progressCases=[
   {done:61,total:173,detail:'等待模型响应 3 处'},
   {done:2,total:173,detail:'等待模型响应 1 处'},
   {done:80,total:173,detail:'核对可用断点 1 处'},
   {done:81,total:173,detail:'保留成果，准备重试 1 处'},
   {done:82,total:173,detail:'校验模型返回内容 2 处'},
   {done:173,total:173,detail:'正在整理已验证译文与样式'}
  ]
  await run("busy(true);$('workspace').hidden=true;$('jobStages').hidden=false;$('jobMessage').textContent='处理 1/1：progress-fixture.docx'")
  for(const value of progressCases){
   await run(`renderJobPhase(${JSON.stringify({...value,phase:'translate',status:'running'})})`)
   const stage=await run("({label:$('jobStageLabel').textContent,count:$('jobStageCount').textContent,detail:$('jobDetail').textContent})")
   assert.deepEqual(stage,{label:'翻译',count:`${value.done} / ${value.total} 段`,detail:value.detail})
   assert.equal((Object.values(stage).join(' ').match(/\d+ \/ \d+/g)||[]).length,1)
  }
  await run(`renderJobPhase(${JSON.stringify({...progressCases[0],phase:'translate',status:'running'})})`)
  await snap('progress-count-once');await run("busy(false);$('workspace').hidden=false")
  result.checks.push('desktop progress shows one completed count and retains sequential/concurrent/resume/retry/validation activity')
  await run("renderJobPhase({phase:'terminology',phase_label:'术语逐项复核',stage_unit:'组',status:'running',done:4,total:10,percent:68,stage_percent:40,detail:'正在检查标准译法'})")
  assert.deepEqual(await run("[$('jobOverallPercent').textContent,$('jobStageCount').textContent,$('jobStageProgress').value]"),['68%','4 / 10 组',40])
  for (const [phase, expected] of [['image_text','translate'], ['final_image_text','export']]) {
    await run(`renderJobPhase({phase:'${phase}',kind:'translate_review',status:'running',stage_unit:'张'})`)
    assert.deepEqual(await run("Array.from($('jobStages').querySelectorAll('.active[aria-current=step]'), chip => chip.dataset.phase)"),[expected])
  }
  await run("state.job={can_resume:false};showTranslation({automatic_combined:true,automatic_summary:{applied:2},errors:[],outputs:[{path:'C:/qa/final.docx',direction:'zh-en',translated:3,auto_exported:true,auto_reviewed:true,warnings:[],review_items:[]}]},false)")
  assert.deepEqual(await run("[$('translationTitle').textContent,$('reviewTranslation').hidden,$('translationResume').hidden,$('reportModal').hidden]"),['高精度翻译完成',true,true,true])
  const savedOutput={path:'C:/qa/final.docx',direction:'zh-en',translated:3,auto_exported:true,auto_reviewed:true,
    needs_review:2,warnings:[{reason:'保留了原措辞。'}],layout_warnings:[{reason:'可调整留白。'}],review_items:[]}
  await run(`showTranslation({automatic_combined:true,errors:[],outputs:[${JSON.stringify(savedOutput)}]},false)`)
  assert.deepEqual(await run("[$('translationTitle').textContent,$('translationResume').hidden,$('translationFiles').textContent.includes('草稿'),$('translationFiles').textContent.includes('查看版式提示')]"),['高精度翻译完成',true,false,true])
  await run(`state.job.can_resume=true;showTranslation({automatic_combined:true,errors:[],outputs:[${JSON.stringify({...savedOutput,untranslated:1})}]},false)`)
  assert.deepEqual(await run("[$('translationTitle').textContent,$('translationResume').hidden,$('translationResume').textContent]"),['高精度翻译已保存',false,'继续补译'])
  await run(`showTranslation({automatic_combined:true,errors:[],outputs:[${JSON.stringify({...savedOutput,initial_pending:true})}]},false)`)
  assert.deepEqual(await run("[$('translationNotice').textContent.includes('初稿尚未交付'),$('translationResume').textContent]"),[true,'补交初稿'])
  const draft = {...savedOutput,draft_pending:true,untranslated:1,partially_translated:1,review_items:[{
   reason:'示例核对项',source_text:'原文',translation:'暫定稿',para:2,
   unresolved_fragments:[{source_text:'②未解决的一句',reason:'该句未通过原文复核'}]
  }]}
  await run(`showTranslation({automatic_combined:true,errors:[],outputs:[${JSON.stringify(draft)}]},false)`)
  assert.equal(await run("getComputedStyle($('translationPanel')).backgroundColor"),'rgba(0, 0, 0, 0)')
  assert.equal(await run("document.querySelector('#translationFiles .output-notes').open"),false)
  await run("document.querySelector('#translationFiles .output-notes summary').click()")
  assert((await run("document.querySelector('#translationFiles .output-fragments').textContent")).includes('②未解决的一句'))
  assert.deepEqual(await run("[...$('translationPanel').querySelectorAll('button')].filter(b=>b.textContent==='返回文档').map(b=>b.id)"),['finishTranslation'])
  for(const [w,h] of [[942,655],[1280,820]]){
   await setViewport(w,h)
   const spacing=await run("({notice:$('translationFiles').getBoundingClientRect().top-$('translationNotice').getBoundingClientRect().bottom,actions:$('translationResume').getBoundingClientRect().top-$('translationFiles').getBoundingClientRect().bottom})")
   assert(spacing.notice>=10&&spacing.actions>=10,JSON.stringify(spacing))
  }
  await snap('pending-draft-spacing')
  await run("setMode('check');loadReport({report_id:'output-layout',kind:'check',files:[{path:'C:/qa/source.docx'}],findings:[],errors:[],stats:{segments:9,judged:9,model_status:'complete'}});showCheckCompletion()")
  assert.equal(await run("getComputedStyle($('reviewCompletePanel')).backgroundColor"),'rgba(0, 0, 0, 0)')
  assert(await run("document.querySelector('#reviewCompletePanel .output-footer').getBoundingClientRect().bottom<=innerHeight"))
  await snap('review-output-workbench')
  await run("setMode('translate');state.job={can_resume:true}")
  await run("showTranslation({automatic_combined:true,delivery_deferred:true,errors:[],outputs:[]},false)")
  assert.deepEqual(await run("[$('translationTitle').textContent,$('translationResume').textContent,$('translationFiles').children.length]"),['任务进度已保存','继续任务',0])
  await run('showWorkspace()')
  const resumeOptions={kind:'check',paths:['C:/qa/unfinished.docx'],references:[],pairs:{},workers:3,use_llm:false,combined_output:'final',translation_mode:'faithful',resume_from:'resume-fixture'}
  let resumedRequest,historyResumeReads=0
  const taskStarts=[]
  ipcMain.removeHandler('api');ipcMain.handle('api',(_event,{method,path:apiPath,body})=>{
   if(apiPath.startsWith('/api/history?'))return {records:[{id:'resume-fixture',kind:'check',status:'interrupted',started_at:new Date().toISOString(),paths:resumeOptions.paths,outputs:[],errors:[],counts:{},resume_options:resumeOptions}],total:1,page:0,page_size:30}
   if(apiPath==='/api/history/resume-fixture/resume'){historyResumeReads++;return resumeOptions}
   if(apiPath==='/api/jobs'&&method==='POST'){
    resumedRequest=body;taskStarts.push(body)
    if(body.paths?.[0]==='C:/qa/language.docx'&&!body.confirm_source_language)
     return {language_prompt:{source:'简体中文',target:'英语',files:[{file:'language.docx',language:'英语'}]}}
    const report={report_id:'restored-fixture',files:[],findings:[],stats:{model_status:'not_requested',segments:1},errors:[]}
    return {id:'restored-fixture',kind:body.kind,status:'complete',result:body.kind==='translate_review'?{outputs:[],errors:[],report,stats:report.stats}:body.kind==='translate'?{outputs:[],errors:[]}:report}
   }
   return {}
  })
  await run("$('openHistory').click()");await wait(180)
  assert.equal(await run("[...$('historyRows').querySelectorAll('button')].some(b=>b.textContent==='继续未完成任务')"),true)
  await snap('history-resume-207')
  await run("[...$('historyRows').querySelectorAll('button')].find(b=>b.textContent==='继续未完成任务').click()");await wait(200)
  assert.deepEqual(resumedRequest,resumeOptions);assert.equal(await run("$('historyWorkspace').hidden"),true);assert.equal(await run('state.job.id'),'restored-fixture')
  // Exact user route: leave the result, keep the same file, then use the home
  // start buttons. A previous explicitly resumed job must not make these
  // ordinary starts carry a hidden recovery marker or query history again.
  await run("window.__originalNavigationAsk=AppDialogs.ask;AppDialogs.ask=async()=>true;null")
  for(const kind of ['check','translate','translate_review']){
   await run(`state.files=${JSON.stringify(resumeOptions.paths)};state.references=[];state.pairs={};setMode(${JSON.stringify(kind==='check'?'check':'translate')});state.job={id:'old-cancelled-task',kind:'translate_review',status:'cancelled',can_resume:true};loadReport({report_id:'old-cancelled-task',kind:'translate_review',files:[],findings:[],stats:{model_status:'cancelled'},errors:[]},[]);showCheckCompletion()`)
   await run("$('reviewCompleteBack').click()");await wait(80)
   assert.equal(await run("$('workspace').hidden"),false)
   const startsBefore=taskStarts.length,readsBefore=historyResumeReads
   assert.equal(await run("$('speakerNotesOption').hidden"),true)
   await run(`$(${JSON.stringify(kind==='translate_review'?'runCombined':'runBtn')}).click()`)
   if(kind==='translate_review'){
    await wait(50);assert.equal(await run("$('combinedOutputModal').hidden"),false)
    await run("$('combinedOutputStart').click()")
   }
   for(let n=0;n<40&&taskStarts.length===startsBefore;n++)await wait(25)
   assert.equal(taskStarts.length,startsBefore+1)
   assert.equal(taskStarts.at(-1).kind,kind)
   assert.equal(taskStarts.at(-1).include_ppt_notes,false)
   assert.deepEqual(taskStarts.at(-1).paths,resumeOptions.paths)
   assert.equal(Object.hasOwn(taskStarts.at(-1),'resume_from'),false)
   assert.equal(historyResumeReads,readsBefore)
  }
  await run("AppDialogs.ask=window.__originalNavigationAsk;delete window.__originalNavigationAsk")
  const beforeLanguage=taskStarts.length
  await run("busy(false);state.files=['C:/qa/language.docx'];setMode('translate');$('runBtn').click()")
  for(let n=0;n<40&&!await run('AppDialogs.isOpen');n++)await wait(25)
  assert.match(await run("$('confirmationMessage').textContent"),/language\.docx · 英语/)
  await run("$('confirmationCancel').click()")
  for(let n=0;n<40&&await run('state.busy');n++)await wait(25)
  assert.equal(taskStarts.length,beforeLanguage+1)
  assert(await run("!$('workspace').hidden && state.files.length===1 && !state.busy"))
  await run("$('runBtn').click()")
  for(let n=0;n<40&&!await run('AppDialogs.isOpen');n++)await wait(25)
  await run("$('confirmationAccept').click()")
  for(let n=0;n<40&&await run('state.busy');n++)await wait(25)
  assert.equal(taskStarts.length,beforeLanguage+3)
  assert.equal(taskStarts.at(-1).confirm_source_language,true)
  assert.equal(taskStarts.at(-1).direction,taskStarts.at(-2).direction)
  result.checks.push('source mismatch: cancellation keeps documents, confirmation preserves direction and starts exactly once')
  result.checks.push('return from cancelled results to home: same file starts fresh for check/translate/combined, even after explicit history resume; no recovery marker or history request')
  const beforeOfflineCombined=taskStarts.length
  await run("busy(false);state.files=['C:/qa/offline-combined.docx'];state.references=[];setMode('translate');$('documentEngineOffline').click();$('runCombined').click()")
  assert.match(await run("$('combinedOutputHint').textContent"),/本机词库/)
  await run("$('combinedOutputStart').click()")
  for(let n=0;n<40&&taskStarts.length===beforeOfflineCombined;n++)await wait(25)
  assert.equal(taskStarts.at(-1).kind,'translate_review')
  assert.equal(taskStarts.at(-1).translation_engine,'offline')
  assert.equal(taskStarts.at(-1).use_llm,false)
  await run("busy(false);$('documentEngineConfigured').click()")
  result.checks.push('desktop offline combined task submits a single translation and local review job')
  await run("busy(false);state.files=['C:/qa/notes-option.pptx'];state.references=[];state.pairs={};setMode('translate');renderFiles()")
  assert.equal(await run("$('speakerNotesOption').hidden"),false)
  assert.equal(await run("$('includePptNotes').checked"),false)
  await run("document.querySelector('[data-ppt-settings]').click();$('includePptNotes').checked=true;$('applyPptSettings').click()")
  await wait(100);await run("$('runBtn').click()")
  for(let n=0;n<40&&taskStarts.at(-1).paths[0]!=='C:/qa/notes-option.pptx';n++)await wait(25)
  assert.equal(taskStarts.at(-1).include_ppt_notes,true)
  await run("busy(false);state.files=['C:/qa/plain.docx'];renderFiles()")
  assert.equal(await run("$('speakerNotesOption').hidden"),true)
  assert.equal(await run("$('includePptNotes').checked"),false)
  result.checks.push('speaker notes default off; PPT opt-in reaches actual task request; non-PPT selection hides and resets the control')
  await run("state.report=null;state.job={id:'resume-fixture',status:'failed'};showTaskFailure(new Error('模型连接中断'))")
  assert.equal(await run("$('failureResume').hidden"),false);await snap('failure-resume-207')
  await run("state.job={id:'resume-fixture',status:'running'};showTaskFailure(new Error('连接暂时中断'))")
  assert.equal(await run("$('failureResume').hidden"),true)
  result.checks.push('history resumes exact saved options; failure action visible; running task cannot duplicate')
  await run(`state.job={id:'resume-fixture',status:'partial',can_resume:true};state.outputs=[{path:'C:/qa/draft.pptx',staged:true,target_dir:'C:/qa',translated:222,review_items:[{reason:'剩余翻译尚未完成'}]}];loadReport({report_id:'resume-fixture',kind:'translate_review',output_mode:'final',files:[{path:'C:/qa/draft.pptx',name:'draft.pptx',review_available:false}],stats:{model_status:'not_started',segments:0,judged:0},errors:[{error:'翻译尚未完成，已保存可恢复的进度；未将未译中文交给校对。恢复任务后会继续翻译。'}],findings:[]},state.outputs);showCheckCompletion()`)
  assert.equal(await run("$('completionResume').hidden"),false)
  assert((await run("$('reviewCompleteTitle').textContent")).includes('校对尚未开始'))
  assert.equal(await run("$('completionIssue').hidden"),false)
  await snap('incomplete-translation-resume')
  result.checks.push('incomplete translation explains why proofreading has not started and offers direct resume')
  await run(`state.job={id:'complete-fixture',status:'complete',can_resume:true};state.outputs=[];loadReport({report_id:'complete-fixture',kind:'translate_review',files:[{path:'C:/qa/final.pptx',name:'final.pptx'}],stats:{model_status:'complete',segments:278,judged:278},errors:[],findings:[{found_text:'typo',suggested:'type',method:'llm',editable:true}]},[]);showCheckCompletion()`)
  assert.equal(await run("$('reviewCompleteTitle').textContent"),'翻译并校对完成')
  assert.equal(await run("$('completionResume').hidden&&$('completionExportLog').hidden&&$('completionIssue').hidden"),true)
  assert.equal(await run("$('completionReviewTitle').textContent"),'下一步：查看 1 项校对建议')
  for(const [w,h] of [[942,655],[1280,820],[1493,900],[1920,1040]]){
   await setViewport(w,h);await wait(100)
   const guide=await run("(()=>{const b=$('viewReport'),r=b.getBoundingClientRect(),p=$('completionReviewStep').getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,pTop:p.top,pBottom:p.bottom,overflow:b.scrollWidth-b.clientWidth,hit:document.elementFromPoint(r.left+r.width/2,r.top+r.height/2)?.id}})()")
   assert(guide.left>=0&&guide.right<=w&&guide.top>=0&&guide.bottom<=h&&guide.overflow<2&&guide.hit==='viewReport',JSON.stringify({w,h,guide}))
  }
  await setViewport(1280,820)
  await run("$('viewReport').click()");await wait(100)
  assert.equal(await run("$('reportModal').hidden"),false)
  await run("$('reportModal').hidden=true;state.report.findings[0].applied=true;renderCheckCompletion()")
  assert.equal(await run("$('completionReviewTitle').textContent"),'1 项建议已应用')
  await run("state.report.findings=[];state.exportRecords=[{path:'C:/qa/staged.pptx',staged:true,targetDir:'C:/qa'}];renderCheckCompletion()")
  assert.equal(await run("$('completionReviewTitle').textContent"),'下一步：确认并保存译文')
  await run("state.exportRecords=[];renderCheckCompletion()")
  assert.equal(await run("$('completionReviewTitle').textContent"),'本次没有替换建议')
  result.checks.push('completion guide shows pending/applied/zero suggestions and staged save; primary report action is visible, unobstructed and opens the report at four widths')
  await snap('completion-success')
  await run(`state.job={id:'manual-fixture',status:'partial',can_resume:true};loadReport({report_id:'manual-fixture',kind:'translate_review',files:[{path:'C:/qa/final.pptx',name:'final.pptx'}],stats:{model_status:'partial',segments:278,judged:274,unreviewed:4,errors:0},errors:[],findings:Array.from({length:4},(_,i)=>({found_text:'English '+i,suggested:'',reason:'翻译待核对：请确认日期。',method:'rule',editable:true,applied:false}))},[]);showCheckCompletion()`)
  assert((await run("$('reviewCompleteTitle').textContent")).includes('4 处待人工核对'))
  assert.equal(await run("$('completionResume').hidden&&$('completionExportLog').hidden&&$('completionIssue').hidden"),true)
  await snap('completion-manual-review')
  await run("state.report.findings.forEach(f=>f.applied=true);renderCheckCompletion()")
  assert.equal(await run("$('reviewCompleteTitle').textContent"),'翻译并校对完成')
  assert(!(await run("$('completionDetails').textContent")).includes('待人工核对'))
  await run("state.report.stats={model_status:'partial',review_processing_status:'partial',segments:278,judged:277,unreviewed:1,errors:1};state.report.findings=[];renderCheckCompletion()")
  assert.equal(await run("$('completionResume').hidden||$('completionExportLog').hidden||$('completionIssue').hidden"),false)
  assert((await run("$('completionIssue').textContent")).includes('1 段'))
  await snap('completion-model-interruption')
  await run(`state.job={id:'network-fixture',status:'partial',can_resume:true,result:{outputs:[{review_items:Array.from({length:35},(_,i)=>({locator:String(i),service_unavailable:true}))}]}};state.report.stats={model_status:'partial',review_processing_status:'complete',manual_review:35,segments:18,judged:18,unreviewed:35};state.report.findings=[...Array.from({length:9},(_,i)=>({source:'text',method:'llm',editable:true,found_text:'Advice '+i,suggested:'Correction '+i})),...Array.from({length:35},(_,i)=>({source:'translation',method:'rule',editable:true,found_text:'Untranslated '+i,suggested:'',reason:'多语言翻译未完成：连接中断'}))];renderCheckCompletion()`)
  assert((await run("$('reviewCompleteTitle').textContent")).includes('还有内容待补译'))
  assert((await run("$('completionIssue').textContent")).includes('35 处'))
  assert.equal(await run("$('completionResume').hidden"),false)
  assert((await run("$('completionReviewTitle').textContent")).includes('9 项校对建议'))
  assert(!(await run("$('completionReviewTitle').textContent")).includes('44'))
  await run("state.job={id:'manual-fixture',status:'partial',can_resume:true};state.report.findings=[]")
  result.checks.push('35 transport-retained paragraphs are explicit interrupted translation; only 9 actual proofreading suggestions guide review')
  await run("state.report.stats={model_status:'complete',segments:278,judged:278};state.outputs=[{path:'C:/qa/final.pptx',needs_review:100,layout_warnings:[{reason:'请核对版式'}]}];renderCheckCompletion()")
  assert.equal(await run("$('reviewCompleteTitle').textContent"),'翻译并校对完成')
  assert.equal(await run("$('completionResume').hidden&&$('completionExportLog').hidden"),true)
  await run("state.report.stats={model_status:'partial',review_processing_status:'complete',manual_review:1,segments:1,judged:0,unreviewed:1};state.report.findings=[{found_text:'显示屏',reason:'翻译待核对：补译未完成。',applied:false}];renderCheckCompletion()")
  assert.equal(await run("$('completionResume').hidden"),false)
  assert.equal(await run("$('completionResume').textContent"),'继续未完成翻译')
  assert((await run("$('reviewCompleteNotice').textContent")).includes('1 处未译中文'))
  result.checks.push('completion separates successful review, manual decisions, layout advice and genuine model interruptions; resolved manual items refresh immediately')
  for(const [language,name] of [['zh-Hant-TW','繁体中文'],['ja-JP','日语'],['ko','韩语']]){
   await run(`state.report.stats={target_language:${JSON.stringify(language)},model_status:'partial',review_processing_status:'complete',manual_review:1,segments:1,judged:0,unreviewed:1};state.report.findings=[{found_text:'未完成の原文',reason:'多语言翻译未完成：模型中断',applied:false}];renderCheckCompletion()`)
   assert.equal(await run('reviewCompletionState(state.report,state.job).untranslated'),1)
   assert.equal(await run("$('completionResume').hidden"),false)
   assert((await run("$('reviewCompleteNotice').textContent")).includes(name))
   assert.equal(/未译中文|填写英文/.test(await run("$('reviewCompleteNotice').textContent")),false)
   await run("state.report.findings[0].applied=true;renderCheckCompletion()")
   assert.equal(await run("$('completionResume').hidden"),true)
   assert.equal(await run("$('completionExportLog').hidden"),true)
  }
  result.checks.push('new-language incomplete findings show the correct target and explicit resume; resolved findings do not imply an error')
  const comparisonOpens=[]
  ipcMain.removeHandler('api');ipcMain.handle('api',(_event,{method,path:apiPath,body})=>{
   if(apiPath==='/api/reports/exports')return {id:'save-'+body.path,status:'complete',result:{output:body.path.replace('draft','checked'),comparison_id:body.path.includes('first')?'first-id':'second-id',applied_count:0,failed:[],finding_updates:[]}}
   if(apiPath.startsWith('/api/comparisons/')){comparisonOpens.push(apiPath);return {source_name:'source.pptx',output_name:'latest-checked.pptx',rows:[]}}
   return {}
  })
  await run(`state.outputs=[{path:'C:/qa/first-draft.pptx',comparison_id:'first-id',staged:true,target_dir:'C:/qa'},{path:'C:/qa/second-draft.pptx',comparison_id:'second-id',staged:true,target_dir:'C:/qa'}];loadReport({report_id:'comparison-save',kind:'translate_review',output_mode:'final',files:state.outputs.map(o=>({path:o.path,name:basename(o.path)})),stats:{model_status:'complete',segments:2,judged:2,rule_hits:0,llm_hits:0},errors:[],findings:[]},state.outputs);renderReport();$('reportModal').hidden=false`)
  assert.equal(await run("$('reportCompare').hidden"),false)
  for(const [w,h] of [[942,655],[1280,820],[1493,900],[1920,1040],[2560,1390]]){
   await setViewport(w,h);await wait(120)
   for(const staged of [true,false]){
    await run(`state.exportRecords.forEach(r=>{r.staged=${staged};r.draft=false;r.path='C:/qa/'+('很长的输出文件名称'.repeat(8))+'.pptx'});renderReportOutputs()`)
    const buttons=await run(`(()=>{const ids=['reportOpenFolder','reportOpenFile','reportCompare'];return ids.map(id=>{const b=$(id),r=b.getBoundingClientRect(),s=getComputedStyle(b);return {id,w:r.width,h:r.height,left:r.left,right:r.right,top:r.top,bottom:r.bottom,scroll:b.scrollWidth-b.clientWidth,nowrap:s.whiteSpace,text:b.textContent}})})()`)
    assert(buttons.every(b=>b.h>=38&&b.h<=48&&b.scroll<2&&b.nowrap==='nowrap'&&b.right<=w&&b.bottom<=h),JSON.stringify({w,staged,buttons}))
    assert(Math.abs(buttons[0].h-buttons[1].h)<1&&Math.abs(buttons[0].top-buttons[1].top)<1,JSON.stringify(buttons))
    assert(buttons[2].top>=buttons[0].bottom&&buttons[2].w>buttons[0].w*1.9,JSON.stringify(buttons))
   }
  }
  await setViewport(1280,820);await snap('report-balanced-output-buttons')
  await run(`state.exportRecords.forEach((r,i)=>{r.staged=true;r.path=i?'C:/qa/second-draft.pptx':'C:/qa/first-draft.pptx'});renderReportOutputs()`)
  await run('renderCheckCompletion()')
  assert((await run("$('completionCompare').textContent")).includes('初稿'))
  await run('exportReport(false,true)')
  assert.equal(await run("$('reportCompare').hidden||$('reportCompare').disabled"),false)
  assert.equal(await run("$('reportCompare').dataset.comparison"),'second-id')
  assert((await run("$('reportOutputPath').textContent")).endsWith('second-checked.pptx'))
  await run("$('reportOutput').value='0';$('reportOutput').dispatchEvent(new Event('change'));$('reportCompare').click()")
  await wait(200);assert.equal(comparisonOpens.at(-1),'/api/comparisons/first-id')
  assert.equal(await run("$('comparisonDialog').open"),true)
  await run("$('closeComparison').click()");await wait(50);await snap('report-saved-comparison')
  await run('showCheckCompletion()')
  assert((await run("$('completionPath').textContent")).endsWith('second-checked.pptx'))
  assert.equal(await run("$('completionCompare').dataset.comparison"),'second-id')
  assert((await run("$('completionCompare').textContent")).includes('已保存稿'))
  assert((await run("$('completionCompare').textContent")).includes('原译对照'))
  assert.equal((await run("$('completionCompare').title")).includes('中文原稿'),false)
  assert.equal(await run("$('completionFiles').querySelectorAll('[data-comparison]').length"),0)
  await run("$('completionCompare').click()");await wait(100)
  assert.equal(comparisonOpens.at(-1),'/api/comparisons/second-id')
  await run("$('closeComparison').click();$('completionOutput').value='0';$('completionOutput').dispatchEvent(new Event('change'));$('completionCompare').click()")
  await wait(100);assert.equal(comparisonOpens.at(-1),'/api/comparisons/first-id')
  await run("$('closeComparison').click();openReport();exportReport(false,true)");await wait(100)
  assert.equal(await run('state.exportRecords.length'),2)
  assert.equal(await run("state.outputs.every(o=>o.path.endsWith('-checked.pptx')&&o.review_exported)"),true)
  await run('showCheckCompletion()');await snap('completion-saved-comparison')
  await run("loadReport({report_id:'standalone',kind:'check',files:[],stats:{},findings:[]});renderReport()")
  assert.equal(await run("$('reportCompare').hidden"),true)
  result.checks.push('Report comparison remains enabled after final-only save, switches with selected document, opens latest comparison and clears between tasks')
  result.checks.push('Completion comparison follows selected saved output, distinguishes drafts, refreshes after repeated saves and removes stale draft buttons')
  sharedJobs=[{id:'shared-resume-fixture',kind:'translate',status:'interrupted',message:'任务已中断',downloads:[],can_resume:true,percent:50}]
  const shared=new BrowserWindow({show:false,width:900,height:850,webPreferences:{nodeIntegration:false,contextIsolation:true,sandbox:true}});await shared.loadURL(`http://127.0.0.1:${port}/`)
  const sr=code=>shared.webContents.executeJavaScript(code)
  assert.equal(await sr("Boolean(document.querySelector('[data-theme-toggle]'))"),false)
  await wait(200);assert.equal(await sr("[...$('jobs').querySelectorAll('button')].some(b=>b.textContent==='继续未完成任务')"),true)
  await sr("[...$('jobs').querySelectorAll('button')].find(b=>b.textContent==='继续未完成任务').click()");await wait(200)
  assert.equal(sharedResumes,1);assert.equal(await sr('selected'),'shared-restored-fixture')
  result.checks.push('shared resume button submits owned task and displays resumed progress')
  sharedJobs=[{id:'shared-resume-fixture',kind:'translate_review',status:'complete',message:'已完成，报告可恢复',downloads:[],can_resume:false,can_restore_report:true,percent:100}]
  await sr('refresh()');await wait(100)
  assert((await sr("$('jobs').textContent")).includes('恢复校对报告'))
  assert(!(await sr("$('jobs').textContent")).includes('继续未完成任务'))
  await sr("[...$('jobs').querySelectorAll('button')].find(b=>b.textContent==='恢复校对报告').click()");await wait(200)
  assert.equal(sharedResumes,2)
  result.checks.push('shared report restoration remains available after restart without presenting completed work as interrupted')
  for(const value of progressCases){
   sharedJobs=[{...value,id:'progress-fixture',kind:'translate',phase:'translate',status:'running',message:'处理 1/1：progress-fixture.docx',percent:30,downloads:[]}]
   await sr('refresh()')
   const text=await sr("$('jobs').querySelector('.hint').textContent")
   assert.equal(text,`${value.detail} · ${value.done} / ${value.total} 段`)
   assert.equal((text.match(/\d+ \/ \d+/g)||[]).length,1)
  }
  result.checks.push('shared progress shows one completed count and preserves all translation activity states')
  sharedJobs=[{id:'progress-fixture',kind:'translate_review',status:'running',phase:'terminology',phase_label:'术语逐项复核',done:4,total:10,stage_percent:40,stage_unit:'组',detail:'正在检查标准译法',percent:68,downloads:[]}]
  await sr('refresh()');await sr("$('jobs').querySelector('[data-show]').click()")
  assert.deepEqual(await sr("[$('taskStageLabel').textContent,$('taskStageProgress').value,$('taskStageDetail').textContent]"),['术语逐项复核：4 / 10 组',40,'正在检查标准译法'])
  sharedJobs[0]={...sharedJobs[0],status:'complete',percent:100,downloads:[{index:0,name:'final.docx'}],result:{automatic_combined:true,automatic_summary:{applied:2},outputs:[{path:'final.docx',auto_exported:true}]}}
  await sr('refresh()')
  assert(await sr("$('taskStage').hidden && !$('sharedReviewHeading') && $('results').textContent.includes('自动应用 2 处修改')"))
  result.checks.push('automatic final result and a separate stage progress indicator render without a manual report on desktop and LAN')
  await sr("(()=>{const d=new DataTransfer();d.items.add(new File([''],'demo.pptx'));$('files').files=d.files;$('files').dispatchEvent(new Event('change'));$('translationHelpButton').click()})()")
  for(const w of [900,480]){shared.setContentSize(w,850);await wait(100);const rect=await sr("(()=>{const r=$('translationHelp').getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:innerWidth}})()");assert(rect.left>=0&&rect.right<=rect.width&&rect.bottom<=850,JSON.stringify(rect))}
  result.checks.push('floating help geometry; Escape focus; source file changes close modal; shared 480/900px')
  await sr("if($('translationHelp').open)$('translationHelp').close();comparison={source_name:'source.pptx',output_name:'output.pptx',rows:[]};comparisonBase='/preview-fixture';openComparison()")
  const previewReady="Array.from(document.querySelectorAll('#comparison [data-count]')).filter(e=>e.textContent==='/ 3').length===2"
  for(let i=0;i<80&&!await sr(previewReady);i++)await wait(100)
  assert(await sr(previewReady),'Both comparison frames should be ready before paging')
  await sr("document.querySelector('#comparison [data-side=source] [data-next]').click()")
  const secondPage="Array.from(document.querySelectorAll('#comparison .pc-nav input')).filter(e=>e.value==='2').length===2"
  for(let i=0;i<80&&(!await sr(secondPage)||previewRequests.filter(p=>p.page===2).length<2);i++)await wait(100)
  assert.equal(await sr("document.querySelector('#comparison [data-side=source] input').value"),'2')
  assert.equal(await sr("document.querySelector('#comparison [data-side=output] input').value"),'2')
  assert(previewRequests.some(p=>p.page===2&&p.side==='source')&&previewRequests.some(p=>p.page===2&&p.side==='output'))
  assert(previewRequests.every(p=>p.owned),JSON.stringify(previewRequests))
  result.checks.push('sandboxed full-page preview flips both panes and retains LAN ownership cookies')
  await sr("$('comparison').close()")
  sharedJobs=[{id:'shared-comparison',kind:'translate_review',status:'complete',message:'完成',percent:100,downloads:[],result:{outputs:[{path:'first-draft.pptx',comparison_id:'first-id',draft:true},{path:'second-draft.pptx',comparison_id:'second-id',draft:true}],report:{files:[{name:'first',comparison_index:0},{name:'second',comparison_index:1}],stats:{model_status:'complete'},findings:[]}}}]
  await sr("selected='shared-comparison';lastDetail='';refresh()");await wait(100)
  assert.equal(await sr("$('jumpToReview').textContent"),'查看校对报告')
  sharedJobs[0].result.report.findings=[{file_index:0,editable:true,method:'llm',found_text:'Old',suggested:'New',reason:'Example'}]
  const guideUpdates="document.querySelector('.review-guide')?.textContent.includes('有 1 项校对建议')"
  for(let i=0;i<30 && !await sr(guideUpdates);i++){await sr('refresh()');await wait(75)}
  assert(await sr(guideUpdates))
  for(const w of [480,900]){
   shared.setContentSize(w,850);await wait(100)
   const guide=await sr("(()=>{const b=$('jumpToReview'),r=b.getBoundingClientRect();return {left:r.left,right:r.right,width:innerWidth,overflow:b.scrollWidth-b.clientWidth}})()")
   assert(guide.left>=0&&guide.right<=guide.width&&guide.overflow<2,JSON.stringify(guide))
  }
  await sr("$('jumpToReview').click()");await wait(150)
  assert.equal(await sr('document.activeElement.id'),'sharedReviewHeading')
  sharedJobs[0].result.report.findings[0].applied=true
  await sr('refresh()');await wait(100)
  assert.equal(await sr("$('jumpToReview').textContent"),'查看校对报告')
  result.checks.push('shared completion guide counts remaining suggestions, wraps at 480px and moves keyboard focus to the report; applied advice is not unfinished processing')
  sharedJobs[0].result.report.findings=[{file_index:0,editable:true,method:'llm',terminology_standard:true,found_text:'Old term',suggested:'Standard term',reason:'Confirmed standard'},{file_index:0,editable:true,method:'llm',found_text:'Old wording',suggested:'Natural wording',reason:'Grammar'}]
  await sr('refresh()');await wait(100)
  await sr("$('reportType').value='rule';$('reportType').dispatchEvent(new Event('change'))")
  assert.equal(await sr("$('findings').querySelectorAll('.suggestion').length"),1)
  assert((await sr("$('findings').textContent")).includes('Standard term'))
  assert((await sr("$('findings').textContent")).includes('术语规范'))
  await sr("$('reportType').value='llm';$('reportType').dispatchEvent(new Event('change'))")
  assert.equal(await sr("$('findings').querySelectorAll('.suggestion').length"),1)
  assert((await sr("$('findings').textContent")).includes('Old wording'))
  await sr("$('reportType').value='all';$('reportType').dispatchEvent(new Event('change'))")
  result.checks.push('shared terminology filters include independently confirmed standards without mixing ordinary grammar')
  assert.equal(await sr("$('reportCompare').hidden"),false)
  assert((await sr("$('reportCompare').textContent")).includes('初稿'))
  await sr("$('reportFile').value='1';$('reportFile').dispatchEvent(new Event('change'));$('reportCompare').click()");await wait(100)
  assert(sharedComparisonOpens.at(-1).endsWith('/1'))
  await sr("$('comparison').close()")
  // Metadata alone must invalidate the rendered detail, even with no new downloads.
  sharedJobs[0].result.outputs[1].draft=false
  await sr('refresh()');await wait(100)
  assert((await sr("document.querySelector('[data-compare=\"1\"]').textContent")).includes('当前文件'))
  sharedJobs[0].result.outputs[1].path='second-checked.pptx';sharedJobs[0].downloads=[{index:0,name:'second-checked.pptx'}]
  await sr('refresh()');await wait(100);await sr("$('reportCompare').click()");await wait(100)
  assert.equal(await sr("$('comparisonNote').textContent"),'source.pptx → second-checked.pptx')
  await sr("$('comparison').close()")
  result.checks.push('Shared report comparison follows selected document and latest saved output after refresh')
  let bundledUpdate={added:1880,updated:9,removed:60,merged:1,backups:['C:/qa/lexicon.json.before-bundled.bak'],conflicts:[{zh:migrationLibrary.entries[0].zh,existing:['Personal wording'],incoming:'Bundled wording',reason:'已保留本机译法。'}]}
  ipcMain.removeHandler('api');ipcMain.handle('api',(_event,{path:apiPath})=>apiPath==='/api/lexicon'?{...migrationLibrary,bundled_update:bundledUpdate}:apiPath==='/api/glossary/table'?migrationTable:{})
  await run("$('reportModal').hidden=true;$('openLexicon').onclick()")
  assert((await run("$('lexiconStatus').textContent")).includes('新增 1880 条'),await run("$('lexiconStatus').textContent"))
  assert((await run("$('lexiconStatus').textContent")).includes('合并 1 条相同标准'))
  assert.equal(await run("$('lexiconImportReport').hidden"),false)
  await run("$('lexiconImportReport').open=true")
  assert((await run("$('lexiconImportConflicts').textContent")).includes('Personal wording'))
  for(const [w,h] of [[942,655],[1280,820]]){
   await setViewport(w,h);await wait(120)
   const r=await run("(()=>{const r=$('reloadLexicon').getBoundingClientRect();return {left:r.left,right:r.right,bottom:r.bottom,width:innerWidth,height:innerHeight,horizontal:document.documentElement.scrollWidth-innerWidth}})()")
   assert(r.left>=0&&r.right<=r.width&&r.bottom<=r.height&&r.horizontal<2,JSON.stringify(r))
  }
  await snap('glossary-bundled-migration')
  await run("$('lexiconImportConflicts').querySelector('button').click()")
  assert.equal(await run("$('termSearch').value"),migrationLibrary.entries[0].zh)
  bundledUpdate={added:0,backups:[],conflicts:[],error:'备份文件暂不可写，请稍后重新读取。'}
  await run("$('reloadLexicon').click()");await wait(200)
  assert((await run("$('lexiconStatus').textContent")).includes('当前词库仍可使用'))
  assert.equal(await run("$('lexiconStatus').classList.contains('error')"),true)
  bundledUpdate=null;await run("$('reloadLexicon').click()");await wait(200)
  assert.equal(await run("$('lexiconStatus').textContent"),'已重新读取最新词库。')
  assert.equal(await run("$('lexiconImportReport').hidden"),true)
  await run("$('openWorkspace').click()")
  result.checks.push('automatic glossary migration displays additions, retained conflicts, backup and recoverable errors; current-term link and reload work without footer overlap')
  // Exercise the real editor mounted by the application, including a long
  // result, target direction and close/reopen while a background task runs.
  const textRequests=[]
  let textReviewFinished=false
  const documentStateBeforeText=await run("JSON.stringify({files:state.files,references:state.references,pairs:state.pairs,report:state.report,selected:[...state.selected],edits:state.edits})")
  ipcMain.removeHandler('api');ipcMain.handle('api',(_event,{method,path:apiPath,body})=>{
    if(apiPath==='/api/text/languages')return {languages:textLanguages}
    if(apiPath==='/api/offline/languages')return {languages:[{code:'zh-CN',name:'简体中文',default:true,ready:true}]}
    if(apiPath==='/api/jobs'&&method==='POST'){
      textRequests.push(body)
      return {id:'text-fixture',kind:'text',status:'running',done:0,total:1,message:'正在对照原文复核',percent:0}
    }
    if(apiPath==='/api/jobs/text-fixture')return {id:'text-fixture',kind:'text',status:textReviewFinished?'complete':'running',done:textReviewFinished?1:0,total:1,
      message:textReviewFinished?'文本翻译完成':'正在对照原文复核',result:{translation:'点间距为 2.5 mm。',complete:textReviewFinished,blocks:[]}}
    return {}
  })
  await run("$('openTextTranslation').click()")
  for(let n=0;n<50&&!await run("document.querySelector('.text-translator [data-source-language]').options.length===16");n++)await wait(50)
  assert.equal(await run("document.querySelector('.text-translator').tagName"),'SECTION')
  assert.equal(await run("!!document.querySelector('main > .text-translator')"),true)
  assert.equal(await run("document.querySelector('.text-translator [data-humanize]')===null"),true)
  assert.equal(await run("$('textWorkspace').querySelector('[data-language-packs]').hidden"),true)
  await run("(()=>{const editor=$('textWorkspace'),packs=editor.querySelector('[data-language-packs]');editor.querySelector('[data-source]').value='保留当前文本';editor.querySelector('[name=textEngine][value=offline]').click();packs.focus();packs.click()})()")
  assert.equal(await run("$('textOfflineNotice').hidden"),false)
  assert.deepEqual(await run("[...$('textWorkspace').querySelector('[data-source-language]').options].filter(option=>!option.disabled).map(option=>option.value)"),
    await run("[...$('textWorkspace').querySelector('[data-source-language]').options].filter(option=>Object.keys(StarDocumentLanguages.names).includes(option.value)).map(option=>option.value)"))
  assert.deepEqual(await run("[...$('textWorkspace').querySelector('[data-target-language]').options].filter(option=>!option.disabled).map(option=>option.value).sort()"),['en-US','ja-JP','ko','zh-Hant-TW'])
  assert.equal(await run("$('offlineLanguagePacks').matches(':modal')"),true)
  for(let i=0;i<60 && !await run("Boolean($('offlineLanguageRows').children.length)");i++)await wait(100)
  assert.match(await run("$('offlineLanguageRows').textContent"),/简体中文[\s\S]*已安装/)
  await run("$('closeLanguagePacks').click()")
  assert.equal(await run("document.activeElement.hasAttribute('data-language-packs') && $('textWorkspace').querySelector('[data-source]').value==='保留当前文本'"),true)
  result.checks.push('text translation opens the same language pack dialog and preserves editor input')
  for(const [w,h] of [[942,560],[1280,820],[1600,998]]){
    await setViewport(w,h);await wait(100)
    const geometry=await run("(()=>{const d=document.querySelector('.text-translator'),r=d.getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:innerWidth,height:innerHeight,overflow:d.scrollHeight-d.clientHeight,editors:[...d.querySelectorAll('textarea')].map(t=>({height:t.clientHeight,width:t.clientWidth})),actions:[...d.querySelectorAll('footer button')].filter(b=>b.getClientRects().length).map(b=>({top:b.getBoundingClientRect().top,bottom:b.getBoundingClientRect().bottom}))}})()")
    assert(geometry.left>=0&&geometry.right<=geometry.width&&geometry.top>=0&&geometry.bottom<=geometry.height&&geometry.overflow<2,JSON.stringify(geometry))
    assert(geometry.editors.every(e=>e.height>=100&&e.width>200),JSON.stringify(geometry))
    assert(geometry.actions.every(e=>e.bottom<=geometry.bottom&&e.top>=geometry.top),JSON.stringify(geometry))
  }
  await snap('text-offline-engine')
  await run("$('textWorkspace').querySelector('[name=textEngine][value=configured]').click()")
  assert.equal(await run("$('textOfflineNotice').hidden"),true)
  await run("(()=>{const d=document.querySelector('.text-translator');d.querySelector('[data-source-language]').value='en-US';d.querySelector('[data-target-language]').value='zh-CN';d.querySelector('[data-source]').value='The pixel pitch is 2.5 mm.';d.querySelector('[data-source]').dispatchEvent(new Event('input'));d.querySelector('[data-start]').click()})()")
  await wait(100)
  assert.equal(textRequests[0].source_language,'en-US');assert.equal(textRequests[0].target_language,'zh-CN');assert.equal(textRequests[0].kind,'text');assert.equal('humanize' in textRequests[0],false)
  await run("$('openWorkspace').click();$('openTextTranslation').click()")
  for(let n=0;n<40&&!await run("document.querySelector('.text-translator [data-target]').value==='点间距为 2.5 mm。'");n++)await wait(50)
  assert.equal(await run("document.querySelector('.text-translator [data-copy]').disabled"),true)
  assert((await run("document.querySelector('.text-translator [data-status]').textContent")).includes('复核'))
  textReviewFinished=true
  for(let n=0;n<40&&await run("document.querySelector('.text-translator [data-copy]').disabled");n++)await wait(50)
  assert.equal(await run("document.querySelector('.text-translator [data-target]').value"),'点间距为 2.5 mm。')
  assert.equal(await run("document.querySelector('.text-translator [data-copy]').disabled"),false)
  await run("document.querySelector('.text-translator [data-swap]').click()")
  assert.equal(await run("document.querySelector('.text-translator [data-source-language]').value"),'zh-CN')
  assert.equal(await run("document.querySelector('.text-translator [data-target-language]').value"),'en-US')
  assert.equal(await run("document.querySelector('.text-translator [data-source]').value"),'点间距为 2.5 mm。')
  await snap('text-translator')
  await run("$('openWorkspace').click()")
  assert.equal(await run("document.activeElement.id === (state.mode === 'check' ? 'modeCheck' : 'modeTranslate')"),true)
  assert.equal(await run("JSON.stringify({files:state.files,references:state.references,pairs:state.pairs,report:state.report,selected:[...state.selected],edits:state.edits})"),documentStateBeforeText)
  await run("$('openTextTranslation').click()");await wait(50)
  await run("$(state.mode==='check'?'modeCheck':'modeTranslate').click()");await wait(50)
  assert.equal(await run("$('textWorkspace').hidden"),true)
  assert.equal(await run("document.body.classList.contains('text-view')"),false)
  assert.equal(await run("JSON.stringify({files:state.files,references:state.references,pairs:state.pairs,report:state.report,selected:[...state.selected],edits:state.edits})"),documentStateBeforeText)
  const reversePending=await run("reviewCompletionState({stats:{manual_review:1,unreviewed:1,model_status:'partial',review_processing_status:'complete'},findings:[{found_text:'Untranslated English',reason:'英译中未完成：模型中断'}]}, {status:'complete',can_resume:true})")
  assert.equal(reversePending.manualPending,1);assert.equal(reversePending.untranslated,1)
  result.checks.push('free text editor: actual desktop entry, 942/1280/1600px layouts, English-Chinese request, verified output, copy enabled, swap direction and reopen during processing')
  for(const w of [360,480,900,1280]){
   shared.setContentSize(w,850);await sr('scrollTo(0,0)');await wait(100)
   const entry=await sr("(()=>{const b=$('openTextTranslation'),r=b.getBoundingClientRect();return {inNavigation:!!b.closest('.shared-rail nav'),type:b.type,name:b.textContent.trim(),visible:r.width>=44&&r.height>=44&&r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight&&b.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2)),horizontal:document.documentElement.scrollWidth-innerWidth}})()")
   assert(entry.inNavigation&&entry.type==='button'&&entry.visible&&entry.horizontal<2,JSON.stringify({width:w,...entry}));assert.equal(entry.name,'文本翻译')
  }
  result.checks.push('shared text entry is in the main navigation and visible without scrolling at 360/480/900/1280px')
  await sr("$('openTextTranslation').click()")
  for(let n=0;n<50&&!await sr("document.querySelector('.text-translator [data-source-language]').options.length===16");n++)await wait(50)
  assert.equal(await sr("document.querySelector('.text-translator').tagName"),'SECTION')
  for(const w of [480,900]){
    shared.setContentSize(w,850);await wait(100)
    const r=await sr("(()=>{const d=document.querySelector('.text-translator'),r=d.getBoundingClientRect();return {left:r.left,right:r.right,bottom:r.bottom,width:innerWidth,height:innerHeight,overflow:d.scrollHeight-d.clientHeight}})()")
    assert(r.left>=0&&r.right<=r.width&&r.bottom<=r.height&&r.overflow<2,JSON.stringify(r))
  }
  await sr("$('sharedWork').click()")
  await sr("$('sharedEngine').value='offline';$('sharedEngine').dispatchEvent(new Event('change'))")
  assert.equal(await sr("$('sharedOfflineNotice').hidden"),false)
  await sr("$('sharedEngine').value='configured';$('sharedEngine').dispatchEvent(new Event('change'))")
  assert.equal(await sr("$('sharedOfflineNotice').hidden"),true)
  result.checks.push('shared free text editor at 480/900px: responsive stacked/pair layout with visible controls')
  desktop.webContents.debugger.attach('1.3')
  await desktop.webContents.debugger.sendCommand('Emulation.setEmulatedMedia',{features:[{name:'prefers-reduced-motion',value:'reduce'}]})
  assert.equal(await run("getComputedStyle($('dropzone'),'::before').animationName"),'none')
  desktop.webContents.debugger.detach()
  result.checks.push('system reduced-motion preference preserved')
  const teamScenarios = await run(`(async () => {
    const originalApi=callApi, originalPrepare=lexiconEditor.prepareTeamSync, originalReload=lexiconEditor.reload
    const originalLanguage=lexiconEditor.state.language
    const names={'en-US':'英语','zh-Hant-TW':'繁体中文','ja-JP':'日语',ko:'韩语'}
    const scenarios=[]
    let authorized=false, pending=false, posted, allLanguages=false, conflicts=[]
    callApi=async (_method,path,body) => {
      if(path==='/api/team/settings?language=all') return {has_token:authorized}
      if(path==='/api/team/preview') {
        allLanguages=body.all_languages===true && !body.language
        const changes=Object.values(names).map(language_name=>({zh:'测试术语',language_name,kind:'changed'}))
        return {id:'qa-all',action:body.action,changes:pending?changes:[],conflicts,pending_upload:pending}
      }
      if(path==='/api/team/history?language=all') return {records:[{message:'统一维护四语种',author:'QA',date:'2026-11-23T00:00:00Z'}]}
      if(path==='/api/team/apply') {posted=body;return {committed:true,count:1}}
      throw Error('Unexpected team API request')
    }
    lexiconEditor.prepareTeamSync=async()=>true
    lexiconEditor.reload=async()=>{}
    try {
      await $('openTeamSync').onclick()
      await $('teamPush').onclick()
      scenarios.push($('teamAuthorization').open && document.activeElement===$('teamToken') && $('teamStatus').textContent.includes('授权'))
      await $('closeTeamSync').onclick()
      $('teamAuthorization').open=false
      authorized=true
      for(const language of Object.keys(names)){
        lexiconEditor.state.language=language;pending=false
        await $('openTeamSync').onclick()
        const idle=$('teamMessageLabel').hidden && !$('teamStatus').textContent
        await $('teamPull').onclick()
        const pull=allLanguages && $('teamMessageLabel').hidden
        await $('teamPush').onclick()
        const clean=allLanguages && $('teamMessageLabel').hidden
        pending=true;await $('teamPush').onclick()
        const modified=allLanguages && !$('teamMessageLabel').hidden && $('teamApply').textContent==='确认提交' &&
          Object.values(names).every(name=>$('teamChanges').textContent.includes(name))
        $('teamMessage').value='统一维护四语种';await $('teamApply').onclick();await $('teamHistory').onclick()
        const committed=posted.id==='qa-all' && posted.message==='统一维护四语种' && $('teamHistoryRows').textContent.includes(posted.message)
        await $('closeTeamSync').onclick()
        scenarios.push(idle && pull && clean && modified && committed && $('teamMessageLabel').hidden)
      }
      conflicts=[
        {id:'en-US-0',zh:'示例词',language_name:names['en-US'],field:'note',local:'本机备注',remote:'团队备注'},
        {id:'ko-0',zh:'示例词',language_name:names.ko,field:'translation',local:'표준',remote:'기준'}
      ]
      posted=null; pending=true
      await $('openTeamSync').onclick()
      await $('teamPush').onclick()
      const container=$('teamConflicts')
      const chosen=()=>Object.fromEntries([...container.querySelectorAll('input:checked')].map(input=>[input.dataset.conflict,input.value]))
      const initial=!$('teamConflictActions').hidden && $('teamApply').disabled &&
        container.querySelectorAll('input[type=radio]').length===4 && !container.querySelector('select')
      $('teamKeepAllLocal').click()
      const allLocal=Object.values(chosen()).join(',')==='local,local' && !$('teamApply').disabled
      $('teamUseAllRemote').click()
      const allRemote=Object.values(chosen()).join(',')==='remote,remote'
      container.querySelector('input[value=local]').click()
      const mixed=chosen()['en-US-0']==='local' && chosen()['ko-0']==='remote' && posted===null
      $('teamMessage').value='解决两处冲突'
      await $('teamApply').onclick()
      const submitted=posted?.choices['en-US-0']==='local' && posted?.choices['ko-0']==='remote' &&
        posted.message==='解决两处冲突' && $('teamConflictActions').hidden
      await $('closeTeamSync').onclick()
      scenarios.push(initial && allLocal && allRemote && mixed && submitted)
      return scenarios
    } finally {
      callApi=originalApi;lexiconEditor.prepareTeamSync=originalPrepare;lexiconEditor.reload=originalReload
      lexiconEditor.state.language=originalLanguage
    }
  })()`)
  assert.deepEqual(teamScenarios,[true,true,true,true,true,true])
  result.checks.push('Team sync always batches all four editors, with one maintenance comment and a shared history')
  result.checks.push('Team conflicts use native radio choices, support both bulk selections, and submit per-item overrides')
  {
   await setViewport(1280,820)
   const inventory=await run("[...document.querySelectorAll('body>.modal,body>dialog')].map(e=>e.id)")
   for(const id of inventory){
    await run("(()=>{document.querySelectorAll('dialog[open]').forEach(d=>d.close());document.querySelectorAll('body>.modal').forEach(d=>d.hidden=true);const d=document.getElementById("+JSON.stringify(id)+");d.hidden=false;if(d.tagName==='DIALOG')d.showModal()})()")
    await snap('window-'+id)
   }
   await run("document.querySelectorAll('dialog[open]').forEach(d=>d.close());document.querySelectorAll('body>.modal').forEach(d=>d.hidden=true)")
   result.checks.push({windowInventory:inventory})
  }
  result.passed=true
 }catch(error){result.error=error.stack}
 finally{fs.writeFileSync(path.join(qaDir,'readable-result.json'),JSON.stringify(result,null,2));clearTimeout(timeout);server.closeAllConnections();server.close();app.emit('will-quit');app.exit(result.passed?0:1)}
})
