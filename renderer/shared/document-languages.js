'use strict'
window.StarDocumentLanguages = (() => {
  const names = { 'zh-CN':'简体中文', 'en-US':'英语', 'zh-Hant-TW':'繁体中文', 'ja-JP':'日语', ko:'韩语' }
  const legacy = { 'zh-en':['zh-CN','en-US'], 'en-zh':['en-US','zh-CN'] }
  function pair(value) {
    const values = legacy[value] || String(value || '').split('>')
    return values.length === 2 && names[values[0]] && names[values[1]] && values[0] !== values[1] ? values : legacy['zh-en']
  }
  function direction(src,dst) { return src === 'zh-CN' && dst === 'en-US' ? 'zh-en' : src === 'en-US' && dst === 'zh-CN' ? 'en-zh' : src+'>'+dst }
  function configure(select,kind,value) {
    const [src,dst] = pair(value), check = kind === 'check'
    select.replaceChildren()
    for (const source of Object.keys(names)) {
      if (check) {
        const option = document.createElement('option'); option.value = direction(source === 'zh-CN' ? 'en-US' : 'zh-CN',source); option.textContent = names[source]; select.append(option)
      } else {
        const group = document.createElement('optgroup'); group.label = names[source]+'原稿'
        for (const target of Object.keys(names).filter(code => code !== source)) {
          const option = document.createElement('option'); option.value = direction(source,target); option.textContent = names[source]+' → '+names[target]; group.append(option)
        }
        select.append(group)
      }
    }
    select.value = check ? direction(dst === 'zh-CN' ? 'en-US' : 'zh-CN',dst) : direction(src,dst)
    return select.value
  }
  function targetAvailable(source, target, offline) {
    if (source === target) return false
    if (!offline) return true
    return Boolean(names[source] && names[target] && (
      source === 'en-US' || target === 'en-US' || source === 'zh-CN' || target === 'zh-CN'
    ))
  }
  function preferredTarget(source, target, offline) {
    return targetAvailable(source,target,offline) ? target : source === 'en-US' ? 'zh-CN' : 'en-US'
  }
  function configurePair(sourceSelect,targetSelect,value,offline=false) {
    const [src,saved]=pair(value)
    const dst=preferredTarget(src,saved,offline)
    for (const [select,current,isTarget] of [[sourceSelect,src,false],[targetSelect,dst,true]]) {
      select.replaceChildren()
      for (const code of Object.keys(names)) {
        if (offline && isTarget && !targetAvailable(src,code,true)) continue
        const option=document.createElement('option');option.value=code;option.textContent=names[code]
        option.disabled=isTarget && code===src;select.append(option)
      }
      select.value=current
    }
    return direction(src,dst)
  }
  function mismatchMessage({ source, target, files }) {
    const details = files.slice(0, 6).map(item => item.file + ' · ' + item.language)
    if (files.length > 6) details.push('另有 ' + (files.length - 6) + ' 份文件语言不符')
    return ['当前方向为 ' + source + ' → ' + target + '。以下文件的主要语言与所选来源语种不同。', ...details].join('\n')
  }
  return { names, pair, direction, configure, configurePair, targetAvailable, preferredTarget, mismatchMessage }
})()
