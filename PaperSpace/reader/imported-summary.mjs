const $ = id => document.getElementById(id)

export const MAX_SUMMARY_CHARS = 100000
export const PROMPT_COLLAPSED_KEY = 'paper-import-prompt-collapsed'

export function sanitizeTitle(title) {
  const cleaned = String(title || '')
    .replace(/\s+/g, ' ')
    .replace(/[\x00-\x1f\x7f<>:"/\\|?*]/g, '_')
    .replace(/^[ .]+|[ .]+$/g, '')
    .slice(0, 70)
    .replace(/[ .]+$/g, '')
  return cleaned || 'paper'
}

export function buildExportFilename(title) {
  return sanitizeTitle(title) + '-导入总结.md'
}

export function getDraftState(text) {
  const value = typeof text === 'string' ? text : ''
  const length = Array.from(value).length
  const empty = !value.trim()
  const overLimit = length > MAX_SUMMARY_CHARS
  const excess = Math.max(0, length - MAX_SUMMARY_CHARS)
  return {
    length,
    max: MAX_SUMMARY_CHARS,
    empty,
    overLimit,
    excess,
    canSave: !empty && !overLimit,
  }
}

function legacyCopy(text) {
  const area = document.createElement('textarea')
  area.value = text
  area.setAttribute('readonly', '')
  area.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0'
  document.body.append(area)
  const prev = document.activeElement
  area.focus({preventScroll: true})
  area.select()
  area.setSelectionRange(0, text.length)
  try {
    return Boolean(document.execCommand && document.execCommand('copy'))
  } catch {
    return false
  } finally {
    area.remove()
    if (prev instanceof HTMLElement && prev.isConnected) prev.focus({preventScroll: true})
  }
}

async function copyText(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Fall back to execCommand when clipboard API is unavailable or blocked.
    }
  }
  return legacyCopy(text)
}

function readPromptCollapsed() {
  try {
    return localStorage.getItem(PROMPT_COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

function writePromptCollapsed(collapsed) {
  try {
    localStorage.setItem(PROMPT_COLLAPSED_KEY, collapsed ? '1' : '0')
  } catch {
    // Ignore storage restriction errors.
  }
}

function paperTitle() {
  const fromInfo = $('paperTitle')?.textContent?.trim()
  if (fromInfo) return fromInfo
  const fromHeading = $('title')?.textContent?.trim()
  if (fromHeading && fromHeading !== '正在打开论文…') return fromHeading
  const fromDoc = document.title.replace(/\s*·\s*PaperSpace$/, '').trim()
  if (fromDoc && fromDoc !== '论文阅读') return fromDoc
  return ''
}

// Use text nodes only. Recognize common Markdown headings, bullets and emphasis.
function renderText(content) {
  const article = $('importResult')
  article.replaceChildren()
  const fragment = document.createDocumentFragment()
  for (const line of content.split('\n')) {
    if (!line.trim()) continue
    const heading = line.match(/^\s*#{1,6}\s+(.+)$/)
    const row = document.createElement(heading ? 'h4' : 'p')
    const text = heading ? heading[1] : line.replace(/^\s*[-*+]\s+/, '• ')
    const label = text.match(/^(一句话读懂|研究背景|研究方法|重要结论|相关研究方向)([：:｜]|$)/)
    if (label) {
      const strong = document.createElement('strong')
      strong.textContent = label[0]
      row.append(strong)
    }
    const body = text.slice(label?.[0].length || 0)
    for (const [i, part] of body.split(/\*\*([^*\n]+)\*\*/).entries()) {
      if (i % 2) {
        const strong = document.createElement('strong')
        strong.textContent = part
        row.append(strong)
      } else {
        row.append(part)
      }
    }
    fragment.append(row)
  }
  article.append(fragment)
}

export function initImportedSummary(key, token) {
  const url = '/imported-summary/' + key
  const prompt = $('importPrompt'), promptCard = prompt.closest('.importPrompt')
  const togglePrompt = $('togglePrompt'), copyPrompt = $('copyPrompt')
  const copySummary = $('importCopy'), exportSummary = $('importExport')
  const edit = $('importEdit'), retry = $('importRetry'), editor = $('importEditor')
  const result = $('importResult'), status = $('importStatus'), input = $('importText')
  const countEl = $('importCount'), limitHint = $('importLimitHint')
  const pick = $('importPick'), file = $('importFile'), save = $('importSave'), cancel = $('importCancel')
  let saved = null, busy = false, copyTimer, summaryCopyTimer, promptCollapsed = false
  const editing = () => !editor.hidden
  const hasDraft = () => editing() && (busy || input.value !== (saved?.content || ''))

  function savedMessage(data) {
    return data.content
      ? '已保存到本机 · ' + (data.updated_at || '').replace('T', ' ')
      : '将提示词和论文交给你选择的 AI，再点「输入总结」粘贴回复或导入文件。'
  }
  function message(text, error = false) {
    status.textContent = text
    status.classList.toggle('error', error)
  }
  function applyPromptCollapsed(collapsed) {
    promptCollapsed = Boolean(collapsed)
    prompt.hidden = promptCollapsed
    promptCard?.classList.toggle('is-collapsed', promptCollapsed)
    togglePrompt.setAttribute('aria-expanded', String(!promptCollapsed))
    togglePrompt.textContent = promptCollapsed ? '展开' : '收起'
    const tip = promptCollapsed ? '展开提示词正文' : '收起提示词正文'
    togglePrompt.title = tip
    togglePrompt.setAttribute('aria-label', tip)
  }
  function resetSummaryCopy() {
    clearTimeout(summaryCopyTimer)
    copySummary.textContent = '复制全文'
    copySummary.classList.remove('ps-sum-warn')
  }
  function syncDraftUI() {
    const state = getDraftState(input.value)
    countEl.textContent = `${state.length} / ${state.max} 字`
    countEl.classList.toggle('over-limit', state.overLimit)
    input.classList.toggle('over-limit', state.overLimit)
    input.setAttribute('aria-invalid', String(state.overLimit))
    if (state.overLimit) {
      limitHint.textContent = `已超出 10 万字上限（多出 ${state.excess} 字），请精简后再保存`
      limitHint.hidden = false
    } else {
      limitHint.textContent = ''
      limitHint.hidden = true
    }
    save.disabled = busy || !state.canSave
    return state
  }
  function lock(value) {
    busy = value
    input.readOnly = value
    pick.disabled = cancel.disabled = value
    copySummary.disabled = exportSummary.disabled = value
    save.disabled = value || !getDraftState(input.value).canSave
  }
  function display(data) {
    saved = data
    resetSummaryCopy()
    editor.hidden = retry.hidden = true
    edit.hidden = edit.disabled = false
    const hasContent = Boolean(data.content)
    edit.textContent = hasContent ? '编辑总结' : '输入总结'
    copySummary.hidden = exportSummary.hidden = !hasContent
    result.hidden = !hasContent
    renderText(data.content)
    message(savedMessage(data))
  }
  async function request(path, options) {
    const res = await fetch(path, options)
    const data = await res.json()
    if (!res.ok) throw new Error(typeof data === 'string' ? data : data.error || '请求失败，请重试')
    return data
  }
  async function load() {
    if (editing() || busy) return
    edit.disabled = true
    retry.hidden = true
    lock(true)
    message('正在读取总结…')
    try {
      display(await request(url))
    } catch {
      message('读取导入总结失败，请检查论文库是否已启动最新版本。', true)
      retry.hidden = false
    } finally {
      lock(false)
    }
  }

  applyPromptCollapsed(readPromptCollapsed())
  togglePrompt.onclick = () => {
    applyPromptCollapsed(!promptCollapsed)
    writePromptCollapsed(promptCollapsed)
  }
  window.addEventListener('storage', event => {
    if (event.key === PROMPT_COLLAPSED_KEY) applyPromptCollapsed(event.newValue === '1')
  })

  retry.onclick = load
  copyPrompt.onclick = async () => {
    const label = copyPrompt.querySelector('span')
    const ok = await copyText(prompt.textContent)
    label.textContent = ok ? '已复制' : '复制失败'
    copyPrompt.classList.toggle('ps-sum-warn', !ok)
    clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      label.textContent = '复制提示词'
      copyPrompt.classList.remove('ps-sum-warn')
    }, 2200)
  }
  copySummary.onclick = async () => {
    if (busy || editing() || !saved?.content) return
    const ok = await copyText(saved.content)
    if (editing()) return
    copySummary.textContent = ok ? '已复制' : '复制失败'
    copySummary.classList.toggle('ps-sum-warn', !ok)
    if (!busy) {
      message(ok ? '已复制导入总结全文' : '复制失败，请检查浏览器剪贴板权限或手动复制', !ok)
    }
    clearTimeout(summaryCopyTimer)
    summaryCopyTimer = setTimeout(() => {
      copySummary.textContent = '复制全文'
      copySummary.classList.remove('ps-sum-warn')
      if (!editing() && !busy && saved) message(savedMessage(saved))
    }, 2200)
  }
  exportSummary.onclick = () => {
    if (busy || editing() || !saved?.content) return
    try {
      const blob = new Blob([saved.content], {type: 'text/markdown;charset=utf-8'})
      const href = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = href
      link.download = buildExportFilename(paperTitle())
      document.body.append(link)
      link.click()
      link.remove()
      setTimeout(() => URL.revokeObjectURL(href), 1000)
    } catch {
      message('导出失败，请重试', true)
    }
  }
  edit.onclick = () => {
    if (!saved) return
    resetSummaryCopy()
    input.value = saved.content
    input.setSelectionRange(0, 0)
    input.scrollTop = 0
    result.hidden = edit.hidden = copySummary.hidden = exportSummary.hidden = true
    editor.hidden = false
    lock(false)
    const state = syncDraftUI()
    message(state.overLimit
      ? `总结已超出 10 万字上限（多出 ${state.excess} 字），请精简后再保存`
      : '可粘贴文字或文件，确认内容后再保存。', state.overLimit)
    input.focus({preventScroll: true})
    editor.scrollIntoView({block: 'nearest'})
  }
  cancel.onclick = () => {
    if (!saved) return
    display(saved)
    load()
  }
  input.oninput = () => {
    const state = syncDraftUI()
    if (state.overLimit) {
      message(`总结已超出 10 万字上限（多出 ${state.excess} 字），请精简后再保存`, true)
    } else {
      message('草稿尚未保存')
    }
  }
  save.onclick = async () => {
    if (busy || !editing()) return
    const state = syncDraftUI()
    if (state.empty) return
    if (state.overLimit) {
      message(`总结已超出 10 万字上限（多出 ${state.excess} 字），无法保存`, true)
      return
    }
    lock(true)
    message('正在保存…')
    try {
      const data = await request(url, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-Key': token},
        body: JSON.stringify({content: input.value, version: saved.version}),
      })
      display(data)
      $('sumImportPane').scrollTop = 0
    } catch (error) {
      message(error.message || '保存失败，草稿已保留', true)
    } finally {
      lock(false)
    }
  }
  input.onkeydown = event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
      event.preventDefault()
      event.stopPropagation()
      const state = syncDraftUI()
      if (state.overLimit) {
        message(`总结已超出 10 万字上限（多出 ${state.excess} 字），无法保存`, true)
        return
      }
      if (!save.disabled) save.click()
    }
  }
  async function importFile(files) {
    if (busy || !editing()) return
    if (files.length !== 1) return message('请一次导入一个文件', true)
    const source = files[0], format = source.name.split('.').pop().toLowerCase()
    if (!['txt','md','doc','docx'].includes(format)) return message('请选择 TXT、MD、DOC 或 DOCX 文件', true)
    if (!source.size || source.size > 10 * 1024 * 1024) return message('请选择不超过 10 MB 的非空文档', true)
    if (input.value.trim() && input.value !== saved.content && !confirm('用文件内容替换当前未保存的草稿？')) return
    lock(true)
    message('正在读取文件…')
    try {
      const data = await request('/summary-file', {
        method: 'POST', headers: {'X-Key': token, 'X-Format': format}, body: source,
      })
      input.value = data.content
      input.scrollTop = 0
      const state = syncDraftUI()
      if (state.overLimit) {
        message(`已读取「${source.name}」，但正文超出 10 万字上限（多出 ${state.excess} 字），请精简后再保存`, true)
      } else {
        message('已读取「' + source.name + '」，请核对后保存。')
      }
    } catch (error) {
      message(error.message || '读取失败，请直接粘贴正文', true)
    } finally {
      lock(false)
    }
  }
  pick.onclick = () => file.click()
  file.onchange = () => {
    if (file.files.length) importFile([...file.files])
    file.value = ''
  }
  editor.onpaste = event => {
    const { files, types } = event.clipboardData
    if (files.length && (/\.(txt|md|docx?)$/i.test(files[0].name) || !types.includes('text/plain'))) {
      event.preventDefault()
      importFile([...files])
    }
  }
  editor.ondragover = event => {
    if (event.dataTransfer.types.includes('Files')) event.preventDefault()
  }
  editor.ondrop = event => {
    if (event.dataTransfer.files.length) {
      event.preventDefault()
      importFile([...event.dataTransfer.files])
    }
  }
  return {load, hasDraft}
}
