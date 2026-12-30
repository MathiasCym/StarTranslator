'use strict'
const $ = id => document.getElementById(id)
const esc = x => String(x ?? '').replace(/[&<>"']/g,c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
let csrf = '', jobs = [], selected = '', comparison = null, lastDetail = '', polling = false, comparisonBase = '', uploading = false
const labels = {translate:'翻译',check:'校对',translate_review:'翻译并校对',queued:'排队中',running:'处理中',complete:'已完成',failed:'未完成',cancelled:'已取消',partial:'部分完成',interrupted:'已中断'}
const textEditor = window.StarTextTranslation.mount({ button: $('openTextTranslation'), host:$('textWorkspace'), prefix: '/shared/text/jobs', languagesPath:'/shared/text/languages',
  readImage: async language => {
    const picker = document.createElement('input')
    picker.type = 'file'
    picker.accept = '.png,.jpg,.jpeg,.bmp,.webp'
    const file = await new Promise(resolve => {
      picker.onchange = () => resolve(picker.files[0])
      picker.oncancel = () => resolve(null)
      picker.click()
    })
    if (!file) return
    const body = new FormData()
    body.append('image',file)
    body.append('language',language)
    return (await api('/shared/text/image',{method:'POST',body})).text
  },
  onOpen: () => { document.body.classList.add('shared-text-view'); $('sharedWork').removeAttribute('aria-current'); document.querySelector('.heading h1').textContent='文本工作台'; return true },
  onClose: () => { document.body.classList.remove('shared-text-view'); $('sharedWork').setAttribute('aria-current','page'); document.querySelector('.heading h1').textContent='共享工作台' },
  request: (method, path, body) => api(path, { method, ...(body ? { body: JSON.stringify(body), headers: { 'Content-Type': 'application/json' } } : {}) }),
  ready: async () => { await sharedSessionReady; if (!csrf) throw Error('共享会话未就绪，请刷新页面重试。') }
})
$('sharedWork').addEventListener('click', () => {
  if (!$('textWorkspace').hidden) textEditor.close()
})
document.querySelector('a[href="#sharedJobs"]').addEventListener('click', () => {
  if (!$('textWorkspace').hidden) textEditor.close()
})
async function api(path, options = {}) {
  const response = await fetch(path,{...options,headers:{'X-Star-CSRF':csrf,...options.headers}})
  const data = await response.json()
  if (!response.ok) throw Error(data.error || '共享服务没有返回结果')
  return data
}
function progressMarkup(value) {
  const percent=Math.max(0,Math.min(100,Number(value)||0))
  return `<div class="shared-progress active"><progress value="${percent}" max="100" aria-label="任务进度"></progress><span class="shared-reflection" aria-hidden="true"></span></div>`
}
function setProgress(progress,value,active) {
  if(value===null)progress.removeAttribute('value');else progress.value=Math.max(0,Math.min(100,Number(value)||0))
  const track=progress.closest('.shared-progress');track.style.setProperty('--shared-percent',progress.value+'%');track.classList.toggle('active',active)
  if(!track.style.getPropertyValue('--reflection-delay'))track.style.setProperty('--reflection-delay',-(Date.now()%2400)+'ms')
}
function showError(error) { $('error').textContent = error.message; $('error').hidden = false }
function action(id, fn) { $(id).onclick = async () => { try { await fn() } catch(e) { showError(e) } } }
let documentTranslation='zh-en',documentCheck='zh-en',documentOffline='zh-en'
try {documentTranslation=StarDocumentLanguages.direction(...StarDocumentLanguages.pair(localStorage.getItem('star-shared-document-pair')));documentCheck=StarDocumentLanguages.direction(...StarDocumentLanguages.pair(localStorage.getItem('star-shared-document-check')))} catch {}
function saveDocumentLanguages(){try{localStorage.setItem('star-shared-document-pair',documentTranslation);localStorage.setItem('star-shared-document-check',documentCheck)}catch{}}
function renderDocumentLanguages(){
 const checking=document.querySelector('[name=kind]:checked').value==='check'
 const offline=$('sharedEngine').value==='offline'
 StarDocumentLanguages.configure($('documentDirection'),'check',documentCheck)
 const selected=StarDocumentLanguages.configurePair($('documentSource'),$('documentTarget'),offline?documentOffline:documentTranslation,offline)
 if(offline)documentOffline=selected
 $('documentCheckLanguage').hidden=!checking;$('documentTranslationLanguages').hidden=checking
}
function selectDocumentPair(source,target){
 const offline=$('sharedEngine').value==='offline'
 const selected=StarDocumentLanguages.direction(source,StarDocumentLanguages.preferredTarget(source,target,offline))
 if(offline)documentOffline=selected
 else {documentTranslation=selected;saveDocumentLanguages()}
 renderDocumentLanguages()
}
$('documentSource').onchange=()=>{
 const [oldSource,oldTarget]=StarDocumentLanguages.pair($('sharedEngine').value==='offline'?documentOffline:documentTranslation),source=$('documentSource').value
 selectDocumentPair(source,source===oldTarget?oldSource:oldTarget)
}
$('documentTarget').onchange=()=>selectDocumentPair($('documentSource').value,$('documentTarget').value)
$('documentDirection').onchange=()=>{documentCheck=$('documentDirection').value;saveDocumentLanguages()}
$('swapDocumentLanguages').onclick=()=>selectDocumentPair($('documentTarget').value,$('documentSource').value)
const filePicker = $('files')
const documentFormats = filePicker.accept
const fileQueues = {image:[], documents:[]}
let pictureMode = false
function mode() {
  const kind=document.querySelector('[name=kind]:checked').value,hasPresentation=[...$('files').files].some(file=>/\.pptx$/i.test(file.name))
  if (pictureMode !== (kind === 'image')) {
    fileQueues[pictureMode ? 'image' : 'documents'] = [...filePicker.files]
    pictureMode = kind === 'image'
    const queue = new DataTransfer()
    for (const file of fileQueues[pictureMode ? 'image' : 'documents']) queue.items.add(file)
    filePicker.files = queue.files
    filePicker.accept = pictureMode ? '.png,.jpg,.jpeg,.bmp,.webp' : documentFormats
    filePicker.closest('label').querySelector('strong').textContent = pictureMode ? '添加图片' : '添加文档'
    filePicker.closest('label').querySelector('span').textContent = pictureMode ? 'PNG · JPG · BMP · WebP' : 'Word · PPT · PDF · Excel · 文本等'
    $('fileNames').textContent = [...filePicker.files].map(f=>f.name).join('、')
    $('parallelWork').closest('label').hidden = pictureMode
    $('references').closest('details').hidden = pictureMode
  }
  renderDocumentLanguages()
  $('sharedImages').hidden = pictureMode || kind === 'check'
  $('submit').textContent = kind === 'check' ? '开始校对' : kind === 'translate_review' ? '翻译并校对' : '开始翻译'
  $('submit').disabled = uploading || !$('files').files.length
  $('sharedLlmOption').hidden = kind !== 'check'
  $('speakerNotesOption').hidden=!hasPresentation
  if(!hasPresentation && !pictureMode)$('includePptNotes').checked=false
  $('sharedEngineField').hidden=kind==='check'
  const showOfflineNotice=kind!=='check'&&$('sharedEngine').value==='offline'
  $('sharedOfflineNotice').hidden=!showOfflineNotice
  if(showOfflineNotice)$('sharedEngine').setAttribute('aria-describedby','sharedOfflineNotice')
  else $('sharedEngine').removeAttribute('aria-describedby')
  $('outputField').hidden=kind!=='translate_review'; $('translationOptions').hidden=kind==='check'||!hasPresentation||$('sharedEngine').value==='offline'
  if(!hasPresentation && !pictureMode){document.querySelector('[name=translationMode][value=faithful]').checked=true;$('translationOptions').querySelector('.translation-help-button').setAttribute('aria-expanded','false');$('translationOptions').querySelector('.translation-help').hidden=true}
}
document.querySelectorAll('[name=kind]').forEach(el => el.onchange = mode); $('sharedEngine').onchange=mode; mode()
for (const [id,label] of [['files','fileNames'],['references','referenceNames']]) $(id).onchange = () => { $(label).textContent = [...$(id).files].map(f=>f.name).join('、'); mode() }
function confirmLanguage(prompt) {
  return window.confirm(StarDocumentLanguages.mismatchMessage(prompt) + '\n\n按原方向继续翻译吗？')
}
$('form').onsubmit = async event => {
  event.preventDefault(); if (uploading || !$('files').files.length) return
  $('error').hidden = true
  const form = new FormData(), kind = document.querySelector('[name=kind]:checked').value
  const offline = kind !== 'check' && $('sharedEngine').value === 'offline'
  for (const file of $('files').files) form.append('files',file)
  if (!pictureMode) for (const file of $('references').files) form.append('references',file)
  form.append('options',JSON.stringify({kind:pictureMode?'translate':kind,include_images:!pictureMode&&kind!=='check'&&$('includeImages').checked,direction:kind==='check'?documentCheck:offline?documentOffline:documentTranslation,
    ...(offline ? {translation_engine:'offline'} : {}),
    translation_mode:document.querySelector('[name=translationMode]:checked').value,combined_output:$('outputMode').value,use_llm:!offline&&$('useLlm').checked,include_ppt_notes:$('includePptNotes').checked,workers:$('parallelWork').checked?3:1}))
  uploading = true; $('submit').disabled = true; $('uploadProgress').hidden = false; setProgress($('uploadProgress'),0,true)
  try {
    const submit = () => new Promise((resolve,reject) => {
      const xhr = new XMLHttpRequest(); xhr.open('POST','/shared/jobs'); xhr.setRequestHeader('X-Star-CSRF',csrf)
      xhr.upload.onprogress = e => { if(e.lengthComputable) { setProgress($('uploadProgress'),100*e.loaded/e.total,true); $('uploadStatus').textContent = `正在上传 ${Math.round(100*e.loaded/e.total)}%` } }
      xhr.onerror = () => reject(Error('未能连接共享电脑，请检查局域网连接。'))
      xhr.onload = () => { try { const value=JSON.parse(xhr.responseText); if(xhr.status!==200) reject(Error(value.error)); else resolve(value) } catch(e) { reject(Error('上传未完成，请重试。')) } }
      xhr.send(form)
    })
    let job = await submit()
    if (job.language_prompt) {
      if (!confirmLanguage(job.language_prompt)) { $('uploadStatus').textContent = ''; $('documentSource').focus(); return }
      form.set('options', JSON.stringify({...JSON.parse(form.get('options')), confirm_source_language:true}))
      job = await submit()
    }
    selected = job.id; lastDetail = ''; $('files').value = ''; $('references').value = ''; $('fileNames').textContent = ''; $('referenceNames').textContent = ''; $('uploadStatus').textContent = '上传完成，已加入任务队列。'; await refresh()
  } catch(e) { showError(e) } finally { uploading = false; $('uploadProgress').hidden = true; mode() }
}
async function refresh() {
  if(polling) return
  polling=true
  try {
    jobs=(await api('/shared/jobs')).jobs
    $('jobs').innerHTML = jobs.length ? jobs.map(j=>`<article class="job"><div class="section-head"><strong>${esc(labels[j.kind])}</strong><span class="badge">${esc(labels[j.status])}</span></div><p>${esc(j.message)}</p>${['queued','running'].includes(j.status)?progressMarkup(j.percent)+`<p class="hint">${esc(j.detail||'正在处理文档…')}${j.total?` · ${j.done} / ${j.total} ${j.phase==='image_text'?'张':['format','output_check'].includes(j.phase)?'页':'段'}`:''}</p>`:''}<div class="row-actions"><button data-show="${j.id}">查看${['queued','running'].includes(j.status)?'进度':'结果'}</button>${['queued','running'].includes(j.status)?`<button data-cancel="${j.id}">取消任务</button>`:''}${!['queued','running'].includes(j.status)?`<a class="download" href="/shared/jobs/${j.id}/diagnostics">导出任务诊断</a><button data-cleanup="${j.id}">删除任务与文件</button>`:''}</div></article>`).join('') : '<p class="empty">提交一份文档，开始你的第一个任务。</p>'
    $('jobs').querySelectorAll('.shared-progress progress').forEach(p=>setProgress(p,p.value,true))
    $('jobs').querySelectorAll('[data-show]').forEach(b=>b.onclick=()=>showJobResult(b.dataset.show))
    for (const job of jobs.filter(value=>value.can_resume||value.can_restore_report)) {
      const row=$('jobs').querySelector(`[data-show="${job.id}"]`)?.parentElement
      if(!row)continue
      const button=document.createElement('button');button.textContent=job.can_resume?'继续未完成任务':'恢复校对报告';button.className='primary'
      button.onclick=async()=>{
        button.disabled=true
        try {
          const path = `/shared/jobs/${job.id}/resume`
          let restored=await api(path,{method:'POST'})
          if (restored.language_prompt) {
            if (!confirmLanguage(restored.language_prompt)) return
            restored=await api(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm_source_language:true})})
          }
          selected=restored.id;lastDetail='';await refresh()
        }catch(error){showError(error)}finally{button.disabled=false}
      }
      row.append(button)
    }
    $('jobs').querySelectorAll('[data-cancel]').forEach(b=>b.onclick=async()=>{try {await api(`/shared/jobs/${b.dataset.cancel}/cancel`,{method:'POST'});await refresh()}catch(e){showError(e)}})
    $('jobs').querySelectorAll('[data-cleanup]').forEach(button=>button.onclick=()=>{ $('cleanupDialog').dataset.job=button.dataset.cleanup; $('cleanupDialog').showModal() })
    renderDetail()
  } finally {polling=false}
}
const reportDrafts = new Map()
function revealResult(element) {
  element.scrollIntoView({block:'start',behavior:'instant'})
}
function showJobResult(id) {
  selected=id;lastDetail='';renderDetail()
  $('detailTitle').tabIndex=-1;$('detailTitle').focus({preventScroll:true});revealResult($('detail'))
}
function downloadMarkup(job) {
  if(!job.downloads.length) return ''
  return `<section class="result-downloads" aria-label="下载结果"><h3>已生成文件</h3><p class="hint">点击下载，将文档保存到你的电脑。</p><div class="download-list">${job.downloads.map(d=>`<a class="result-download" href="/shared/jobs/${job.id}/download/${d.index}" download="${esc(d.name)}"><svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg><span><strong>下载文档</strong><small>${esc(d.name)}</small></span></a>`).join('')}</div></section>`
}
function renderDetail() {
  const job=jobs.find(j=>j.id===selected)
  if(!job) return
  const key=JSON.stringify([job.id,job.status,job.percent,job.phase,job.done,job.total,job.detail,job.downloads,job.result?.outputs?.map(o=>[o.path,o.draft,o.comparison_id]),job.result?.report?.findings?.length,job.result?.report?.findings?.filter(f=>f.applied).length])
  if(key===lastDetail) return
  lastDetail=key;$('detail').hidden=false;$('detailTitle').textContent=labels[job.kind]+' · '+labels[job.status];$('detailMessage').textContent=job.message
  const active=['queued','running'].includes(job.status)
  $('taskProgress').hidden=!active;setProgress($('taskProgress'),job.percent,active)
  $('taskStage').hidden=!active
  $('taskStageLabel').textContent=(job.phase_label||({translate:'翻译',check:'校对',repair:'补译与核对',layout:'文字排版',output_check:'实际输出复查',export:'保存'}[job.phase])||'处理')+(job.total?`：${job.done} / ${job.total} ${job.stage_unit||'段'}`:'：处理中')
  setProgress($('taskStageProgress'),Number.isFinite(job.stage_percent)?job.stage_percent:null,active)
  $('taskStageDetail').textContent=job.detail||'正在处理文档…'
  const result=job.result||{},report=result.report||(result.report_id?result:null)
  const draft=reportDrafts.get(job.id)||{selected:new Set(),edits:{},file:0,filter:'pending'}
  reportDrafts.set(job.id,draft)
  if(report) (report.findings||[]).forEach((f,i)=>{if(f.applied){draft.selected.delete(i);delete draft.edits[i]}})
  const noSuggestions=report&&!report.findings?.length
  const outputs=(result.outputs||[]).map((o,i)=>{
    const warnings=[...new Set([...(o.review_items||[]),...(o.layout_warnings||[]),...(result.automatic_combined?o.warnings||[]:[])].map(w=>w.reason).filter(Boolean))]
    for (const item of o.terminology_pending||[]) warnings.push(`${item.slide?'第 '+item.slide+' 页':item.locator} · ${item.source} → ${item.standard}`)
    const label=o.draft_pending?'待补译稿':o.draft?'初稿':o.auto_exported?'最终文件':'当前文件'
    return `<div class="row-actions"><span>${esc(o.path)}${o.staged?' · 等待确认后保存':''}</span>${o.comparison_id?`<button class="comparison-button" data-compare="${i}" title="对照原稿与${label}">${PageComparison.buttonContent}<span>· ${label}</span></button>`:''}</div>${o.consistency_hits&&!report?`<p class="hint">发现 ${o.consistency_hits} 项全文用语统一建议，可在校对报告中确认。</p>`:''}${warnings.length?`<details><summary>查看需检查的位置</summary>${warnings.map(w=>`<p class="hint">${esc(w)}</p>`).join('')}</details>`:''}`
  }).join('')
  const reportHtml=report?`<h3 id="sharedReviewHeading" tabindex="-1">校对报告 · ${(report.findings||[]).length} 项建议</h3><p class="hint">${report.stats?.model_status==='complete'?'校对完成，确认建议后保存。':'请查看检查范围和提示；未完成的检查不能视为全文通过。'}</p><p class="hint">${report.stats?.consistency_hits?`${report.stats.consistency_hits} 项全文用语统一建议。`:''} ${esc((report.stats?.warnings||[]).join('\n'))}</p><div class="filters"><select id="reportFile" aria-label="选择报告文档">${(report.files||[]).map((f,i)=>`<option value="${i}">${esc(f.name)}</option>`).join('')}</select><select id="reportFilter" aria-label="筛选建议"><option value="pending">未替换</option><option value="applied">已替换</option><option value="all">全部建议</option></select><select id="reportType" aria-label="筛选建议类型"><option value="all">全部类型</option><option value="rule">术语规范</option><option value="consistency">全文一致性</option><option value="llm">深度审校</option><option value="translation">未完成翻译</option></select></div><div class="review-selection"><label><input id="selectAllSuggestions" type="checkbox">全选当前建议</label><span id="selectionCount" class="hint"></span></div><div id="findings"></div><div class="review-controls"><button id="reportCompare" class="comparison-button" hidden>${PageComparison.buttonContent}</button><button id="saveReview" class="primary"${noSuggestions?' hidden':''}>应用所选并保存</button>${job.kind==='translate_review'||noSuggestions?`<button id="saveUnchanged"${noSuggestions?' class="primary"':''}>${noSuggestions?'保存译文':'不应用建议，保存译文'}</button>`:''}</div><p id="savedMessage" class="hint" role="status" aria-live="polite">${esc(draft.savedMessage||'')}</p>`:''
  const remaining=(report?.findings||[]).filter(f=>f.source!=='translation'&&!f.applied&&f.review_status!=='superseded').length
  const reviewGuide=report?`<div class="review-guide"><div><strong>${remaining?`有 ${remaining} 项校对建议供你确认`:'查看本次检查报告'}</strong><p class="hint">${remaining?'建议不会自动应用，请查看原因与上下文后选择采纳、编辑或保留译文。':'查看检查范围、提示和已采用的修改；需要保存时请使用报告中的保存按钮。'}</p></div><button id="jumpToReview" class="primary">${remaining?'查看并处理建议':'查看校对报告'}</button></div>`:''
  const automaticLabel=result.translation_engine==='offline'?'离线校对':'高精度翻译'
  const automatic=result.automatic_combined?`<p class="hint">${automaticLabel}已自动应用 ${result.automatic_summary?.applied||0} 处修改${(result.outputs||[]).some(o=>o.auto_exported)?'并保存最终文件':''}。${(result.outputs||[]).some(o=>o.initial_pending)?'初稿尚未交付，可继续任务补交。':(result.outputs||[]).some(o=>o.needs_review)?'未解决的位置列在下方，请结合原稿核对。':'可直接查看原译对照或下载文件。'}</p>`:''
  $('results').innerHTML=`<p class="error">${esc([job.error,result.transport_interruption?.message,...(result.errors||[]).map(e=>(e.path?e.path+'：':'')+e.error)].filter(Boolean).join('\n'))}</p>${automatic}${reviewGuide}${outputs}${reportHtml}${downloadMarkup(job)}`
  $('results').querySelectorAll('[data-compare]').forEach(b=>b.onclick=async()=>{try{comparisonBase=`/shared/jobs/${job.id}/comparison/${b.dataset.compare}`;comparison=await api(comparisonBase);openComparison()}catch(e){showError(e)}})
  if(!report) return
  $('jumpToReview').onclick=()=>{const heading=$('sharedReviewHeading');heading.scrollIntoView({behavior:matchMedia('(prefers-reduced-motion:reduce)').matches?'auto':'smooth',block:'start'});heading.focus({preventScroll:true})}
  $('reportFile').value=String(Math.min(draft.file,Math.max(0,report.files.length-1)));$('reportFilter').value=draft.filter;$('reportType').value=draft.type||'all'
  const category=f=>f.source==='translation'?'translation':f.terminology_standard||f.method==='rule'?'rule':f.method
  const rows=()=> (report.findings||[]).map((f,i)=>({f,i})).filter(({f})=>f.file_index===Number($('reportFile').value)&&(!draft.type||draft.type==='all'||category(f)===draft.type)&&(draft.filter==='all'||(draft.filter==='applied'?f.applied:!f.applied&&f.review_status!=='superseded')))
  const usable=({f,i})=>f.editable&&!f.applied&&String(draft.edits[i]??f.suggested).trim()
  function selection() {
    const available=rows().filter(usable),chosen=available.filter(({i})=>draft.selected.has(i))
    $('selectAllSuggestions').disabled=!available.length
    $('selectAllSuggestions').checked=!!available.length&&chosen.length===available.length
    $('selectAllSuggestions').indeterminate=chosen.length>0&&chosen.length<available.length
    $('selectionCount').textContent=`已选 ${chosen.length} / ${available.length} 项可处理建议`
    $('saveReview').disabled=!chosen.length
    if($('saveUnchanged'))$('saveUnchanged').disabled=!report.files.length
  }
  function render() {
    const compare=$('reportCompare'),index=report.files[Number($('reportFile').value)]?.comparison_index
    compare.hidden=!Number.isInteger(index);const isDraft=result.outputs?.[index]?.draft;compare.title=isDraft?'对照原稿与翻译初稿':'对照原稿与当前保存的文件';compare.innerHTML=PageComparison.buttonContent+`<span>· ${isDraft?'初稿':'当前文件'}</span>`
    compare.onclick=async()=>{try{comparisonBase=`/shared/jobs/${job.id}/comparison/${index}`;comparison=await api(comparisonBase);openComparison()}catch(e){showError(e)}}
    $('findings').innerHTML=rows().map(({f,i})=>`<article class="suggestion"><div class="section-head"><label><input type="checkbox" data-select="${i}"${draft.selected.has(i)?' checked':''}${!usable({f,i})?' disabled':''}> ${esc(f.file)}${f.slide?' · 第 '+f.slide+' 页':''}</label><span class="badge">${f.applied?'已替换':f.review_status==='superseded'?'由术语建议取代':f.review_status==='stale'?'原文已变化':'未替换'}</span><span class="badge">${category(f)==='translation'?'未完成翻译':f.method==='consistency'?'全文一致性':category(f)==='rule'?'术语规范':'深度审校'}</span></div><p>${esc(f.found_text)}</p><textarea aria-label="替换文本" data-edit="${i}"${f.applied||!f.editable?' readonly':''}>${esc(draft.edits[i]??f.suggested)}</textarea><p class="hint">${esc(f.reason)} ${esc(f.not_editable_reason)}</p><details><summary>查看上下文</summary><p class="hint">${esc(f.context)}</p></details></article>`).join('')||`<p class="empty">${noSuggestions?'本次没有替换建议，可以直接保存译文。':'该筛选条件下没有建议，已替换的项目可切换筛选查看。'}</p>`
    $('findings').querySelectorAll('[data-select]').forEach(el=>el.onchange=()=>{const i=Number(el.dataset.select);el.checked?draft.selected.add(i):draft.selected.delete(i);selection()})
    $('findings').querySelectorAll('[data-edit]').forEach(el=>el.oninput=()=>{const i=Number(el.dataset.edit);draft.edits[i]=el.value;const box=$('findings').querySelector(`[data-select="${i}"]`);box.disabled=!usable({f:report.findings[i],i});if(box.disabled){draft.selected.delete(i);box.checked=false}selection()})
    selection()
    if(draft.saving) $('results').querySelectorAll('button,input,select,textarea').forEach(el=>el.disabled=true)
  }
  $('reportFile').onchange=()=>{draft.file=Number($('reportFile').value);render()}
  $('reportFilter').onchange=()=>{draft.filter=$('reportFilter').value;render()}
  $('reportType').onchange=()=>{draft.type=$('reportType').value;render()}
  $('selectAllSuggestions').onchange=()=>{for(const {i} of rows().filter(usable))$('selectAllSuggestions').checked?draft.selected.add(i):draft.selected.delete(i);render()}
  render()
  const save=async unchanged=>{
    if(draft.saving) return
    const edits=unchanged?[]:rows().filter(({f,i})=>usable({f,i})&&draft.selected.has(i)).map(({i})=>({index:i,text:draft.edits[i]??report.findings[i].suggested}))
    if(!edits.length&&!unchanged)throw Error('请先选择需要应用的建议。')
    const fileIndex=Number($('reportFile').value)
    draft.saving=true;draft.savedMessage=''
    const controls=[...$('results').querySelectorAll('button,input,select,textarea')];controls.forEach(el=>el.disabled=true)
    const indicator=document.createElement('progress');indicator.max=100;indicator.setAttribute('aria-label','保存文件进度');$('savedMessage').after(indicator)
    try {
      let task=await api(`/shared/jobs/${job.id}/exports`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({file_index:fileIndex,edits,save_unchanged:unchanged})})
      while(['queued','running'].includes(task.status)) {
        $('savedMessage').textContent=task.message+(task.total?`（${task.done}/${task.total}）`:'')
        if(task.total)indicator.value=100*task.done/task.total;else indicator.removeAttribute('value')
        await new Promise(resolve=>setTimeout(resolve,500))
        task=await api(`/shared/jobs/${job.id}/exports/${task.id}`)
      }
      if(task.status!=='complete')throw Error(task.error||'保存未完成。')
      draft.savedMessage='文件已保存，可在下方下载。'+(task.result?.content_warnings||[]).join('；');lastDetail='';await refresh();revealResult($('savedMessage'))
    } finally {indicator.remove();draft.saving=false;if($('saveReview')){lastDetail='';renderDetail();$('savedMessage').textContent=draft.savedMessage||''}}
  }
  action('saveReview',()=>save(false));if($('saveUnchanged'))action('saveUnchanged',()=>save(true))
}

function openComparison() {
  $('comparisonNote').textContent=comparison.source_name+' → '+comparison.output_name+(comparison.output_changed?' · 页面预览显示当前文件；文字对照保留上次保存的内容。':'')
  $('compareSearch').value='';$('comparePage').innerHTML='<option value="">全部页面</option>'+[...new Set(comparison.rows.map(r=>r.slide).filter(Boolean))].map(n=>`<option value="${n}">第 ${n} 页</option>`).join(''); renderComparison()
  PageComparison.open($('comparison'),document.querySelector('#comparison .filters'),document.querySelector('#comparison .comparison-scroll'),comparison,{source:comparisonBase+'/preview/source',output:comparisonBase+'/preview/output'})
}
function renderComparison(){const q=$('compareSearch').value.toLowerCase(),p=$('comparePage').value;$('comparisonRows').innerHTML=comparison.rows.filter(r=>(!p||String(r.slide)===p)&&(!q||(r.source+' '+r.translation).toLowerCase().includes(q))).map(r=>`<tr><td><small>${r.slide?'第 '+r.slide+' 页 · ':''}段 ${r.para||''}${!r.editable?' · '+esc(r.note||'需人工检查'):''}</small>${esc(r.source)}</td><td>${esc(r.translation)}</td></tr>`).join('')}
$('compareSearch').oninput=renderComparison;$('comparePage').onchange=renderComparison
action('closeComparison',()=>$('comparison').close());action('closeDetail',()=>{selected='';$('detail').hidden=true});action('refresh',refresh)
const sharedSessionReady=(async()=>{try{csrf=(await api('/shared/session')).csrf;await refresh();setInterval(()=>refresh().catch(showError),1500)}catch(e){showError(e)}})()

action('cancelCleanup',()=> $('cleanupDialog').close())
action('acceptCleanup',async()=>{const id=$('cleanupDialog').dataset.job;await api(`/shared/jobs/${id}/cleanup`,{method:'POST'});$('cleanupDialog').close();reportDrafts.delete(id);if(selected===id){selected='';$('detail').hidden=true}await refresh()})

action('contactAuthor',()=>{$('sharedContactStatus').textContent='';$('contactDialog').showModal()})
action('closeContact',()=>$('contactDialog').close())
action('copySharedEmail',async()=>{
  const field=$('sharedAuthorEmail');field.focus();field.select()
  let copied=false
  try{copied=document.execCommand('copy')}catch{}
  if(!copied&&navigator.clipboard?.writeText){try{await navigator.clipboard.writeText(field.value);copied=true}catch{}}
  $('sharedContactStatus').textContent=copied?'邮箱已复制。':'请按 Ctrl+C，或长按选中的邮箱复制。'
  if(copied)$('copySharedEmail').focus()
})
