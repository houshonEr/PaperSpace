export const EXPORT_PREFS_KEY = 'paper-reading-export-prefs'

export const SECTION_ORDER = [
  'meta',
  'abstract',
  'imported',
  'ai',
  'outline',
  'notes',
  'annotations',
  'bilingual',
]

export const SECTION_META = {
  meta: { label: '文献信息', defaultChecked: true, unit: '' },
  abstract: { label: '论文摘要', defaultChecked: true, unit: '' },
  imported: { label: '导入总结', defaultChecked: true, unit: '' },
  ai: { label: 'AI 总结', defaultChecked: true, unit: '' },
  outline: { label: '章节大纲', defaultChecked: true, unit: '节' },
  notes: { label: '整篇笔记', defaultChecked: true, unit: '' },
  annotations: { label: '批注与高亮', defaultChecked: true, unit: '条' },
  bilingual: { label: '双语译文', defaultChecked: false, unit: '段' },
}

const FORMAT_LABELS = {
  md: 'Markdown (.md)',
  docx: 'Word (.docx)',
}

const DESTINATION_LABELS = {
  download: '下载',
  archive: '保存到论文文件夹',
}

function safeLocalStorage() {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null
  } catch {
    return null
  }
}

export function loadExportPrefs(storage = safeLocalStorage()) {
  const fallback = { sections: {}, format: null, destination: null }
  if (!storage) return fallback
  try {
    const raw = storage.getItem(EXPORT_PREFS_KEY)
    if (!raw) return fallback
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return fallback
    const sections = {}
    if (parsed.sections && typeof parsed.sections === 'object' && !Array.isArray(parsed.sections)) {
      for (const id of SECTION_ORDER) {
        if (typeof parsed.sections[id] === 'boolean') {
          sections[id] = parsed.sections[id]
        }
      }
    }
    const format = parsed.format === 'md' || parsed.format === 'docx' ? parsed.format : null
    const destination = parsed.destination === 'download' || parsed.destination === 'archive'
      ? parsed.destination
      : null
    return { sections, format, destination }
  } catch {
    return fallback
  }
}

export function saveExportPrefs(prefs, storage = safeLocalStorage()) {
  if (!storage || !prefs || typeof prefs !== 'object') return
  const sections = {}
  if (prefs.sections && typeof prefs.sections === 'object') {
    for (const id of SECTION_ORDER) {
      if (typeof prefs.sections[id] === 'boolean') {
        sections[id] = prefs.sections[id]
      }
    }
  }
  const clean = { sections }
  if (prefs.format === 'md' || prefs.format === 'docx') clean.format = prefs.format
  if (prefs.destination === 'download' || prefs.destination === 'archive') clean.destination = prefs.destination
  try {
    storage.setItem(EXPORT_PREFS_KEY, JSON.stringify(clean))
  } catch {
    // ignore storage quota or privacy errors
  }
}

export function normalizeCapabilities(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error('导出能力数据格式异常')
  }
  const rawAvail = data.available && typeof data.available === 'object' && !Array.isArray(data.available)
    ? data.available
    : {}
  const listedIds = []
  const available = {}
  for (const id of SECTION_ORDER) {
    if (Object.hasOwn(rawAvail, id)) {
      listedIds.push(id)
      available[id] = Boolean(rawAvail[id])
    }
  }

  const rawCounts = data.counts && typeof data.counts === 'object' && !Array.isArray(data.counts)
    ? data.counts
    : {}
  const counts = {}
  for (const id of listedIds) {
    const val = rawCounts[id]
    if (typeof val === 'number' && Number.isFinite(val) && val >= 0) {
      counts[id] = Math.floor(val)
    }
  }

  const rawFormats = Array.isArray(data.formats) ? data.formats : ['md']
  const formats = []
  for (const fmt of rawFormats) {
    if ((fmt === 'md' || fmt === 'docx') && !formats.includes(fmt)) {
      formats.push(fmt)
    }
  }
  if (!formats.length) formats.push('md')

  const rawDestinations = Array.isArray(data.destinations) ? data.destinations : ['download']
  const destinations = []
  for (const dest of rawDestinations) {
    if ((dest === 'download' || dest === 'archive') && !destinations.includes(dest)) {
      destinations.push(dest)
    }
  }
  if (!destinations.length) destinations.push('download')

  const links = Boolean(data.links)
  return { listedIds, available, counts, formats, destinations, links }
}

export function resolveSectionChecked(id, available, prefs) {
  if (!available || !available[id]) return false
  if (prefs?.sections && typeof prefs.sections[id] === 'boolean') {
    return prefs.sections[id]
  }
  return Boolean(SECTION_META[id]?.defaultChecked)
}

export function resolveAllowedChoice(allowed, preferred, fallback) {
  if (Array.isArray(allowed) && allowed.length) {
    if (preferred && allowed.includes(preferred)) return preferred
    return allowed[0]
  }
  return fallback
}

export function buildExportPayload({ sections, format, destination, policy }) {
  const picked = new Set(Array.isArray(sections) ? sections : [])
  const ordered = SECTION_ORDER.filter(id => picked.has(id))
  const normalizedDest = destination === 'archive' ? 'archive' : 'download'
  const normalizedPolicy = normalizedDest === 'archive' && policy === 'overwrite'
    ? 'overwrite'
    : 'version'
  return {
    sections: ordered,
    format: format === 'docx' ? 'docx' : 'md',
    destination: normalizedDest,
    policy: normalizedPolicy,
  }
}

function sanitizeDownloadFilename(name) {
  if (typeof name !== 'string') return ''
  const base = name.split(/[\\/]/).pop() || ''
  return base.replace(/[\x00-\x1f]/g, '').trim()
}

export function parseContentDispositionFilename(header) {
  if (typeof header !== 'string' || !header.trim()) return ''
  const extMatch = header.match(/filename\*\s*=\s*(?:"([^"]+)"|([^;]+))/i)
  if (extMatch) {
    const raw = (extMatch[1] || extMatch[2] || '').trim()
    const parts = raw.match(/^([^']*)'[^']*'(.*)$/)
    const encoded = parts ? parts[2] : raw
    try {
      const decoded = decodeURIComponent(encoded.trim())
      const clean = sanitizeDownloadFilename(decoded)
      if (clean) return clean
    } catch {
      // fall through to standard filename parameter
    }
  }
  const quoted = header.match(/filename\s*=\s*"((?:\\.|[^"\\])*)"/i)
  if (quoted) {
    const unescaped = quoted[1].replace(/\\(.)/g, '$1').trim()
    const clean = sanitizeDownloadFilename(unescaped)
    if (clean) return clean
  }
  const plain = header.match(/filename\s*=\s*([^;]+)/i)
  if (plain) {
    const clean = sanitizeDownloadFilename(plain[1].trim())
    if (clean) return clean
  }
  return ''
}

export function buildFallbackFilename(title, format) {
  const safe = (typeof title === 'string' ? title : '')
    .replace(/[<>:"/\\|?*\x00-\x1f]/g, '_')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 60) || 'paper'
  const ext = format === 'docx' ? 'docx' : 'md'
  return `${safe}-阅读成果.${ext}`
}

export async function parseErrorResponse(res, fallback) {
  try {
    const text = await res.text()
    if (!text || !text.trim()) return fallback
    try {
      const parsed = JSON.parse(text)
      if (typeof parsed === 'string' && parsed.trim()) return parsed.trim()
      if (parsed && typeof parsed === 'object') {
        for (const field of ['error', 'message', 'detail']) {
          if (typeof parsed[field] === 'string' && parsed[field].trim()) {
            return parsed[field].trim()
          }
        }
      }
    } catch {
      const trimmed = text.trim()
      if (trimmed && trimmed.length <= 240 && !trimmed.startsWith('<')) return trimmed
    }
  } catch {
    // ignore body read error
  }
  return fallback
}

function formatSectionMeta(id, isAvailable, counts) {
  if (!isAvailable) return { text: '暂无', hasCount: false }
  const count = counts?.[id]
  if (typeof count === 'number' && count > 0) {
    const unit = SECTION_META[id]?.unit || '项'
    return { text: `${count} ${unit}`, hasCount: true }
  }
  return { text: '可导出', hasCount: false }
}

export function initExport(opts) {
  const {
    key,
    token,
    getTitle,
    hasUnsavedNotes,
    hasUnsavedImport,
  } = opts || {}

  const $ = id => document.getElementById(id)
  const triggerBtn = $('exportBtn')
  const dialog = $('exportDialog')
  if (!triggerBtn || !dialog) {
    return {
      open() {},
      close() {},
      isOpen: () => false,
    }
  }

  const shell = dialog.querySelector('.ps-ex-shell')
  const closeBtn = $('exportClose')
  const cancelBtn = $('exportCancel')
  const confirmBtn = $('exportConfirm')
  const linksHint = $('exportLinksHint')
  const unsavedWarn = $('exportUnsavedWarn')
  const loadStateBox = $('exportLoadState')
  const loadStateText = $('exportLoadText')
  const reloadBtn = $('exportReloadBtn')
  const bodyEl = $('exportBody')
  const sectionList = $('exportSectionList')
  const sectionSummary = $('exportSectionSummary')
  const sectionHint = $('exportSectionHint')
  const formatSelect = $('exportFormat')
  const destinationSelect = $('exportDestination')
  const policyField = $('exportPolicyField')
  const policySelect = $('exportPolicy')
  const overwriteWarn = $('exportOverwriteWarn')
  const statusEl = $('exportStatus')

  const endpoint = '/reading-export/' + encodeURIComponent(key || '')

  let sessionSeq = 0
  let loadState = 'idle' // idle | loading | ready | error
  let capabilities = null
  let submitting = false
  let getController = null
  let submitController = null
  let checkboxMap = new Map()

  function isOpen() {
    return Boolean(dialog.open)
  }

  function rememberSection(id, checked) {
    if (!SECTION_ORDER.includes(id)) return
    const prefs = loadExportPrefs()
    prefs.sections[id] = Boolean(checked)
    saveExportPrefs(prefs)
  }

  function rememberFormat(fmt) {
    if (fmt !== 'md' && fmt !== 'docx') return
    const prefs = loadExportPrefs()
    prefs.format = fmt
    saveExportPrefs(prefs)
  }

  function rememberDestination(dest) {
    if (dest !== 'download' && dest !== 'archive') return
    const prefs = loadExportPrefs()
    prefs.destination = dest
    saveExportPrefs(prefs)
  }

  function setStatus(message = '', state = '') {
    if (!message) {
      statusEl.hidden = true
      statusEl.textContent = ''
      statusEl.removeAttribute('data-state')
      statusEl.setAttribute('role', 'status')
      return
    }
    statusEl.hidden = false
    statusEl.textContent = message
    if (state) statusEl.dataset.state = state
    else statusEl.removeAttribute('data-state')
    statusEl.setAttribute('role', state === 'error' ? 'alert' : 'status')
  }

  function updateUnsavedBanner() {
    const notesDirty = Boolean(hasUnsavedNotes?.())
    const importDirty = Boolean(hasUnsavedImport?.())
    if (!notesDirty && !importDirty) {
      unsavedWarn.hidden = true
      unsavedWarn.textContent = ''
      return
    }
    let text = ''
    if (notesDirty && importDirty) {
      text = '当前有未保存的笔记/批注与导入总结草稿。本次仅导出已保存内容，正在编辑的数据不会被丢弃。'
    } else if (notesDirty) {
      text = '当前有未保存的笔记或批注。本次仅导出已保存内容，正在编辑的数据不会被丢弃。'
    } else {
      text = '当前有未保存的导入总结草稿。本次仅导出已保存内容，正在编辑的数据不会被丢弃。'
    }
    unsavedWarn.textContent = text
    unsavedWarn.hidden = false
  }

  function getSelectedSections() {
    const selected = []
    if (!capabilities) return selected
    for (const id of capabilities.listedIds) {
      const cb = checkboxMap.get(id)
      if (cb && cb.checked && capabilities.available[id]) {
        selected.push(id)
      }
    }
    return selected
  }

  function syncPolicyUI() {
    const canArchive = Boolean(capabilities?.destinations.includes('archive'))
    const isArchive = canArchive && destinationSelect.value === 'archive'
    policyField.hidden = !isArchive
    if (!isArchive) {
      policySelect.value = 'version'
    }
    const isOverwrite = isArchive && policySelect.value === 'overwrite'
    overwriteWarn.hidden = !isOverwrite
    if (isOverwrite) {
      confirmBtn.dataset.danger = 'true'
    } else {
      confirmBtn.removeAttribute('data-danger')
    }
    if (!submitting) {
      if (isOverwrite) confirmBtn.textContent = '覆盖并保存'
      else if (isArchive) confirmBtn.textContent = '保存到论文文件夹'
      else confirmBtn.textContent = '导出下载'
    }
  }

  function syncControls() {
    const ready = loadState === 'ready' && Boolean(capabilities)
    for (const [id, cb] of checkboxMap.entries()) {
      const isAvail = Boolean(capabilities?.available?.[id])
      cb.disabled = submitting || !ready || !isAvail
    }
    formatSelect.disabled = submitting || !ready
    destinationSelect.disabled = submitting || !ready
    policySelect.disabled = submitting || !ready

    const availableCount = ready
      ? capabilities.listedIds.filter(id => capabilities.available[id]).length
      : 0
    const selectedCount = ready ? getSelectedSections().length : 0

    if (ready) {
      sectionSummary.textContent = `已选 ${selectedCount} / ${availableCount} 项`
      if (availableCount === 0) {
        sectionHint.hidden = false
        sectionHint.dataset.state = 'warn'
        sectionHint.textContent = '当前论文暂无可导出的阅读成果。'
      } else if (selectedCount === 0) {
        sectionHint.hidden = false
        sectionHint.dataset.state = 'warn'
        sectionHint.textContent = '请至少选择一项要导出的内容。'
      } else {
        sectionHint.hidden = true
        sectionHint.removeAttribute('data-state')
        sectionHint.textContent = ''
      }
    } else {
      sectionSummary.textContent = ''
      sectionHint.hidden = true
      sectionHint.textContent = ''
    }

    syncPolicyUI()

    if (submitting) {
      confirmBtn.disabled = true
      confirmBtn.textContent = '正在导出…'
      dialog.setAttribute('aria-busy', 'true')
    } else {
      dialog.removeAttribute('aria-busy')
      confirmBtn.disabled = !ready || selectedCount === 0
    }
  }

  function populateSelect(selectEl, values, labels, preferred, fallback) {
    selectEl.replaceChildren()
    for (const val of values) {
      const option = document.createElement('option')
      option.value = val
      option.textContent = labels[val] || val
      selectEl.append(option)
    }
    const chosen = resolveAllowedChoice(values, preferred, fallback)
    selectEl.value = chosen
  }

  function renderCapabilities(caps) {
    capabilities = caps
    const prefs = loadExportPrefs()

    linksHint.hidden = !caps.links
    checkboxMap = new Map()
    sectionList.replaceChildren()

    const frag = document.createDocumentFragment()
    for (const id of caps.listedIds) {
      const isAvail = Boolean(caps.available[id])
      const meta = SECTION_META[id] || { label: id, defaultChecked: true, unit: '' }
      const item = document.createElement('label')
      item.className = 'ps-ex-item'
      item.dataset.section = id
      item.dataset.available = isAvail ? 'true' : 'false'

      const cb = document.createElement('input')
      cb.type = 'checkbox'
      cb.value = id
      cb.disabled = !isAvail
      cb.checked = resolveSectionChecked(id, caps.available, prefs)
      cb.addEventListener('change', () => {
        if (!isAvail || submitting) return
        rememberSection(id, cb.checked)
        setStatus()
        syncControls()
      })

      const nameEl = document.createElement('span')
      nameEl.className = 'ps-ex-name'
      nameEl.textContent = meta.label

      const metaInfo = formatSectionMeta(id, isAvail, caps.counts)
      const metaEl = document.createElement('span')
      metaEl.className = 'ps-ex-meta'
      metaEl.textContent = metaInfo.text
      if (metaInfo.hasCount) metaEl.dataset.hasCount = 'true'

      item.append(cb, nameEl, metaEl)
      frag.append(item)
      checkboxMap.set(id, cb)
    }
    sectionList.append(frag)

    populateSelect(formatSelect, caps.formats, FORMAT_LABELS, prefs.format, 'md')
    populateSelect(destinationSelect, caps.destinations, DESTINATION_LABELS, prefs.destination, 'download')

    // Overwrite must never default on open; always reset to version.
    policySelect.value = 'version'

    loadState = 'ready'
    loadStateBox.hidden = true
    bodyEl.hidden = false
    syncControls()
  }

  async function loadCapabilities(seq) {
    if (getController) {
      getController.abort()
      getController = null
    }
    const ctrl = new AbortController()
    getController = ctrl

    loadState = 'loading'
    capabilities = null
    bodyEl.hidden = true
    linksHint.hidden = true
    loadStateBox.hidden = false
    loadStateBox.dataset.state = 'loading'
    loadStateText.textContent = '正在读取可导出内容…'
    reloadBtn.hidden = true
    syncControls()

    try {
      const res = await fetch(endpoint, {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        signal: ctrl.signal,
      })
      if (seq !== sessionSeq || !isOpen()) return
      if (!res.ok) {
        const msg = await parseErrorResponse(res, '无法读取可导出内容，请稍后重试')
        throw new Error(msg)
      }
      let data
      try {
        data = await res.json()
      } catch {
        throw new Error('导出能力返回数据格式异常')
      }
      if (seq !== sessionSeq || !isOpen()) return
      const caps = normalizeCapabilities(data)
      renderCapabilities(caps)
    } catch (err) {
      if (err?.name === 'AbortError') return
      if (seq !== sessionSeq || !isOpen()) return
      loadState = 'error'
      capabilities = null
      bodyEl.hidden = true
      loadStateBox.hidden = false
      loadStateBox.dataset.state = 'error'
      loadStateText.textContent = err?.message || '无法读取可导出内容，请检查本地服务状态'
      reloadBtn.hidden = false
      syncControls()
    } finally {
      if (getController === ctrl) getController = null
    }
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    a.style.display = 'none'
    document.body.append(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  async function submitExport() {
    if (submitting || loadState !== 'ready' || !capabilities) return
    updateUnsavedBanner()
    const sections = getSelectedSections()
    if (!sections.length) {
      syncControls()
      return
    }

    const seq = sessionSeq
    const payload = buildExportPayload({
      sections,
      format: formatSelect.value,
      destination: destinationSelect.value,
      policy: policySelect.value,
    })

    if (payload.destination === 'archive' && payload.policy === 'overwrite' &&
        !window.confirm('如已存在同名阅读成果，将替换该文件。确定继续吗？')) {
      policySelect.value = 'version'
      syncControls()
      return
    }
    submitting = true
    setStatus(payload.destination === 'archive' ? '正在保存到论文文件夹…' : '正在生成导出文件…', 'busy')
    syncControls()

    const ctrl = new AbortController()
    submitController = ctrl

    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-Key': token || '',
        },
        body: JSON.stringify(payload),
        signal: ctrl.signal,
      })

      if (seq !== sessionSeq || !isOpen()) return

      if (!res.ok) {
        const msg = await parseErrorResponse(res, '导出失败，请稍后重试')
        throw new Error(msg)
      }

      if (payload.destination === 'download') {
        const disposition = res.headers.get('Content-Disposition') || ''
        const filename = parseContentDispositionFilename(disposition)
          || buildFallbackFilename(getTitle?.(), payload.format)
        const blob = await res.blob()
        if (seq !== sessionSeq || !isOpen()) return
        triggerBlobDownload(blob, filename)
        setStatus(`已开始下载：${filename}`, 'success')
      } else {
        let result
        try {
          result = await res.json()
        } catch {
          throw new Error('保存结果格式异常，请检查目标文件夹')
        }
        if (seq !== sessionSeq || !isOpen()) return
        const folder = typeof result?.folder === 'string' && result.folder.trim()
          ? result.folder.trim()
          : '阅读成果'
        const filename = typeof result?.filename === 'string' && result.filename.trim()
          ? result.filename.trim()
          : ''
        // Require explicit re-selection for overwrite on any subsequent export.
        if (payload.policy === 'overwrite') {
          policySelect.value = 'version'
        }
        setStatus(
          filename
            ? `已保存到论文文件夹「${folder}」：${filename}`
            : `已保存到论文文件夹「${folder}」`,
          'success'
        )
      }
    } catch (err) {
      if (err?.name === 'AbortError') return
      if (seq !== sessionSeq || !isOpen()) return
      setStatus(err?.message || '导出失败，请稍后重试', 'error')
    } finally {
      if (submitController === ctrl) submitController = null
      if (seq === sessionSeq) {
        submitting = false
        syncControls()
      }
    }
  }

  function resetDialogState() {
    sessionSeq++
    if (getController) {
      getController.abort()
      getController = null
    }
    if (submitController) {
      submitController.abort()
      submitController = null
    }
    submitting = false
    loadState = 'idle'
    capabilities = null
    checkboxMap = new Map()
    policySelect.value = 'version'
    policyField.hidden = true
    overwriteWarn.hidden = true
    linksHint.hidden = true
    setStatus()
    dialog.removeAttribute('aria-busy')
    triggerBtn.setAttribute('aria-expanded', 'false')
  }

  function open() {
    if (isOpen()) return
    resetDialogState()
    const seq = sessionSeq
    updateUnsavedBanner()
    triggerBtn.setAttribute('aria-expanded', 'true')
    if (typeof dialog.showModal === 'function') {
      dialog.showModal()
    } else {
      dialog.setAttribute('open', '')
    }
    loadCapabilities(seq)
  }

  function close() {
    resetDialogState()
    if (dialog.open) {
      if (typeof dialog.close === 'function') dialog.close()
      else dialog.removeAttribute('open')
    }
    if (typeof triggerBtn.focus === 'function') {
      triggerBtn.focus({ preventScroll: true })
    }
  }

  triggerBtn.addEventListener('click', () => open())
  closeBtn.addEventListener('click', () => close())
  cancelBtn.addEventListener('click', () => close())
  reloadBtn.addEventListener('click', () => {
    if (!isOpen() || submitting) return
    setStatus()
    loadCapabilities(sessionSeq)
  })
  confirmBtn.addEventListener('click', () => {
    submitExport()
  })

  formatSelect.addEventListener('change', () => {
    if (submitting) return
    rememberFormat(formatSelect.value)
    setStatus()
  })
  destinationSelect.addEventListener('change', () => {
    if (submitting) return
    rememberDestination(destinationSelect.value)
    // Switching destination resets policy to safe default.
    policySelect.value = 'version'
    setStatus()
    syncPolicyUI()
  })
  policySelect.addEventListener('change', () => {
    if (submitting) return
    // Intentionally NOT remembered: overwrite must be explicitly chosen each time.
    setStatus()
    syncPolicyUI()
  })

  dialog.addEventListener('cancel', e => {
    e.preventDefault()
    close()
  })
  dialog.addEventListener('close', () => {
    if (!dialog.open) resetDialogState()
  })
  dialog.addEventListener('click', e => {
    if (e.target !== dialog || !shell) return
    if (e.clientX === 0 && e.clientY === 0) return
    const rect = shell.getBoundingClientRect()
    const inside = e.clientX >= rect.left && e.clientX <= rect.right
      && e.clientY >= rect.top && e.clientY <= rect.bottom
    if (!inside) close()
  })
  dialog.addEventListener('keydown', e => {
    if (e.isComposing || e.keyCode === 229) return
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter' && !confirmBtn.disabled && !submitting) {
      e.preventDefault()
      submitExport()
    }
  })

  return {
    open,
    close,
    isOpen,
  }
}
