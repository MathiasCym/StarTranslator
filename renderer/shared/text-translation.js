/* The same plain-text editor is used by desktop and the owned LAN session. */
;(() => {
  window.StarTextTranslation = { mount({ button, request, prefix, host, languagesPath, openLanguagePacks, readImage, onOpen = () => true, onClose = () => {}, ready = async () => {} }) {
    const dialog = host || document.createElement('section')
    const icon = path => `<svg class="text-icon" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${path}"/></svg>`
    dialog.className = 'text-translator text-inline'
    dialog.hidden = true
    dialog.setAttribute('aria-labelledby', 'textTranslationTitle')
    dialog.innerHTML = `<h2 id="textTranslationTitle" class="sr-only">文本翻译</h2>
      <div class="text-toolbar">
        <label>源语言 <select data-source-language aria-label="文本源语言"></select></label>
        <button type="button" data-swap aria-label="交换语言，已有完整译文时同时交换文本" title="交换语言">${icon('M3 7h18l-4-4m4 14H3l4 4')}</button>
        <label>目标语言 <select data-target-language aria-label="文本目标语言"></select></label>
      </div>
      <div class="text-editors">
        <section class="text-pane">
          <div class="text-editor-heading"><label for="textSource">原文</label><span data-count>0 / 20,000 字符</span>
            ${readImage ? `<button type="button" data-image title="提取图片中的文字，追加到原文框">${icon('M3 4h18v16H3zM3 16l6-6 5 5 3-3 4 4M15 8h1')}图片转文字</button>` : ''}
            <button type="button" data-clear>${icon('M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7')}清空</button>
          </div>
          <textarea id="textSource" data-source maxlength="20000" placeholder="粘贴或输入需要翻译的文本…" spellcheck="false"></textarea>
        </section>
        <section class="text-pane">
          <div class="text-editor-heading"><label for="textTarget">译文</label>
            <button type="button" data-copy disabled>${icon('M8 8h12v13H8zM16 8V3H3v13h5')}复制译文</button>
          </div>
          <textarea id="textTarget" data-target readonly placeholder="译文将在这里显示…" spellcheck="false"></textarea>
        </section>
      </div>
      <div class="text-feedback"><p id="textOfflineNotice" class="offline-translation-notice" hidden>离线翻译可能出现漏译或误译，请核对关键内容。</p><progress max="100" hidden aria-label="文本翻译进度"></progress><p data-status role="status" aria-live="polite"></p><p data-error role="alert" hidden></p></div>
      <footer class="text-actions">
        <div class="translation-engine-actions">
          <fieldset class="translation-engine-choice" data-engine>
            <legend class="sr-only">文本翻译引擎</legend>
            <label><input class="sr-only" type="radio" name="textEngine" value="configured" checked><span>模型翻译</span></label>
            <label><input class="sr-only" type="radio" name="textEngine" value="offline" aria-describedby="textOfflineNotice"><span>离线翻译</span></label>
          </fieldset>
          ${openLanguagePacks ? '<button class="engine-packs" type="button" data-language-packs aria-label="管理离线语言包" aria-haspopup="dialog" aria-controls="offlineLanguagePacks" hidden>语言包</button>' : ''}
        </div>
        <button type="button" data-retry hidden>${icon('M4 11a8 8 0 1 1 2 7M4 4v7h7')}重试未完成段落</button><button type="button" data-cancel hidden>${icon('M6 6h12v12H6z')}取消翻译</button><button type="button" data-start class="primary">${icon('M3 12h18m-7-7 7 7-7 7')}开始翻译</button></footer>`
    if (!host) document.querySelector('main').append(dialog)
    const find = selector => dialog.querySelector(selector)
    const source = find('[data-source]'), target = find('[data-target]'), sourceLanguage = find('[data-source-language]'), targetLanguage = find('[data-target-language]')
    const engine=find('[data-engine]'), offline=find('[name=textEngine][value=offline]'), packsButton=find('[data-language-packs]')
    const status = find('[data-status]'), errorBox = find('[data-error]'), progress = find('progress')
    let active = null, busy = false, complete = false, submitting = false, polling = false, inputSnapshot = null, languagesReady = false, opening = false
    let onlinePair = null
    const matches = () => inputSnapshot && source.value === inputSnapshot.text && sourceLanguage.value === inputSnapshot.source_language && targetLanguage.value === inputSnapshot.target_language && offline.checked === (inputSnapshot.translation_engine === 'offline')
    function message(text, error = false) {
      if (error) { errorBox.textContent = text; errorBox.hidden = false }
      else { status.textContent = text; errorBox.hidden = true }
    }
    function controls() {
      const locked = busy || submitting
      source.disabled = sourceLanguage.disabled = targetLanguage.disabled = locked
      engine.disabled=locked
      if (packsButton) packsButton.hidden = !offline.checked
      find('#textOfflineNotice').hidden = !offline.checked
      find('[data-start]').disabled = locked || !languagesReady || sourceLanguage.value === targetLanguage.value || !source.value.trim()
      find('[data-swap]').disabled = locked || !languagesReady
      find('[data-clear]').disabled = locked
      if (readImage) find('[data-image]').disabled = locked || !languagesReady || !window.StarDocumentLanguages.names[sourceLanguage.value]
      find('[data-cancel]').hidden = !busy
      find('[data-copy]').disabled = !target.value || locked
      find('[data-retry]').hidden = locked || !active || complete || !matches()
      dialog.setAttribute('aria-busy', String(locked))
    }
    function languageControls() {
      const languages = window.StarDocumentLanguages
      for (const option of sourceLanguage.options) {
        option.disabled = option.hidden = offline.checked && !languages.names[option.value]
      }
      if (offline.checked && !languages.names[sourceLanguage.value]) sourceLanguage.value = 'zh-CN'
      if (offline.checked) targetLanguage.value = languages.preferredTarget(sourceLanguage.value,targetLanguage.value,true)
      for (const option of targetLanguage.options) {
        option.disabled = option.hidden = offline.checked && !languages.targetAvailable(sourceLanguage.value,option.value,true)
      }
      source.lang = sourceLanguage.value; target.lang = targetLanguage.value
      controls()
    }
    function show(job) {
      active = job.id; busy = ['queued', 'running'].includes(job.status)
      progress.hidden = !busy
      progress.value = job.percent || 0
      if (job.result) { target.value = job.result.translation; complete = job.result.complete === true }
      message((busy ? `${job.done} / ${job.total} 段 · ` : '') + job.message + (job.warning ? '。' + job.warning : ''))
      if (job.error) message(job.error, true)
      else if (!busy && job.result && !complete) {
        const errors = job.result.blocks.filter(block => block.error).map(block => block.error)
        if (errors.length) message([...new Set(errors)].join('\n'), true)
      }
      controls()
    }
    async function poll() {
      if (polling) return
      polling = true
      try {
        while (busy && active) {
          await new Promise(resolve => setTimeout(resolve, 700))
          try { show(await request('GET', `${prefix}/${active}`)) }
          catch (error) {
            // A failed status request does not mean the accepted work stopped.
            message('暂时无法读取进度，将自动重连。' + error.message, true)
            await new Promise(resolve => setTimeout(resolve, 2500))
          }
        }
      } finally { polling = false }
    }
    async function start(retry) {
      if (busy || submitting) return
      submitting = true; controls(); message('正在提交文本翻译…')
      try {
        await ready()
        if (!languagesReady || sourceLanguage.value === targetLanguage.value) throw Error('请选择不同的源语言和目标语言。')
        const body = { text: source.value, source_language: sourceLanguage.value, target_language: targetLanguage.value, kind: 'text' }
        if (offline.checked) body.translation_engine='offline'
        if (retry && active) body.retry_of = active
        const job = await request('POST', prefix, body)
        inputSnapshot = { ...body }
        target.value = ''; complete = false; show(job)
        poll()
      } catch (error) { message(error.message, true) }
      finally { submitting = false; controls() }
    }
    async function open() {
      if (opening) return
      opening = true
      try {
        if (dialog.hidden && await onOpen() === false) return
        dialog.hidden = false; button.setAttribute('aria-pressed','true'); source.focus(); controls()
        if (!languagesReady) {
          message('正在读取可用语言…')
          await ready()
          const data = await request('GET', languagesPath)
          if (!Array.isArray(data.languages) || data.languages.length < 2) throw Error('支持的语言暂未读取，请返回后重新打开。')
          for (const select of [sourceLanguage,targetLanguage]) select.replaceChildren(...data.languages.map(language => new Option(language.name,language.code)))
          sourceLanguage.value = 'zh-CN'; targetLanguage.value = 'en-US'; languagesReady = true
          message(data.warning || '', !!data.warning)
          languageControls()
        }
      } catch (error) { message(error.message + ' 可再次点击“文本翻译”重试。',true) }
      finally { opening = false }
    }
    function close() { dialog.hidden = true; button.setAttribute('aria-pressed','false'); onClose() }
    button.addEventListener('click', open)
    find('[data-start]').onclick = () => start(false)
    find('[data-retry]').onclick = () => start(true)
    engine.onchange = () => {
      if (offline.checked && languagesReady) onlinePair = [sourceLanguage.value,targetLanguage.value]
      else if (onlinePair) [sourceLanguage.value,targetLanguage.value] = onlinePair
      languageControls()
    }
    if (packsButton) packsButton.onclick = openLanguagePacks
    find('[data-cancel]').onclick = async () => {
      try { await request('POST', `${prefix}/${active}/cancel`, {}); message('正在结束当前请求，完成部分会保留。') }
      catch (error) { message(error.message, true) }
    }
    source.addEventListener('input', () => { find('[data-count]').textContent = `${source.value.length.toLocaleString()} / 20,000 字符`; controls() })
    for (const select of [sourceLanguage,targetLanguage]) select.onchange = languageControls
    if (readImage) find('[data-image]').onclick = async () => {
      submitting = true
      controls()
      try {
        const text = await readImage(sourceLanguage.value)
        if (text) {
          const next = [source.value, text].filter(Boolean).join('\n')
          if (next.length > source.maxLength) throw Error('加入图片文字后超出文本长度上限。')
          source.value = next
          target.value = ''
          complete = false
          active = null
          source.dispatchEvent(new Event('input'))
          message('')
        }
      } catch (error) { message(error.message, true) }
      finally { submitting = false; controls() }
    }
    find('[data-clear]').onclick = () => {
      source.value = target.value = ''; complete = false; active = null; source.dispatchEvent(new Event('input'))
      message(''); source.focus()
    }
    find('[data-swap]').onclick = () => {
      const reuse = complete && matches(), previousLanguage = sourceLanguage.value
      sourceLanguage.value = targetLanguage.value; targetLanguage.value = previousLanguage
      if (reuse) { const original = source.value; source.value = target.value; target.value = original }
      else target.value = ''
      complete = false; active = null; source.dispatchEvent(new Event('input')); source.focus()
      languageControls()
      message(reuse ? '已交换语言与文本，请点击“开始翻译”。' : '已交换语言，请核对原文后开始翻译。')
    }
    find('[data-copy]').onclick = async () => {
      try { await navigator.clipboard.writeText(target.value); message('已复制' + (complete ? '译文。' : '当前结果；标记的未完成段落仍需重试。')) }
      catch { target.focus(); target.select(); message('已选中译文，请按 Ctrl+C 复制。') }
    }
    source.addEventListener('keydown', event => {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') { event.preventDefault(); start(false) }
    })
    controls()
    return { element:dialog, open, close, get busy() { return busy || submitting } }
  } }
})()
