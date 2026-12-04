// Team maintenance and updates are optional: the document workflow stays offline-capable.
;(() => {
  let teamBusy=false,teamConfig=null,plan=null,updateValue=null
  const labels={zh:'中文术语',en:'标准英文',translation:'标准译法',variants:'正确别名',machine_variants:'机翻候选',wrong_variants:'已确认错译',note:'备注',source:'参考来源',priority:'规范标记',category:'分类',entry:'完整词条'}
  const display=value=>value===null||value===undefined?'已删除':Array.isArray(value)?value.map(item=>typeof item==='object'?item.zh+' → '+(item.deleted?'已删除':item.translation??item.en): item).join('\n'):String(value)
  const teamEndpoint=section=>'/api/team/'+section+'?language=all'
  const teamConflictInputs=()=>$('teamConflicts').querySelectorAll('input[data-conflict]')
  function teamStatus(message,error=false){$('teamStatus').textContent=message;$('teamStatus').classList.toggle('error',error)}
  function teamButtons(){
    for(const id of ['teamPull','teamHistory','teamSaveToken','teamClearToken','teamGetToken','closeTeamSync'])$(id).disabled=teamBusy
    $('teamToken').disabled=$('teamMessage').disabled=teamBusy
    $('teamPush').disabled=teamBusy
    const total=plan?.conflicts.length||0,inputs=teamConflictInputs()
    const selected=[...inputs].filter(input=>input.checked).length
    $('teamConflictActions').hidden=!total
    $('teamConflictCount').textContent=total?'已选择 '+selected+' / '+total+' 项':''
    $('teamApply').disabled=teamBusy||selected<total
    $('teamKeepAllLocal').disabled=$('teamUseAllRemote').disabled=teamBusy
    inputs.forEach(input=>input.disabled=teamBusy)
  }
  function renderConfig(value){
    teamConfig=value;$('teamLastSync').textContent=value.last_sync?'上次同步：'+new Date(value.last_sync).toLocaleString():'尚未同步'
    $('teamReadSource').textContent=value.read_sources?.length>1?'读取来源：'+value.read_sources.join(' → ')+'。提交修改使用 GitHub。':'读取与提交来源：GitHub。'
    $('teamTokenState').textContent=value.has_token?'已保存维护授权。':'未配置维护授权，仍可获取团队词库。'
    $('teamClearToken').hidden=!value.has_token;teamButtons()
  }
  async function teamOperation(operation,message){
    if(teamBusy)return;teamBusy=true;teamButtons();teamStatus(message)
    try{await operation()}catch(error){teamStatus(error.message,true)}finally{teamBusy=false;teamButtons()}
  }
  function resetPreview(){plan=null;$('teamPreview').hidden=$('teamApply').hidden=$('teamMessageLabel').hidden=$('teamConflictActions').hidden=true;$('teamConflicts').replaceChildren()}
  function chooseAll(side){
    if(teamBusy)return
    teamConflictInputs().forEach(input=>{if(input.value===side)input.checked=true})
    teamButtons()
  }
  $('teamConflicts').addEventListener('change',teamButtons)
  $('teamKeepAllLocal').onclick=()=>chooseAll('local')
  $('teamUseAllRemote').onclick=()=>chooseAll('remote')
  function conflictCard(conflict,index){
    const title=[conflict.zh,conflict.language_name,labels[conflict.field]||conflict.field].filter(Boolean).map(esc).join(' · ')
    const options=[['local','保留本机'],['remote','采用团队']]
    const choices=options.map(([side,label])=>
      `<div class="community-conflict-side"><p>${esc(display(conflict[side]))}</p><label class="community-conflict-choice"><input type="radio" name="team-conflict-${index}" data-conflict="${esc(conflict.id)}" value="${side}">${label}</label></div>`).join('')
    return `<fieldset class="community-conflict"><legend>${title}</legend><div class="community-conflict-values">${choices}</div></fieldset>`
  }
  async function confirmSave(options){
    const dialog=$('teamDialog')
    dialog.close()
    try{return await AppDialogs.ask(options)}finally{dialog.showModal()}
  }
  action('openTeamSync',async()=>{
    resetPreview();$('teamHistoryRows').hidden=true;renderConfig(await callApi('GET',teamEndpoint('settings')));teamStatus('');$('teamDialog').showModal()
  })
  async function closeTeam(){
    if(teamBusy)return
    const dirty=!!$('teamToken').value;$('teamDialog').close()
    if(dirty&&!await AppDialogs.ask({title:'维护授权尚未保存',message:'关闭后将清除本次输入的授权，已有授权保持不变。',accept:'关闭并清除',cancel:'继续配置'})){$('teamDialog').showModal();return}
    $('teamToken').value='';resetPreview()
  }
  action('closeTeamSync',closeTeam);$('teamDialog').addEventListener('cancel',event=>{event.preventDefault();closeTeam()})
  action('teamSaveToken',()=>teamOperation(async()=>{
    const token=$('teamToken').value;if(!token){teamStatus('请输入新授权，或使用已有授权。');return}
    renderConfig(await callApi('POST','/api/team/settings',{token,language:'all'}));$('teamToken').value='';teamStatus('维护授权已加密保存在本机。')
  },'正在保存维护授权…'))
  action('teamClearToken',()=>teamOperation(async()=>{renderConfig(await callApi('POST','/api/team/settings',{clear_token:true,language:'all'}));$('teamToken').value='';resetPreview();teamStatus('已移除维护授权，仍可获取团队词库。')},'正在移除授权…'))
  action('teamGetToken',()=>window.api.openMaintenanceAuthorization())
  for(const [id,kind] of [['teamPull','pull'],['teamPush','push']])action(id,()=>{
    if(kind==='push'&&!teamConfig?.has_token){
      $('teamAuthorization').open=true;$('teamToken').focus();teamStatus('保存维护授权后即可提交修改。');return
    }
    return teamOperation(async()=>{
      resetPreview()
      if(!await lexiconEditor.prepareTeamSync(confirmSave)){teamStatus('');return}
      plan=await callApi('POST','/api/team/preview',{action:kind,all_languages:true})
      $('teamPreview').hidden=$('teamApply').hidden=false
      $('teamMessageLabel').hidden=!(kind==='push'&&plan.pending_upload&&teamConfig?.has_token)
      const counts={added:0,changed:0,deleted:0};plan.changes.forEach(change=>counts[change.kind]++)
      $('teamSummary').textContent=`新增 ${counts.added} 条 · 修改 ${counts.changed} 条 · 删除 ${counts.deleted} 条`
      $('teamChanges').innerHTML=plan.changes.map(change=>`<span>${esc(change.zh)} · ${esc(change.language_name)} · ${esc({added:'新增',changed:'修改',deleted:'删除'}[change.kind])}</span>`).join('')
      $('teamConflicts').innerHTML=plan.conflicts.map(conflictCard).join('')
      $('teamApply').textContent=kind==='push'?'确认提交':'确认同步'
      teamStatus(plan.conflicts.length?'有 '+plan.conflicts.length+' 项冲突待选择。':plan.remote_missing?'暂无团队词库。':'差异已准备好，确认后才会修改词库。')
    },'正在获取团队词库与差异…')
  })
  action('teamApply',()=>teamOperation(async()=>{
    if(!plan)throw Error('请先获取差异预览。')
    if(!await lexiconEditor.prepareTeamSync(confirmSave)){teamStatus('');return}
    if(plan.action==='push'&&plan.pending_upload&&!$('teamMessage').value.trim())throw Error('请填写本次维护说明。')
    const choices=Object.fromEntries([...teamConflictInputs()].filter(input=>input.checked).map(input=>[input.dataset.conflict,input.value]))
    const result=await callApi('POST','/api/team/apply',{id:plan.id,choices,message:$('teamMessage').value})
    await lexiconEditor.reload();renderConfig(await callApi('GET',teamEndpoint('settings')));resetPreview();$('teamMessage').value=''
    teamStatus((result.committed?'已提交团队词库':'已同步最新内容')+'。'+(result.pending_upload?'本机还保留独立修改，维护者可继续提交。':''))
  },'正在应用已确认的词库内容…'))
  action('teamHistory',()=>teamOperation(async()=>{
    const result=await callApi('GET',teamEndpoint('history'));$('teamHistoryRows').hidden=false
    $('teamHistoryRows').innerHTML=result.records.map(record=>`<article><p>${esc(record.message)}</p><small class="hint">${esc(record.author)} · ${esc(new Date(record.date).toLocaleString())}</small></article>`).join('')||'<p class="hint">尚无团队维护记录。</p>';teamStatus('已获取最近维护记录。')
  },'正在读取维护记录…'))
  function renderUpdate(value){
    updateValue=value;$('updateVersions').textContent='当前 v'+value.currentVersion+(value.newVersion?' → v'+value.newVersion:'')
    $('updateSource').textContent=(value.sourceName||'GitHub')+' 正式发布'
    $('updateMessage').textContent=value.message;$('updateMessage').classList.toggle('error',value.phase==='error')
    $('updateCheck').disabled=['checking','downloading','installing'].includes(value.phase)
    $('closeUpdates').disabled=value.phase==='installing'
    $('updateDownload').hidden=!value.canDownload||['checking','downloading','ready','installing'].includes(value.phase)
    $('updateCancel').hidden=value.phase!=='downloading';$('updateInstall').hidden=value.phase!=='ready'
    $('updateProgressBox').hidden=!['downloading','ready','installing'].includes(value.phase)
    $('updateProgressFill').style.width=(value.progress||0)+'%'
    $('updateDownloadSize').textContent=value.phase==='installing'?'正在准备'+(value.kind==='patch'?'小包':'安装')+'更新；请稍候，程序将自动重启':value.total?`${(value.bytes/1048576||0).toFixed(1)} / ${(value.total/1048576).toFixed(1)} MiB`:'更新包已校验'
    $('updateNotes').hidden=!value.notes;$('updateNotes').textContent=value.notes||''
  }
  window.api.onUpdateStatus(renderUpdate)
  $('updateDialog').addEventListener('cancel',event=>{if(updateValue?.phase==='installing')event.preventDefault()})
  action('openUpdates',async()=>{renderUpdate(await window.api.updateState());$('updateDialog').showModal()})
  action('closeUpdates',()=>$('updateDialog').close())
  action('updateCheck',()=>window.api.checkUpdates().then(renderUpdate))
  action('updateDownload',()=>window.api.downloadUpdate().then(renderUpdate))
  action('updateCancel',()=>window.api.cancelUpdate().then(renderUpdate))
  action('updateInstall',async()=>{
    if(state.busy||state.exportBusy||integrityBusy||profileBusy||lexiconEditor.state.busy||lexiconEditor.isDirty()||profileDirty()){toast('请先完成当前任务，并保存词库与模型配置。',true);return}
    $('updateDialog').close()
    if(!await confirmResultNavigation('安装更新将关闭星译官，请确认已保存本次结果。','已完成，继续更新')){$('updateDialog').showModal();return}
    if(!await AppDialogs.ask({title:'安装新版本？',message:'即将关闭星译官并打开已校验的更新安装包。模型配置、词库和历史记录会保留。',accept:'关闭并安装',cancel:'稍后安装'})){$('updateDialog').showModal();return}
    $('updateDialog').showModal();renderUpdate({...updateValue,phase:'installing',progress:0,message:'正在准备更新，完成后自动重启…'})
    try{await window.api.installUpdate()}catch(error){const value=await window.api.updateState();renderUpdate({...value,message:error.message});if(!$('updateDialog').open)$('updateDialog').showModal()}
  })
  window.Community={get busy(){return teamBusy},get authorizationDirty(){return !!$('teamToken').value}}
})()
