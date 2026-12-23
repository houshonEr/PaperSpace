import { initImportedSummary } from './imported-summary.mjs'

const QA_MAX_QUESTION_CHARS = 800
const QA_MAX_HISTORY_TURNS = 6
const QA_MAX_HISTORY_MESSAGES = QA_MAX_HISTORY_TURNS * 2
const QA_MAX_HISTORY_ITEM_CHARS = 1500
const QA_MAX_HISTORY_TOTAL_CHARS = 8000

function clamp(v, lo, hi) {
  return Math.min(hi, Math.max(lo, v))
}

function makeJobId() {
  const rand = Math.random().toString(36).slice(2, 10)
  return `sum_${Date.now().toString(36)}_${rand}`
}

async function parseErrorMessage(res, fallback) {
  try {
    const txt = await res.text()
    if (!txt) return fallback
    try {
      const data = JSON.parse(txt)
      if (typeof data === 'string' && data.trim()) return data.trim()
      if (data && typeof data === 'object') {
        if (typeof data.error === 'string' && data.error.trim()) return data.error.trim()
        if (typeof data.message === 'string' && data.message.trim()) return data.message.trim()
      }
    } catch {
      return txt.trim().slice(0, 220) || fallback
    }
  } catch {
    // ignore
  }
  return fallback
}

export function initSummary(opts) {
  const {
    key,
    token,
    doc,
    onOutline,
    jumpToPageOffset,
    openSummaryPanel,
    closeSummaryPanel,
    isSummaryOpen,
    onDismissOverlays,
  } = opts

  const $ = id => document.getElementById(id)
  const summaryBtn = $('summaryBtn')
  const summaryClose = $('summaryClose')
  const tabSummary = $('sumTabSummary')
  const tabImport = $('sumTabImport')
  const qaTab = $('qaTab')
  const qaPane = $('qaPane')
  const qaTurnInfo = $('qaTurnInfo')
  const qaClear = $('qaClear')
  const qaNotice = $('qaNotice')
  const qaError = $('qaError')
  const qaMessages = $('qaMessages')
  const qaEmpty = $('qaEmpty')
  const qaInput = $('qaInput')
  const qaCharCount = $('qaCharCount')
  const qaCancel = $('qaCancel')
  const qaSend = $('qaSend')
  const imported = initImportedSummary(key, token)
  const generateBtn = $('sumGenerateBtn')
  const cancelBtn = $('sumCancelBtn')
  const exportBtn = $('sumExportBtn')
  const statusText = $('sumStatusText')
  const progressPct = $('sumProgressPct')
  const progressBar = $('sumProgressBar')
  const scannedNotice = $('sumScannedNotice')
  const errorBanner = $('sumErrorBanner')
  const errorText = $('sumErrorText')
  const retryBtn = $('sumRetryBtn')
  const metaCard = $('sumMetaCard')
  const idleNotice = $('sumIdleNotice')
  const sectionsEl = $('sumSections')

  let loadState = 'idle' // 'idle' | 'loading' | 'ready' | 'error'
  let loadSeq = 0
  let genSeq = 0
  let generating = false
  let activeJobId = ''
  let activeAbort = null
  let pollTimer = null
  let cancelNotice = ''
  let qaHistory = []
  let qaBusy = false
  let qaSeq = 0
  let qaAbort = null
  let qaComposing = false

  let stateData = {
    sha256: key,
    total_pages: doc?.numPages || 0,
    has_text: false,
    scanned_pages: [],
    model_id: '',
    summary_version: 'v2',
    model_available: true,
    model_error: '',
    cached: false,
    summary: null,
    coverage: null,
    updated_at: null,
  }

  function setTab(nextTab) {
    const tab = nextTab === 'import' || nextTab === 'qa' ? nextTab : 'summary'
    tabSummary.setAttribute('aria-pressed', String(tab === 'summary'))
    tabImport.setAttribute('aria-pressed', String(tab === 'import'))
    if (qaTab) qaTab.setAttribute('aria-pressed', String(tab === 'qa'))
    for (const el of [document.querySelector('.sumControls'), $('sumStatusWrap'), $('sumBodyWrap')]) {
      if (el) el.hidden = tab !== 'summary'
    }
    $('sumImportPane').hidden = tab !== 'import'
    if (qaPane) qaPane.hidden = tab !== 'qa'
    if (tab === 'import') imported.load()
    if (tab === 'qa') {
      updateQAUI()
      if (isSummaryOpen() && qaInput) qaInput.focus()
    }
  }

  function clearPoll() {
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
  }

  function showError(msg) {
    if (!msg) {
      errorBanner.hidden = true
      errorText.textContent = ''
      return
    }
    errorText.textContent = msg
    errorBanner.hidden = false
  }

  function jumpToTarget(page, y = 0) {
    if (!Number.isInteger(page) || page < 1 || (doc && page > doc.numPages)) return
    const offset = typeof y === 'number' && Number.isFinite(y) ? clamp(y - 0.08, 0, 1) : 0
    jumpToPageOffset(page, offset)
    onDismissOverlays()
  }

  function buildEvidenceList(evidences, extraCardClass = '') {
    if (!Array.isArray(evidences) || !evidences.length) return null
    const wrap = document.createElement('div')
    wrap.className = 'ps-sum-ev-list'
    for (const ev of evidences) {
      const pageNum = Number(ev?.page)
      if (!Number.isInteger(pageNum) || pageNum < 1) continue
      const shortText = typeof ev.excerpt === 'string' ? ev.excerpt : ''
      const fullText = (typeof ev.full_excerpt === 'string' && ev.full_excerpt.trim()) ? ev.full_excerpt : shortText
      const canExpand = Boolean(ev.truncated || fullText.length > shortText.length)

      const itemWrap = document.createElement('div')
      itemWrap.className = 'ps-sum-ev-item'

      const card = document.createElement('button')
      card.type = 'button'
      card.className = extraCardClass ? `ps-sum-ev-card ${extraCardClass}` : 'ps-sum-ev-card'
      card.dataset.page = String(pageNum)
      card.title = `跳转到第 ${pageNum} 页核对原文`

      const head = document.createElement('span')
      head.className = 'ps-sum-ev-head'
      const secPart = ev.section ? ` · ${ev.section}` : ''
      head.textContent = `第 ${pageNum} 页${secPart}`

      const ex = document.createElement('span')
      ex.className = 'ps-sum-ev-excerpt'
      ex.textContent = shortText

      card.append(head, ex)
      card.onclick = () => jumpToTarget(pageNum, Number(ev.y) || 0)
      itemWrap.append(card)

      if (canExpand) {
        let expanded = false
        const toggleBtn = document.createElement('button')
        toggleBtn.type = 'button'
        toggleBtn.className = 'ps-sum-ev-expand'
        toggleBtn.setAttribute('aria-expanded', 'false')
        toggleBtn.textContent = '展开完整摘录'
        toggleBtn.onclick = e => {
          e.stopPropagation()
          expanded = !expanded
          ex.textContent = expanded ? fullText : shortText
          toggleBtn.setAttribute('aria-expanded', String(expanded))
          toggleBtn.textContent = expanded ? '收起摘录' : '展开完整摘录'
        }
        itemWrap.append(toggleBtn)
      }

      wrap.append(itemWrap)
    }
    return wrap.childElementCount ? wrap : null
  }

  function buildSectionCard(secKey, title, items, emptyNote = '') {
    const sec = document.createElement('section')
    sec.className = 'ps-sum-section'
    sec.dataset.section = secKey

    const h3 = document.createElement('h3')
    h3.className = 'ps-sum-sec-title'
    h3.textContent = title
    sec.append(h3)

    const list = document.createElement('div')
    list.className = 'ps-sum-item-list'

    if (!Array.isArray(items) || !items.length) {
      const p = document.createElement('div')
      p.className = 'ps-sum-not-stated'
      p.textContent = emptyNote || '原文未说明'
      list.append(p)
    } else {
      for (const it of items) {
        const row = document.createElement('div')
        row.className = 'ps-sum-item'

        const txt = document.createElement('div')
        txt.className = 'ps-sum-item-text'
        txt.textContent = it.text || ''
        row.append(txt)

        const evWrap = buildEvidenceList(it.evidences)
        if (evWrap) row.append(evWrap)
        list.append(row)
      }
    }
    sec.append(list)
    return sec
  }

  function renderSummary() {
    sectionsEl.textContent = ''
    const sum = stateData.summary
    const hasSummary = Boolean(sum && typeof sum === 'object' && sum.overview)

    if (!hasSummary) {
      metaCard.hidden = true
      idleNotice.hidden = false
      if (!stateData.has_text && loadState === 'ready') {
        idleNotice.textContent = '当前 PDF 未检测到可提取文本（可能是纯图片扫描件），无法生成 AI 总结。你可以直接导入总结，或先做 OCR 后重新导入论文。'
      } else if (!stateData.model_available && loadState === 'ready') {
        idleNotice.textContent = stateData.model_error || '缺少本地大模型文件，暂无法生成 AI 总结。你仍可使用「导入总结」。'
      } else {
        idleNotice.textContent = '点击上方「生成总结」，由本机离线 Qwen3 模型生成中文结构化总结并附可核对的页码与原文摘录。'
      }
      return
    }

    idleNotice.hidden = true
    metaCard.hidden = false
    metaCard.textContent = ''

    const topRow = document.createElement('div')
    topRow.className = 'ps-sum-meta-row'
    const badge = document.createElement('span')
    badge.className = 'ps-sum-badge'
    badge.textContent = stateData.cached ? '本机缓存' : '刚刚生成'
    topRow.append(badge)

    const infoSpan = document.createElement('span')
    const timeText = stateData.updated_at ? stateData.updated_at.replace('T', ' ') : ''
    infoSpan.textContent = [stateData.model_id, timeText].filter(Boolean).join(' · ')
    topRow.append(infoSpan)
    metaCard.append(topRow)

    if (stateData.coverage?.scope_note) {
      const scopeDiv = document.createElement('div')
      scopeDiv.textContent = '分析范围：' + stateData.coverage.scope_note
      metaCard.append(scopeDiv)
    }

    const ov = sum.overview || {}
    const ovItems = Array.isArray(ov.items) && ov.items.length
      ? ov.items
      : (ov.text ? [{ text: ov.text, evidences: ov.evidences || [] }] : [])

    sectionsEl.append(
      buildSectionCard('overview', '简明概述', ovItems),
      buildSectionCard('problem', '研究问题', sum.problem?.items || []),
      buildSectionCard('method', '方法', sum.method?.items || []),
      buildSectionCard('results_conclusions', '关键结果和结论', sum.results_conclusions?.items || []),
      buildSectionCard(
        'limitations',
        '局限性',
        sum.limitations?.not_stated ? [] : (sum.limitations?.items || []),
        sum.limitations?.note || '原文未说明（所分析范围内未检测到明确局限性陈述）',
      ),
    )
  }

  function updateControlsUI() {
    const hasSummary = Boolean(stateData.summary)
    generateBtn.hidden = generating
    cancelBtn.hidden = !generating
    generateBtn.textContent = hasSummary ? '重新生成' : '生成总结'
    generateBtn.disabled = loadState !== 'ready' || generating || !stateData.has_text || !stateData.model_available
    exportBtn.disabled = loadState !== 'ready'
    progressBar.hidden = !generating
    progressPct.hidden = !generating

    if (loadState === 'ready' && !stateData.has_text) {
      scannedNotice.hidden = false
      scannedNotice.textContent = '提示：当前 PDF 为扫描件或无可选文本，无法自动总结；建议先做 OCR 后重新导入。'
    } else if (loadState === 'ready' && !stateData.model_available) {
      scannedNotice.hidden = false
      scannedNotice.textContent = stateData.model_error || '缺少本地大模型文件，请检查翻译模型目录。'
    } else {
      scannedNotice.hidden = true
      scannedNotice.textContent = ''
    }

    if (generating) {
      // Status text updated by live polling / generation steps
      return
    }
    if (cancelNotice) {
      statusText.textContent = cancelNotice
      return
    }
    if (loadState === 'loading') {
      statusText.textContent = '正在加载本机总结…'
    } else if (loadState === 'error') {
      statusText.textContent = '加载失败，请重试'
    } else if (hasSummary) {
      statusText.textContent = stateData.cached ? '已加载本机缓存总结（无需重复计算）' : '本机 AI 总结已完成并缓存'
    } else if (!stateData.has_text) {
      statusText.textContent = '未检测到可提取文本，可手动导入总结'
    } else if (!stateData.model_available) {
      statusText.textContent = '本地大模型未就绪，可手动导入总结'
    } else {
      statusText.textContent = '点击「生成总结」按需运行本机模型'
    }
    updateQAUI()
  }

  function showQAError(msg) {
    if (!qaError) return
    const clean = typeof msg === 'string' ? msg.trim() : ''
    qaError.textContent = clean
    qaError.hidden = !clean
    updateQAUI()
  }

  function updateQAUI() {
    if (!qaPane) return
    const turns = Math.floor(qaHistory.length / 2)
    if (qaTurnInfo) {
      qaTurnInfo.textContent = turns > QA_MAX_HISTORY_TURNS
        ? `当前页多轮对话 · ${turns} 轮（携带最近 ${QA_MAX_HISTORY_TURNS} 轮 · 不写库）`
        : `当前页多轮对话 · ${turns} 轮（不写库）`
    }
    if (qaInput && qaCharCount) {
      const len = qaInput.value.length
      qaCharCount.textContent = `${len} / ${QA_MAX_QUESTION_CHARS}`
      const over = len > QA_MAX_QUESTION_CHARS
      qaCharCount.classList.toggle('over-limit', over)
      qaInput.classList.toggle('over-limit', over)
    }
    if (qaSend) qaSend.disabled = qaBusy
    if (qaCancel) qaCancel.hidden = !qaBusy
    const hasMsgs = Boolean(qaMessages && qaMessages.querySelector('.ps-qa-msg'))
    if (qaEmpty) qaEmpty.hidden = hasMsgs
    if (qaClear) {
      qaClear.disabled = !qaBusy && !hasMsgs && qaHistory.length === 0 && (!qaError || qaError.hidden)
    }
    if (qaNotice) {
      if (loadState === 'ready' && !stateData.has_text) {
        qaNotice.textContent = '提示：当前 PDF 为扫描件或无可选文本，可能无法检索原文回答。'
        qaNotice.hidden = false
      } else if (loadState === 'ready' && !stateData.model_available) {
        qaNotice.textContent = stateData.model_error || '提示：本地大模型未就绪，请检查翻译模型目录。'
        qaNotice.hidden = false
      } else {
        qaNotice.textContent = ''
        qaNotice.hidden = true
      }
    }
  }

  function buildQAHistoryPayload() {
    const recent = qaHistory.slice(-QA_MAX_HISTORY_MESSAGES)
    const pairs = []
    for (let i = 0; i + 1 < recent.length; i += 2) {
      const u = recent[i]
      const a = recent[i + 1]
      if (!u || !a || u.role !== 'user' || a.role !== 'assistant') continue
      const uText = String(u.content || '').replace(/\x00/g, '').trim().slice(0, QA_MAX_HISTORY_ITEM_CHARS)
      const aText = String(a.content || '').replace(/\x00/g, '').trim().slice(0, QA_MAX_HISTORY_ITEM_CHARS)
      if (!uText || !aText) continue
      pairs.push([
        { role: 'user', content: uText },
        { role: 'assistant', content: aText },
      ])
    }
    let total = pairs.reduce((acc, [u, a]) => acc + u.content.length + a.content.length, 0)
    while (pairs.length && total > QA_MAX_HISTORY_TOTAL_CHARS) {
      const [u, a] = pairs.shift()
      total -= (u.content.length + a.content.length)
    }
    const out = []
    for (const [u, a] of pairs) out.push(u, a)
    return out
  }

  function createQAMessageEl({ role, text, citations = [], supported = true, coverage = null, pending = false }) {
    const msg = document.createElement('div')
    msg.className = `ps-qa-msg ${role === 'user' ? 'ps-qa-user' : 'ps-qa-assistant'}${pending ? ' ps-qa-pending' : ''}`
    msg.dataset.role = role

    const roleEl = document.createElement('div')
    roleEl.className = 'ps-qa-role'
    roleEl.textContent = role === 'user' ? '我' : '论文问答'
    msg.append(roleEl)

    const bodyEl = document.createElement('div')
    bodyEl.className = 'ps-qa-text'
    bodyEl.textContent = text || ''
    msg.append(bodyEl)

    if (role === 'assistant' && !pending) {
      if (supported === false) {
        const badge = document.createElement('div')
        badge.className = 'ps-qa-unsupported'
        badge.textContent = '未找到可核对原文依据'
        msg.append(badge)
      }
      const evWrap = buildEvidenceList(citations, 'ps-qa-ev-card')
      if (evWrap) msg.append(evWrap)
      if (coverage && typeof coverage.scope_note === 'string' && coverage.scope_note.trim()) {
        const scopeEl = document.createElement('div')
        scopeEl.className = 'ps-qa-scope'
        scopeEl.textContent = coverage.scope_note.trim()
        msg.append(scopeEl)
      }
    }
    return msg
  }

  function scrollQAToBottom() {
    if (qaMessages) qaMessages.scrollTop = qaMessages.scrollHeight
  }

  function cancelQA() {
    if (!qaAbort) return
    try {
      qaAbort.abort()
    } catch {
      // ignore
    }
  }

  function clearQA() {
    qaSeq += 1
    const ac = qaAbort
    qaAbort = null
    qaBusy = false
    if (ac) {
      try {
        ac.abort()
      } catch {
        // ignore
      }
    }
    qaHistory = []
    if (qaMessages) {
      for (const el of Array.from(qaMessages.querySelectorAll('.ps-qa-msg'))) {
        el.remove()
      }
    }
    if (qaError) {
      qaError.textContent = ''
      qaError.hidden = true
    }
    updateQAUI()
    if (qaInput && qaPane && !qaPane.hidden) qaInput.focus()
  }

  async function sendQAQuestion() {
    if (!qaPane || !qaInput || qaBusy) return
    const question = qaInput.value.replace(/\x00/g, '').trim()
    if (!question) {
      showQAError('请输入要提问的内容')
      qaInput.focus()
      return
    }
    if (question.length > QA_MAX_QUESTION_CHARS) {
      showQAError(`问题长度不能超过 ${QA_MAX_QUESTION_CHARS} 个字符`)
      qaInput.focus()
      return
    }

    const historyPayload = buildQAHistoryPayload()
    const mySeq = ++qaSeq
    const ac = new AbortController()
    qaAbort = ac
    qaBusy = true
    if (qaError) {
      qaError.textContent = ''
      qaError.hidden = true
    }
    qaInput.value = ''

    const userEl = createQAMessageEl({ role: 'user', text: question })
    const pendingEl = createQAMessageEl({
      role: 'assistant',
      text: '正在检索本篇论文片段并生成回答…',
      pending: true,
    })
    qaMessages.append(userEl, pendingEl)
    updateQAUI()
    scrollQAToBottom()

    try {
      const res = await fetch(`/paper-qa/${key}`, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ question, history: historyPayload }),
        signal: ac.signal,
      })
      if (mySeq !== qaSeq) return
      if (!res.ok) {
        const msg = await parseErrorMessage(res, '论文问答失败，请稍后重试')
        throw new Error(msg)
      }
      const data = await res.json()
      if (mySeq !== qaSeq || (data.sha256 && data.sha256 !== key)) return

      const answerText = typeof data.answer === 'string' ? data.answer.trim() : ''
      const citations = Array.isArray(data.citations) ? data.citations : []
      const supported = data.supported !== false && citations.length > 0
      const answerEl = createQAMessageEl({
        role: 'assistant',
        text: answerText || '论文提供的片段中未找到足够依据来回答该问题。',
        citations,
        supported,
        coverage: data.coverage || null,
      })
      pendingEl.replaceWith(answerEl)
      qaHistory.push(
        { role: 'user', content: question },
        { role: 'assistant', content: answerText || '论文提供的片段中未找到足够依据来回答该问题。' },
      )
      qaBusy = false
      qaAbort = null
      updateQAUI()
      scrollQAToBottom()
    } catch (err) {
      if (mySeq !== qaSeq) return
      userEl.remove()
      pendingEl.remove()
      if (!qaInput.value) qaInput.value = question
      qaBusy = false
      qaAbort = null
      if (err?.name === 'AbortError') {
        showQAError('')
      } else {
        showQAError(err?.message || '论文问答失败，请稍后重试')
      }
      updateQAUI()
    }
  }

  async function loadSummaryState() {
    const mySeq = ++loadSeq
    loadState = 'loading'
    showError('')
    updateControlsUI()
    try {
      const res = await fetch(`/summary/${key}`)
      if (mySeq !== loadSeq) return false
      if (!res.ok) {
        throw new Error(await parseErrorMessage(res, '加载总结缓存失败'))
      }
      const data = await res.json()
      if (mySeq !== loadSeq || data.sha256 !== key) return false
      stateData = data
      loadState = 'ready'
      onOutline(stateData.outline)
      renderSummary()
      updateControlsUI()
      return true
    } catch (err) {
      if (mySeq !== loadSeq) return false
      loadState = 'error'
      showError(err.message || '加载总结缓存失败')
      updateControlsUI()
      return false
    }
  }

  async function pollProgress(jobId, myGenSeq) {
    if (!generating || myGenSeq !== genSeq || activeJobId !== jobId) return
    try {
      const res = await fetch(`/summary/${key}/progress?job_id=${encodeURIComponent(jobId)}`)
      if (!res.ok || !generating || myGenSeq !== genSeq) return
      const p = await res.json()
      if (!generating || myGenSeq !== genSeq) return
      if (p && p.running) {
        if (typeof p.message === 'string' && p.message.trim()) {
          statusText.textContent = p.message.trim()
        }
        if (typeof p.progress === 'number' && Number.isFinite(p.progress)) {
          const val = clamp(Math.round(p.progress), 2, 99)
          progressBar.value = val
          progressPct.textContent = val + '%'
        }
      }
    } catch {
      // ignore transient poll errors
    }
  }

  async function startGenerate({ force = false } = {}) {
    if (generating || loadState !== 'ready') return
    if (!stateData.has_text) {
      showError('当前 PDF 未检测到可提取文本（可能是纯图片扫描件），无法生成总结。')
      return
    }
    if (!stateData.model_available) {
      showError(stateData.model_error || '缺少本地大模型文件，请检查翻译模型目录。')
      return
    }
    if (force && stateData.summary) {
      const ok = window.confirm('已有本篇论文的本机总结缓存。确定要重新生成吗？（若重新生成失败或取消，原缓存会保留）')
      if (!ok) return
    }

    const myGenSeq = ++genSeq
    const jobId = makeJobId()
    activeJobId = jobId
    cancelNotice = ''
    generating = true
    const ac = new AbortController()
    activeAbort = ac

    setTab('summary')
    showError('')
    progressBar.value = 8
    progressPct.textContent = '8%'
    statusText.textContent = '正在准备分析论文（完全本机离线运行）…'
    updateControlsUI()

    clearPoll()
    pollTimer = setInterval(() => pollProgress(jobId, myGenSeq), 450)

    try {
      const res = await fetch(`/summary/${key}/generate`, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ force: Boolean(force), job_id: jobId }),
        signal: ac.signal,
      })
      if (myGenSeq !== genSeq) return
      if (!res.ok) {
        const msg = await parseErrorMessage(res, '生成总结失败，请重试')
        throw new Error(msg)
      }
      const data = await res.json()
      if (myGenSeq !== genSeq || data.sha256 !== key) return
      stateData = {
        ...stateData,
        ...data,
        model_available: true,
        model_error: '',
      }
      generating = false
      activeAbort = null
      activeJobId = ''
      clearPoll()
      onOutline(stateData.outline)
      renderSummary()
      updateControlsUI()
    } catch (err) {
      if (myGenSeq !== genSeq) return
      generating = false
      activeAbort = null
      activeJobId = ''
      clearPoll()
      if (err?.name === 'AbortError') {
        cancelNotice = stateData.summary
          ? '已取消重新生成，已保留原有本机总结缓存'
          : '已取消生成总结'
        showError('')
      } else {
        cancelNotice = ''
        const keepHint = stateData.summary ? '（已保留原有总结缓存）' : ''
        showError((err?.message || '生成总结失败，请重试') + keepHint)
      }
      // Keep existing stateData.summary untouched on error or cancel!
      renderSummary()
      updateControlsUI()
    }
  }

  function cancelGenerate() {
    if (!generating) return
    const jobToCancel = activeJobId
    const ac = activeAbort
    statusText.textContent = '正在取消生成…'
    if (jobToCancel) {
      fetch(`/summary/${key}/cancel`, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ job_id: jobToCancel }),
        keepalive: true,
      }).catch(() => {})
    }
    if (ac) {
      try {
        ac.abort()
      } catch {
        // ignore
      }
    }
  }

  function exportMarkdown() {
    const a = document.createElement('a')
    a.href = `/summary/${key}/export`
    a.download = ''
    document.body.append(a)
    a.click()
    a.remove()
  }

  summaryBtn.onclick = () => {
    if (isSummaryOpen()) {
      closeSummaryPanel()
    } else {
      openSummaryPanel()
      if (loadState === 'idle' || loadState === 'error') {
        loadSummaryState()
      }
    }
  }
  summaryClose.onclick = () => closeSummaryPanel()
  tabSummary.onclick = () => setTab('summary')
  tabImport.onclick = () => setTab('import')
  if (qaTab) qaTab.onclick = () => setTab('qa')
  if (qaSend) qaSend.onclick = () => sendQAQuestion()
  if (qaCancel) qaCancel.onclick = () => cancelQA()
  if (qaClear) qaClear.onclick = () => clearQA()
  if (qaInput) {
    qaInput.addEventListener('compositionstart', () => { qaComposing = true })
    qaInput.addEventListener('compositionend', () => { qaComposing = false })
    qaInput.addEventListener('input', () => {
      if (qaError && !qaError.hidden && qaInput.value.trim().length <= QA_MAX_QUESTION_CHARS) {
        qaError.textContent = ''
        qaError.hidden = true
      }
      updateQAUI()
    })
    qaInput.addEventListener('keydown', e => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && !qaComposing) {
        e.preventDefault()
        sendQAQuestion()
      }
    })
  }
  window.addEventListener('pagehide', () => cancelQA())
  generateBtn.onclick = () => startGenerate({ force: Boolean(stateData.summary) })
  cancelBtn.onclick = () => cancelGenerate()
  retryBtn.onclick = () => {
    if (loadState !== 'ready') {
      loadSummaryState()
    } else {
      startGenerate({ force: Boolean(stateData.summary) })
    }
  }
  exportBtn.onclick = () => exportMarkdown()

  // Pre-load lightweight outline & cached summary (never triggers AI inference)
  updateQAUI()
  loadSummaryState()

  return {
    openPanel(tab) {
      openSummaryPanel()
      if (tab === 'import' || tab === 'summary' || tab === 'qa') {
        setTab(tab)
      }
      if (loadState === 'idle' || loadState === 'error') {
        loadSummaryState()
      }
    },
    hasDraft: imported.hasDraft,
    isGenerating: () => generating,
    isQABusy: () => qaBusy,
    cancelGenerate,
    cancelQA,
    reload: loadSummaryState,
  }
}
