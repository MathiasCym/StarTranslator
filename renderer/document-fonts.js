const documentFonts = (() => {
  const element = id => document.getElementById(id)
  const dialog = element('fontDialog')
  const picker = element('fontFile')
  const rows = element('fontRows')
  let saved = {}
  let paths = [], language = '', file = null, fonts = [], draft = {}, requestId = 0

  function update(mode, inputs, target) {
    paths = mode === 'translate' ? inputs.filter(path => /\.(docx|pdf)$/i.test(path)) : []
    if (target !== language) saved = {}
    language = target
    for (const path of Object.keys(saved)) {
      if (!paths.includes(path)) delete saved[path]
    }
  }

  function options() {
    return Object.keys(saved).length ? { document_fonts: saved } : {}
  }

  function select(label, entries, selected) {
    const control = document.createElement('select')
    control.setAttribute('aria-label', label)
    for (const [value, name] of entries) control.add(new Option(name, value))
    control.value = selected || ''
    return control
  }

  function render() {
    picker.textContent = file.path.split(/[\\/]/).pop()
    picker.title = file.path
    element('fontNote').hidden = !file.pdf
    rows.replaceChildren()
    element('fontReset').disabled = !file.roles.length
    if (!file.roles.length) {
      rows.textContent = '未识别到可设置字体的文字'
      return
    }
    const familyOptions = [['', '沿用原稿'], ...fonts.map(name => [name, name])]
    const weightOptions = [['', '原样'], ['bold', '加粗'], ['normal', '常规']]
    for (const role of file.roles) {
      const rule = draft[file.path]?.[role.id] || {}
      const label = document.createElement('span')
      label.textContent = role.label
      const family = select(role.label + '字体', familyOptions, rule.family)
      family.className = 'font-family'
      const weight = select(role.label + '粗细', weightOptions, rule.weight)
      for (const option of family.options) {
        option.style.fontFamily = option.value ? JSON.stringify(option.value) : 'system-ui'
      }
      const highlight = () => {
        family.title = family.selectedOptions[0].text
        family.style.fontFamily = family.value ? family.selectedOptions[0].style.fontFamily : ''
        family.style.fontWeight = weight.value || 'normal'
        label.classList.toggle('configured', !!(family.value || weight.value))
        family.classList.toggle('configured', !!family.value)
        weight.classList.toggle('configured', !!weight.value)
      }
      highlight()
      family.onchange = weight.onchange = () => {
        highlight()
        const rules = draft[file.path] ||= {}
        if (family.value || weight.value) rules[role.id] = { family: family.value, weight: weight.value }
        else delete rules[role.id]
      }
      rows.append(label, family, weight)
    }
  }

  async function open(path) {
    const loading = element('fontLoading')
    const target = language
    const current = ++requestId
    loading.textContent = '正在识别文档样式…'
    element('fontEditor').hidden = true
    element('fontApply').disabled = element('fontReset').disabled = true
    dialog.showModal()
    try {
      const result = await callApi('POST', '/api/document/fonts', { paths: [path], language: target })
      if (!dialog.open || target !== language || current !== requestId) return
      file = result.files[0]
      fonts = result.fonts.sort((a, b) => a.localeCompare(b, 'zh-CN'))
      draft = structuredClone(saved)
      const rules = draft[path] || {}
      for (const id of Object.keys(rules)) {
        if (!file.roles.some(role => role.id === id) || rules[id].family && !fonts.includes(rules[id].family)) delete rules[id]
      }
      loading.textContent = ''
      element('fontEditor').hidden = false
      element('fontApply').disabled = false
      render()
    } catch (error) {
      if (current === requestId) loading.textContent = error.message
    }
  }
  element('fontReset').onclick = () => { delete draft[file.path]; render() }
  element('fontClose').onclick = element('fontCancel').onclick = () => dialog.close()
  element('fontApply').onclick = () => {
    saved = Object.fromEntries(paths.filter(path => Object.keys(draft[path] || {}).length)
      .map(path => [path, draft[path]]))
    dialog.close()
    renderFiles()
  }
  return { update, options, open, configured: path => !!saved[path] }
})()
