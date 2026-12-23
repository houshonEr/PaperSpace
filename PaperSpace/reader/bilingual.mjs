const BI_MODE_KEY = 'paper-bilingual-mode'

function copyText(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    return navigator.clipboard.writeText(text).catch(() => legacyCopy(text))
  }
  return legacyCopy(text)
}

function legacyCopy(text) {
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.setAttribute('readonly', '')
    ta.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0'
    document.body.append(ta)
    ta.select()
    try {
      const ok = document.execCommand('copy')
      ta.remove()
      if (ok) resolve()
      else reject(new Error('复制失败'))
    } catch (err) {
      ta.remove()
      reject(err)
    }
  })
}

function normalizeMode(raw) {
  return raw === 'fast' ? 'fast' : 'context'
}

function loadSavedMode() {
  try {
    return normalizeMode(localStorage.getItem(BI_MODE_KEY))
  } catch {
    return 'context'
  }
}

function saveMode(mode) {
  try {
    localStorage.setItem(BI_MODE_KEY, mode)
  } catch {
    // ignore storage errors
  }
}

function clamp(v, lo, hi) {
  return Math.min(hi, Math.max(lo, v))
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
      return txt.trim().slice(0, 200) || fallback
    }
  } catch {
    // ignore
  }
  return fallback
}

export function initBilingual(opts) {
  const {
    key,
    token,
    viewer,
    doc,
    bus,
    container,
    viewerEl,
    jumpToPageOffset,
    openBilingualPanel,
    closeBilingualPanel,
    isBilingualOpen,
    onDismissOverlays,
    onGlossaryChanged,
  } = opts

  const $ = id => document.getElementById(id)
  const modeOriginalBtn = $('modeOriginalBtn')
  const modeBilingualBtn = $('modeBilingualBtn')
  const bilingualClose = $('bilingualClose')
  const biPageTag = $('biPageTag')
  const biModeContext = $('biModeContext')
  const biModeFast = $('biModeFast')
  const biScopePage = $('biScopePage')
  const biScopeAll = $('biScopeAll')
  const biFullStartBtn = $('biFullStartBtn')
  const biFullPauseBtn = $('biFullPauseBtn')
  const biFullResumeBtn = $('biFullResumeBtn')
  const biFullRetryFailedBtn = $('biFullRetryFailedBtn')
  const biExportMdBtn = $('biExportMdBtn')
  const biClearBtn = $('biClearBtn')
  const biProgressText = $('biProgressText')
  const biProgressCount = $('biProgressCount')
  const biProgressBar = $('biProgressBar')
  const biPageStayHint = $('biPageStayHint')
  const biScannedNotice = $('biScannedNotice')
  const biErrorBanner = $('biErrorBanner')
  const biErrorText = $('biErrorText')
  const biReloadBtn = $('biReloadBtn')
  const biEmptyPageHint = $('biEmptyPageHint')
  const biParaList = $('biParaList')

  const glossaryBtn = $('glossaryBtn')
  const glossaryModal = $('glossaryModal')
  const glossaryClose = $('glossaryClose')
  const glossarySearchInput = $('glossarySearchInput')
  const glossaryCount = $('glossaryCount')
  const glossaryAddForm = $('glossaryAddForm')
  const glossaryAddSource = $('glossaryAddSource')
  const glossaryAddTarget = $('glossaryAddTarget')
  const glossaryAddBtn = $('glossaryAddBtn')
  const glossaryBanner = $('glossaryBanner')
  const glossaryBannerText = $('glossaryBannerText')
  const glossaryReloadBtn = $('glossaryReloadBtn')
  const glossaryEmpty = $('glossaryEmpty')
  const glossaryList = $('glossaryList')

  let mode = loadSavedMode()
  let scope = 'page' // 'page' | 'all'
  let loadState = 'loading' // 'loading' | 'ready' | 'error'
  let loadSeq = 0
  let clearEpoch = 0
  let docTitle = ''
  let totalPages = doc?.numPages || 0
  let hasText = false
  let glossaryVersion = ''
  let paragraphs = []
  let byId = new Map()
  let byPage = new Map()
  // Per-paragraph runtime state: { status: 'idle'|'loading'|'ok'|'error', translation, error }
  let paraStates = new Map()
  const paraReqSeq = new Map()
  const inFlightControllers = new Map()

  let currentPage = viewer?.currentPageNumber || 1
  let activeParaId = null
  let hoveredParaId = null
  let hoveredPage = null
  let activeFlashTimer = null
  let hoverHideTimer = null
  let pointerDownInViewer = false
  let hoverRaf = 0
  let lastPointerEvent = null

  // Serial full-document job state
  let fullJobId = 0
  let jobState = 'idle' // 'idle' | 'running' | 'paused' | 'done'
  let jobCurrentParaId = null

  // Glossary state
  let glossaryOpen = false
  let glossaryFileVersion = ''
  let glossaryEntries = []
  let glossaryEditingSource = null
  let glossaryBusy = false
  let glossarySearch = ''

  function getParaState(id) {
    let st = paraStates.get(id)
    if (!st) {
      st = { status: 'idle', translation: null, error: '' }
      paraStates.set(id, st)
    }
    return st
  }

  function syncModeButtons() {
    const isCtx = mode === 'context'
    biModeContext.setAttribute('aria-pressed', String(isCtx))
    biModeFast.setAttribute('aria-pressed', String(!isCtx))
  }

  function syncScopeButtons() {
    const isPage = scope === 'page'
    biScopePage.setAttribute('aria-pressed', String(isPage))
    biScopeAll.setAttribute('aria-pressed', String(!isPage))
  }

  function syncViewModeButtons() {
    const open = isBilingualOpen()
    modeOriginalBtn.setAttribute('aria-pressed', String(!open))
    modeBilingualBtn.setAttribute('aria-pressed', String(open))
  }

  function abortAllInFlight() {
    for (const ac of inFlightControllers.values()) {
      try {
        ac.abort()
      } catch {
        // ignore
      }
    }
    inFlightControllers.clear()
  }

  function stopFullJob(nextState = 'idle') {
    fullJobId++
    jobCurrentParaId = null
    jobState = nextState
    abortAllInFlight()
    for (const st of paraStates.values()) {
      if (st.status === 'loading') {
        st.status = st.translation ? 'ok' : 'idle'
      }
    }
    updateProgressUI()
  }

  function getStats() {
    let translatable = 0
    let done = 0
    let failed = 0
    let loading = 0
    for (const p of paragraphs) {
      if (!p.translatable) continue
      translatable++
      const st = getParaState(p.id)
      if (st.status === 'ok' && st.translation?.text) done++
      else if (st.status === 'error') failed++
      else if (st.status === 'loading') loading++
    }
    return { translatable, done, failed, loading }
  }

  function updateProgressUI() {
    const { translatable, done, failed } = getStats()
    const pct = translatable > 0 ? Math.round((done / translatable) * 100) : 0
    biProgressBar.value = pct
    biProgressCount.textContent = translatable > 0 ? `${done} / ${translatable} 段` : ''
    biPageTag.textContent = `第 ${currentPage} / ${totalPages || doc?.numPages || 1} 页`

    const modeLabel = mode === 'context' ? '语境翻译' : '快速直译'
    const isRunning = jobState === 'running'
    const isPaused = jobState === 'paused'

    biFullStartBtn.hidden = isRunning || isPaused
    biFullPauseBtn.hidden = !isRunning
    biFullResumeBtn.hidden = !isPaused
    biFullRetryFailedBtn.hidden = isRunning || failed === 0

    const disableActions = loadState !== 'ready' || !hasText || translatable === 0
    biFullStartBtn.disabled = disableActions || done === translatable
    biFullResumeBtn.disabled = disableActions
    biFullRetryFailedBtn.disabled = disableActions
    biExportMdBtn.disabled = loadState !== 'ready'
    biClearBtn.disabled = loadState !== 'ready' || (done === 0 && failed === 0)
    biPageStayHint.hidden = !isRunning

    if (loadState === 'loading') {
      biProgressText.textContent = '正在识别 PDF 段落与缓存…'
    } else if (loadState === 'error') {
      biProgressText.textContent = '段落加载失败'
    } else if (!hasText || translatable === 0) {
      biProgressText.textContent = '未检测到可翻译的英文正文'
    } else if (isRunning) {
      const curPara = jobCurrentParaId ? byId.get(jobCurrentParaId) : null
      const pageHint = curPara ? `第 ${curPara.page} 页 · ` : ''
      biProgressText.textContent = `正在全文翻译（${pageHint}${modeLabel}）…`
    } else if (isPaused) {
      biProgressText.textContent = `已暂停（${modeLabel}），已译 ${done} / ${translatable} 段`
    } else if (done === translatable && failed === 0) {
      biProgressText.textContent = `全文翻译已完成（${modeLabel}）`
    } else if (failed > 0) {
      biProgressText.textContent = `已译 ${done} / ${translatable} 段，失败 ${failed} 段`
    } else if (done > 0) {
      biProgressText.textContent = `已加载本机缓存（${modeLabel}）：${done} / ${translatable} 段`
    } else {
      biProgressText.textContent = `共识别 ${translatable} 段英文正文（${modeLabel}）`
    }
  }

  // --- PDF page non-blocking hover & active paragraph overlays ---
  function ensureParaLayer(pageEl) {
    let layer = pageEl.querySelector(':scope > .ps-para-layer')
    if (!layer) {
      layer = document.createElement('div')
      layer.className = 'ps-para-layer'
      pageEl.append(layer)
    }
    return layer
  }

  function renderPageParaOverlay(pageNumber) {
    if (!viewer || !Number.isInteger(pageNumber) || pageNumber < 1) return
    const pageView = viewer.getPageView(pageNumber - 1)
    const pageEl = pageView?.div
    if (!pageEl) return

    const hoverPara = hoveredPage === pageNumber && hoveredParaId ? byId.get(hoveredParaId) : null
    const activePara = activeParaId ? byId.get(activeParaId) : null
    const showActive = activePara && activePara.page === pageNumber
    const showHover = hoverPara && hoverPara.page === pageNumber && hoverPara.translatable

    const existing = pageEl.querySelector(':scope > .ps-para-layer')
    if (!showActive && !showHover) {
      if (existing) existing.textContent = ''
      return
    }
    const layer = ensureParaLayer(pageEl)
    layer.textContent = ''

    if (showActive) {
      const box = document.createElement('div')
      box.className = 'ps-para-active-box'
      box.style.left = (activePara.bbox.x * 100).toFixed(4) + '%'
      box.style.top = (activePara.bbox.y * 100).toFixed(4) + '%'
      box.style.width = (activePara.bbox.w * 100).toFixed(4) + '%'
      box.style.height = (activePara.bbox.h * 100).toFixed(4) + '%'
      layer.append(box)
    }

    if (showHover) {
      const hBox = document.createElement('div')
      hBox.className = 'ps-para-hover-box'
      hBox.style.left = (hoverPara.bbox.x * 100).toFixed(4) + '%'
      hBox.style.top = (hoverPara.bbox.y * 100).toFixed(4) + '%'
      hBox.style.width = (hoverPara.bbox.w * 100).toFixed(4) + '%'
      hBox.style.height = (hoverPara.bbox.h * 100).toFixed(4) + '%'
      layer.append(hBox)

      const st = getParaState(hoverPara.id)
      const btn = document.createElement('button')
      btn.type = 'button'
      btn.className = 'ps-para-hover-btn'
      btn.dataset.paraId = hoverPara.id
      const isTranslated = st.status === 'ok' && Boolean(st.translation?.text)
      const isLoading = st.status === 'loading'
      btn.dataset.state = isLoading ? 'loading' : (isTranslated ? 'translated' : 'idle')
      btn.textContent = isLoading ? '译中…' : (isTranslated ? '查看译文' : '翻译此段')
      btn.title = isTranslated ? '在双语对照中查看此段译文' : '一键翻译此段并展开双语对照'
      btn.setAttribute('aria-label', btn.title)
      const rightPct = clamp((hoverPara.bbox.x + hoverPara.bbox.w) * 100, 16, 99)
      const topPct = clamp(hoverPara.bbox.y * 100, 0.8, 95)
      btn.style.left = rightPct.toFixed(4) + '%'
      btn.style.top = topPct.toFixed(4) + '%'
      btn.addEventListener('pointerenter', () => {
        clearTimeout(hoverHideTimer)
      })
      btn.addEventListener('mousedown', e => {
        // Prevent clearing or disturbing PDF text selection/focus
        e.preventDefault()
        e.stopPropagation()
      })
      btn.addEventListener('click', e => {
        e.preventDefault()
        e.stopPropagation()
        handleHoverTranslateClick(hoverPara.id)
      })
      layer.append(btn)
    }
  }

  function clearHoverOverlay() {
    clearTimeout(hoverHideTimer)
    hoverHideTimer = null
    if (hoveredPage !== null) {
      const oldPage = hoveredPage
      hoveredParaId = null
      hoveredPage = null
      renderPageParaOverlay(oldPage)
    }
  }

  function setHoverParagraph(para) {
    clearTimeout(hoverHideTimer)
    if (!para) {
      clearHoverOverlay()
      return
    }
    if (hoveredParaId === para.id && hoveredPage === para.page) return
    const prevPage = hoveredPage
    hoveredParaId = para.id
    hoveredPage = para.page
    if (prevPage !== null && prevPage !== para.page) renderPageParaOverlay(prevPage)
    renderPageParaOverlay(para.page)
  }

  function hasNonCollapsedSelection() {
    const sel = window.getSelection()
    return Boolean(sel && !sel.isCollapsed && sel.toString().trim().length > 0)
  }

  function hitTestParagraph(clientX, clientY) {
    if (loadState !== 'ready' || !hasText) return null
    const target = document.elementFromPoint(clientX, clientY)
    if (!target) return null
    if (target.closest?.('.ps-para-hover-btn')) {
      return hoveredParaId ? byId.get(hoveredParaId) || null : null
    }
    const pageEl = target.closest?.('#viewer .page[data-page-number]')
    if (!pageEl) return null
    const pageNum = Number(pageEl.dataset.pageNumber)
    const list = byPage.get(pageNum)
    if (!list || !list.length) return null
    const rect = pageEl.getBoundingClientRect()
    if (rect.width <= 10 || rect.height <= 10) return null
    const nx = (clientX - rect.left) / rect.width
    const ny = (clientY - rect.top) / rect.height
    if (nx < 0 || nx > 1 || ny < 0 || ny > 1) return null

    const padX = 0.015
    const padY = 0.009
    let best = null
    let bestArea = Infinity
    for (const p of list) {
      if (!p.translatable) continue
      const b = p.bbox
      if (nx >= b.x - padX && nx <= b.x + b.w + padX && ny >= b.y - padY && ny <= b.y + b.h + padY) {
        const area = b.w * b.h
        if (area < bestArea) {
          bestArea = area
          best = p
        }
      }
    }
    return best
  }

  function processHoverPointer() {
    hoverRaf = 0
    if (!lastPointerEvent) return
    if (pointerDownInViewer || hasNonCollapsedSelection() || glossaryOpen) {
      clearHoverOverlay()
      return
    }
    const para = hitTestParagraph(lastPointerEvent.clientX, lastPointerEvent.clientY)
    if (para) {
      setHoverParagraph(para)
    } else if (hoveredParaId) {
      clearTimeout(hoverHideTimer)
      hoverHideTimer = setTimeout(clearHoverOverlay, 160)
    }
  }

  container.addEventListener('pointermove', e => {
    if (e.pointerType === 'touch') return
    lastPointerEvent = { clientX: e.clientX, clientY: e.clientY }
    if (!hoverRaf) {
      hoverRaf = requestAnimationFrame(processHoverPointer)
    }
  }, { passive: true })

  container.addEventListener('pointerdown', e => {
    if (e.target instanceof Element && e.target.closest('.ps-para-hover-btn')) return
    pointerDownInViewer = true
    clearHoverOverlay()
  }, { passive: true })

  window.addEventListener('pointerup', () => {
    pointerDownInViewer = false
  }, { passive: true })

  container.addEventListener('mouseleave', () => {
    clearTimeout(hoverHideTimer)
    hoverHideTimer = setTimeout(clearHoverOverlay, 140)
  })

  container.addEventListener('scroll', () => {
    clearHoverOverlay()
  }, { passive: true })

  function setActiveParagraph(paraId, { scrollCard = false, flashPdf = false } = {}) {
    const prevPara = activeParaId ? byId.get(activeParaId) : null
    activeParaId = paraId
    const nextPara = paraId ? byId.get(paraId) : null

    for (const el of biParaList.querySelectorAll('.ps-bi-card')) {
      const isAct = el.dataset.paraId === paraId
      el.classList.toggle('is-active', isAct)
      const badge = el.querySelector('.ps-bi-badge-active')
      if (badge) badge.hidden = !isAct
    }

    if (prevPara && (!nextPara || prevPara.page !== nextPara.page)) {
      renderPageParaOverlay(prevPara.page)
    }
    if (nextPara && flashPdf) {
      clearTimeout(activeFlashTimer)
      renderPageParaOverlay(nextPara.page)
      activeFlashTimer = setTimeout(() => {
        if (activeParaId === nextPara.id) {
          const p = nextPara.page
          renderPageParaOverlay(p)
        }
      }, 2400)
    }
    if (scrollCard && paraId) {
      const card = biParaList.querySelector(`.ps-bi-card[data-para-id="${CSS.escape(paraId)}"]`)
      if (card) card.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    }
  }

  function locateParagraphInPdf(para) {
    if (!para || !doc) return
    const targetOffset = clamp((para.bbox?.y || 0) - 0.14, 0, 1)
    jumpToPageOffset(para.page, targetOffset)
    setActiveParagraph(para.id, { scrollCard: false, flashPdf: true })
    onDismissOverlays()
    requestAnimationFrame(() => {
      renderPageParaOverlay(para.page)
    })
  }

  function handleHoverTranslateClick(paraId) {
    const para = byId.get(paraId)
    if (!para) return
    if (!isBilingualOpen()) openBilingualPanel()
    if (scope === 'page' && currentPage !== para.page) {
      currentPage = para.page
      renderParaList()
    }
    setActiveParagraph(para.id, { scrollCard: true, flashPdf: true })
    const st = getParaState(para.id)
    if (st.status !== 'ok' || !st.translation?.text) {
      translateParagraph(para.id, { force: false })
    }
  }

  // --- Bilingual panel card rendering ---
  function updateCardDOM(paraId) {
    const para = byId.get(paraId)
    if (!para) return
    const card = biParaList.querySelector(`.ps-bi-card[data-para-id="${CSS.escape(paraId)}"]`)
    if (!card) return
    const st = getParaState(paraId)

    const targetEl = card.querySelector('.ps-bi-target')
    const trBtn = card.querySelector('.ps-bi-translate-btn')
    const copyBtn = card.querySelector('.ps-bi-copy-btn')
    const retryBtn = card.querySelector('.ps-bi-retry-btn')
    const footEl = card.querySelector('.ps-bi-card-foot')
    const termsEl = card.querySelector('.ps-bi-terms')

    const isDone = st.status === 'ok' && Boolean(st.translation?.text)
    const isLoading = st.status === 'loading'
    const isError = st.status === 'error'

    targetEl.dataset.state = isLoading ? 'loading' : (isDone ? 'ok' : (isError ? 'error' : 'idle'))
    if (isLoading) {
      targetEl.textContent = mode === 'context' ? '正在结合前后段落语境翻译…' : '正在快速直译…'
    } else if (isDone) {
      targetEl.textContent = st.translation.text
    } else if (isError) {
      targetEl.textContent = st.error || '翻译失败，请重试'
    } else {
      targetEl.textContent = para.translatable
        ? '点击「翻译」或悬停原文段落一键翻译'
        : '该段不含英文内容'
    }

    trBtn.disabled = !para.translatable || isLoading
    trBtn.textContent = isLoading ? '翻译中…' : (isDone ? '重译' : '翻译')
    copyBtn.disabled = !isDone
    retryBtn.hidden = !isError

    termsEl.textContent = ''
    const terms = isDone && Array.isArray(st.translation?.terms) ? st.translation.terms : []
    if (terms.length) {
      termsEl.hidden = false
      for (const item of terms) {
        const chip = document.createElement('span')
        chip.className = 'ps-bi-term-chip'
        chip.textContent = `${item.source} → ${item.target}`
        termsEl.append(chip)
      }
    } else {
      termsEl.hidden = true
    }

    if (isDone) {
      const cacheLabel = st.translation.cached ? '本机缓存' : '已缓存'
      footEl.textContent = `${st.translation.provider || (mode === 'context' ? '本机语境翻译' : '本机离线翻译')} · ${cacheLabel}`
      footEl.hidden = false
    } else {
      footEl.textContent = ''
      footEl.hidden = true
    }

    if (hoveredParaId === paraId && hoveredPage === para.page) {
      renderPageParaOverlay(para.page)
    }
  }

  function buildParaCard(para) {
    const card = document.createElement('article')
    card.className = 'ps-bi-card'
    card.dataset.paraId = para.id
    card.dataset.page = String(para.page)
    card.dataset.kind = para.kind || 'body'
    if (para.id === activeParaId) card.classList.add('is-active')

    const head = document.createElement('div')
    head.className = 'ps-bi-card-head'

    const badges = document.createElement('div')
    badges.className = 'ps-bi-badges'

    const idxBadge = document.createElement('span')
    idxBadge.className = 'ps-bi-badge'
    idxBadge.textContent = `P${para.page} · 第 ${para.index + 1} 段`
    badges.append(idxBadge)

    if (para.column === 'left' || para.column === 'right') {
      const colBadge = document.createElement('span')
      colBadge.className = 'ps-bi-badge'
      colBadge.textContent = para.column === 'left' ? '左栏' : '右栏'
      badges.append(colBadge)
    }
    if (para.kind === 'heading') {
      const hBadge = document.createElement('span')
      hBadge.className = 'ps-bi-badge'
      hBadge.textContent = '标题'
      badges.append(hBadge)
    }

    const activeBadge = document.createElement('span')
    activeBadge.className = 'ps-bi-badge ps-bi-badge-active'
    activeBadge.textContent = '当前段'
    activeBadge.hidden = para.id !== activeParaId
    badges.append(activeBadge)

    const actions = document.createElement('div')
    actions.className = 'ps-bi-card-actions'

    const locateBtn = document.createElement('button')
    locateBtn.type = 'button'
    locateBtn.className = 'ps-bi-card-btn ps-bi-locate-btn'
    locateBtn.textContent = '原文'
    locateBtn.title = `跳回第 ${para.page} 页对应原文`
    locateBtn.onclick = () => locateParagraphInPdf(para)

    const trBtn = document.createElement('button')
    trBtn.type = 'button'
    trBtn.className = 'ps-bi-card-btn ps-bi-translate-btn'
    trBtn.textContent = '翻译'
    trBtn.onclick = () => {
      setActiveParagraph(para.id, { scrollCard: false, flashPdf: true })
      const st = getParaState(para.id)
      const force = st.status === 'ok' && Boolean(st.translation?.text)
      translateParagraph(para.id, { force })
    }

    const retryBtn = document.createElement('button')
    retryBtn.type = 'button'
    retryBtn.className = 'ps-bi-card-btn ps-bi-retry-btn ps-bi-warn'
    retryBtn.textContent = '重试'
    retryBtn.hidden = true
    retryBtn.onclick = () => {
      setActiveParagraph(para.id, { scrollCard: false, flashPdf: true })
      translateParagraph(para.id, { force: true })
    }

    const copyBtn = document.createElement('button')
    copyBtn.type = 'button'
    copyBtn.className = 'ps-bi-card-btn ps-bi-copy-btn'
    copyBtn.textContent = '复制译文'
    copyBtn.disabled = true
    let copyTimer = null
    copyBtn.onclick = () => {
      const st = getParaState(para.id)
      const txt = st.translation?.text
      if (!txt) return
      copyText(txt).then(() => {
        clearTimeout(copyTimer)
        copyBtn.textContent = '已复制'
        copyTimer = setTimeout(() => { copyBtn.textContent = '复制译文' }, 1400)
      }).catch(() => {
        clearTimeout(copyTimer)
        copyBtn.textContent = '复制失败'
        copyTimer = setTimeout(() => { copyBtn.textContent = '复制译文' }, 1400)
      })
    }

    actions.append(locateBtn, trBtn, retryBtn, copyBtn)
    head.append(badges, actions)

    const sourceEl = document.createElement('div')
    sourceEl.className = 'ps-bi-source'
    sourceEl.textContent = para.text
    sourceEl.title = '点击回到对应 PDF 原文'
    sourceEl.onclick = () => locateParagraphInPdf(para)

    const targetEl = document.createElement('div')
    targetEl.className = 'ps-bi-target'

    const termsEl = document.createElement('div')
    termsEl.className = 'ps-bi-terms'
    termsEl.hidden = true

    const footEl = document.createElement('div')
    footEl.className = 'ps-bi-card-foot'
    footEl.hidden = true

    card.append(head, sourceEl, targetEl, termsEl, footEl)
    return card
  }

  function renderParaList() {
    biParaList.textContent = ''
    biPageTag.textContent = `第 ${currentPage} / ${totalPages || doc?.numPages || 1} 页`

    if (loadState !== 'ready') {
      biEmptyPageHint.hidden = true
      return
    }
    if (!hasText) {
      biEmptyPageHint.hidden = false
      biEmptyPageHint.textContent = '当前 PDF 未检测到可提取文本（可能是纯图片扫描件），无法自动分段翻译。建议先做 OCR 后再重新导入，仍可使用整篇笔记。'
      return
    }

    const items = scope === 'all' ? paragraphs : (byPage.get(currentPage) || [])
    if (!items.length) {
      biEmptyPageHint.hidden = false
      biEmptyPageHint.textContent = `第 ${currentPage} 页未检测到正文段落（可能为纯图页、扫描页或公式页）。可翻页查看其他页面，或切换到「全部页」。`
      return
    }
    biEmptyPageHint.hidden = true
    const frag = document.createDocumentFragment()
    let lastP = null
    for (const para of items) {
      if (scope === 'all' && para.page !== lastP) {
        lastP = para.page
        const div = document.createElement('div')
        div.className = 'ps-bi-page-divider'
        div.textContent = `第 ${para.page} 页`
        frag.append(div)
      }
      frag.append(buildParaCard(para))
    }
    biParaList.append(frag)
    for (const para of items) {
      updateCardDOM(para.id)
    }
  }

  // --- Load document paragraphs & SQLite cache ---
  async function loadBilingualState(targetMode = mode, { preserveActive = true } = {}) {
    const nextMode = normalizeMode(targetMode)
    const modeChanged = nextMode !== mode
    if (modeChanged) {
      stopFullJob('idle')
      mode = nextMode
      saveMode(mode)
    }
    syncModeButtons()
    const mySeq = ++loadSeq
    loadState = 'loading'
    biErrorBanner.hidden = true
    biScannedNotice.hidden = true
    updateProgressUI()

    try {
      const res = await fetch(`/bilingual/${key}?mode=${encodeURIComponent(mode)}`)
      if (mySeq !== loadSeq) return false
      if (!res.ok) {
        throw new Error(await parseErrorMessage(res, '加载段落与译文缓存失败'))
      }
      const data = await res.json()
      if (mySeq !== loadSeq) return false

      docTitle = data.title || ''
      totalPages = data.total_pages || doc?.numPages || 0
      hasText = Boolean(data.has_text)
      glossaryVersion = data.glossary_version || ''
      paragraphs = Array.isArray(data.paragraphs) ? data.paragraphs : []
      byId = new Map()
      byPage = new Map()
      paraStates = new Map()
      for (const p of paragraphs) {
        byId.set(p.id, p)
        if (!byPage.has(p.page)) byPage.set(p.page, [])
        byPage.get(p.page).push(p)
        if (p.translation && typeof p.translation.text === 'string' && p.translation.text.trim()) {
          paraStates.set(p.id, { status: 'ok', translation: p.translation, error: '' })
        } else {
          paraStates.set(p.id, { status: 'idle', translation: null, error: '' })
        }
      }
      if (!preserveActive || (activeParaId && !byId.has(activeParaId))) {
        activeParaId = null
      }
      loadState = 'ready'
      if (!hasText) {
        biScannedNotice.hidden = false
        biScannedNotice.textContent = '提示：当前 PDF 为扫描件或无可选文本，无法自动分段与翻译；建议先做 OCR 后导入，阅读器内仍可自由记笔记。'
      } else {
        biScannedNotice.hidden = true
      }
      updateProgressUI()
      renderParaList()
      return true
    } catch (err) {
      if (mySeq !== loadSeq) return false
      loadState = 'error'
      biErrorText.textContent = err?.message || '段落识别加载失败，请重试'
      biErrorBanner.hidden = false
      updateProgressUI()
      return false
    }
  }

  // --- Single paragraph translation with race-condition protection ---
  async function translateParagraph(paraId, { force = false } = {}) {
    const para = byId.get(paraId)
    if (!para || !para.translatable) return { ok: false, skipped: true }
    if (!token) {
      const st = getParaState(paraId)
      st.status = 'error'
      st.error = '校验凭证缺失，请刷新页面后重试'
      updateCardDOM(paraId)
      return { ok: false }
    }

    const prevAc = inFlightControllers.get(paraId)
    if (prevAc) {
      try {
        prevAc.abort()
      } catch {
        // ignore
      }
    }
    const ac = new AbortController()
    inFlightControllers.set(paraId, ac)

    const myMode = mode
    const myClearEpoch = clearEpoch
    const myReqSeq = (paraReqSeq.get(paraId) || 0) + 1
    paraReqSeq.set(paraId, myReqSeq)

    const st = getParaState(paraId)
    st.status = 'loading'
    st.error = ''
    updateCardDOM(paraId)
    updateProgressUI()

    try {
      const res = await fetch(`/bilingual/${key}/translate`, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ para_id: paraId, mode: myMode, force: Boolean(force) }),
        signal: ac.signal,
      })
      if (myMode !== mode || myClearEpoch !== clearEpoch || paraReqSeq.get(paraId) !== myReqSeq) {
        return { ok: false, stale: true }
      }
      if (!res.ok) {
        const msg = await parseErrorMessage(res, '本机段落翻译失败，请重试')
        throw new Error(msg)
      }
      const data = await res.json()
      if (myMode !== mode || myClearEpoch !== clearEpoch || paraReqSeq.get(paraId) !== myReqSeq) {
        return { ok: false, stale: true }
      }
      if (data.glossary_version && glossaryVersion && data.glossary_version !== glossaryVersion) {
        // Glossary changed externally mid-flight: update current version and accept this fresh result.
        glossaryVersion = data.glossary_version
      }
      st.status = 'ok'
      st.error = ''
      st.translation = {
        text: data.text,
        provider: data.provider,
        terms: Array.isArray(data.terms) ? data.terms : [],
        updated_at: data.updated_at,
        cached: Boolean(data.cached),
      }
      updateCardDOM(paraId)
      updateProgressUI()
      return { ok: true, data }
    } catch (err) {
      if (err?.name === 'AbortError') {
        if (myMode === mode && myClearEpoch === clearEpoch && paraReqSeq.get(paraId) === myReqSeq) {
          st.status = st.translation ? 'ok' : 'idle'
          updateCardDOM(paraId)
          updateProgressUI()
        }
        return { ok: false, aborted: true }
      }
      if (myMode !== mode || myClearEpoch !== clearEpoch || paraReqSeq.get(paraId) !== myReqSeq) {
        return { ok: false, stale: true }
      }
      st.status = 'error'
      st.error = err?.message || '段落翻译失败，请重试'
      updateCardDOM(paraId)
      updateProgressUI()
      return { ok: false, error: st.error }
    } finally {
      if (inFlightControllers.get(paraId) === ac) {
        inFlightControllers.delete(paraId)
      }
    }
  }

  // --- Full-document serial translation job (4.3) ---
  async function runFullTranslation({ onlyFailed = false } = {}) {
    if (loadState !== 'ready' || !hasText) return
    if (jobState === 'running') return

    const queue = paragraphs.filter(p => {
      if (!p.translatable) return false
      const st = getParaState(p.id)
      if (onlyFailed) return st.status === 'error'
      return !(st.status === 'ok' && st.translation?.text)
    })
    if (!queue.length) {
      jobState = 'done'
      updateProgressUI()
      return
    }

    const myJobId = ++fullJobId
    const myMode = mode
    const myClearEpoch = clearEpoch
    jobState = 'running'
    updateProgressUI()

    for (const para of queue) {
      if (myJobId !== fullJobId || jobState !== 'running' || myMode !== mode || myClearEpoch !== clearEpoch) {
        return
      }
      jobCurrentParaId = para.id
      updateProgressUI()
      const res = await translateParagraph(para.id, { force: onlyFailed })
      if (myJobId !== fullJobId || jobState !== 'running' || myMode !== mode || myClearEpoch !== clearEpoch) {
        return
      }
      if (res?.aborted || res?.stale) {
        return
      }
    }

    if (myJobId === fullJobId && jobState === 'running') {
      jobCurrentParaId = null
      jobState = 'done'
      updateProgressUI()
    }
  }

  function pauseFullTranslation() {
    if (jobState !== 'running') return
    stopFullJob('paused')
  }

  async function clearDocumentTranslations() {
    if (!window.confirm('确定清除本篇论文的全部本地译文缓存吗？原 PDF、高亮批注和整篇笔记不受任何影响。')) {
      return
    }
    stopFullJob('idle')
    clearEpoch++
    try {
      const res = await fetch(`/bilingual/${key}/clear`, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode: 'all' }),
      })
      if (!res.ok) {
        throw new Error(await parseErrorMessage(res, '清除本篇译文失败'))
      }
      for (const p of paragraphs) {
        paraStates.set(p.id, { status: 'idle', translation: null, error: '' })
      }
      renderParaList()
      updateProgressUI()
      if (hoveredPage !== null) renderPageParaOverlay(hoveredPage)
    } catch (err) {
      biErrorText.textContent = err?.message || '清除译文失败，请稍后重试'
      biErrorBanner.hidden = false
    }
  }

  async function exportBilingualMarkdown() {
    if (loadState !== 'ready') return
    biExportMdBtn.disabled = true
    try {
      const res = await fetch(`/bilingual/${key}/export?mode=${encodeURIComponent(mode)}`)
      if (!res.ok) {
        throw new Error(await parseErrorMessage(res, '导出双语 Markdown 失败'))
      }
      const blob = await res.blob()
      const safeName = (docTitle || 'paper').replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').slice(0, 60).trim() || 'paper'
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `${safeName}-双语对照.md`
      document.body.append(a)
      a.click()
      a.remove()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (err) {
      biErrorText.textContent = err?.message || '导出双语 Markdown 失败'
      biErrorBanner.hidden = false
    } finally {
      updateProgressUI()
    }
  }

  // --- Glossary Manager (4.4) ---
  function showGlossaryBanner(message, state = 'info', showReload = false) {
    if (!message) {
      glossaryBanner.hidden = true
      glossaryBannerText.textContent = ''
      glossaryReloadBtn.hidden = true
      return
    }
    glossaryBanner.hidden = false
    glossaryBanner.dataset.state = state
    glossaryBannerText.textContent = message
    glossaryReloadBtn.hidden = !showReload
  }

  function renderGlossaryList() {
    const q = glossarySearch.trim().toLowerCase()
    const filtered = q
      ? glossaryEntries.filter(e => e.source.toLowerCase().includes(q) || e.target.toLowerCase().includes(q))
      : glossaryEntries
    glossaryCount.textContent = q ? `${filtered.length} / ${glossaryEntries.length} 条` : `共 ${glossaryEntries.length} 条`
    glossaryList.textContent = ''
    glossaryEmpty.hidden = filtered.length > 0

    const frag = document.createDocumentFragment()
    for (const entry of filtered) {
      const row = document.createElement('div')
      row.className = 'ps-gl-row'
      row.dataset.source = entry.source

      if (glossaryEditingSource === entry.source) {
        const editGrid = document.createElement('div')
        editGrid.className = 'ps-gl-edit-grid'

        const srcIn = document.createElement('input')
        srcIn.type = 'text'
        srcIn.className = 'ps-gl-edit-input ps-gl-edit-src'
        srcIn.value = entry.source
        srcIn.maxLength = 120
        srcIn.setAttribute('aria-label', '编辑英文术语')

        const tgtIn = document.createElement('input')
        tgtIn.type = 'text'
        tgtIn.className = 'ps-gl-edit-input ps-gl-edit-tgt'
        tgtIn.value = entry.target
        tgtIn.maxLength = 120
        tgtIn.setAttribute('aria-label', '编辑中文译法')

        const act = document.createElement('div')
        act.className = 'ps-gl-row-actions'

        const saveBtn = document.createElement('button')
        saveBtn.type = 'button'
        saveBtn.className = 'ps-bi-action ps-bi-primary ps-gl-save-btn'
        saveBtn.textContent = '保存'
        saveBtn.disabled = glossaryBusy
        saveBtn.onclick = () => submitGlossaryUpdate(entry.source, srcIn.value, tgtIn.value)

        const cancelBtn = document.createElement('button')
        cancelBtn.type = 'button'
        cancelBtn.className = 'ps-bi-action ps-gl-cancel-btn'
        cancelBtn.textContent = '取消'
        cancelBtn.onclick = () => {
          glossaryEditingSource = null
          renderGlossaryList()
        }

        const onKey = e => {
          if (e.key === 'Enter') {
            e.preventDefault()
            submitGlossaryUpdate(entry.source, srcIn.value, tgtIn.value)
          } else if (e.key === 'Escape') {
            e.preventDefault()
            e.stopPropagation()
            glossaryEditingSource = null
            renderGlossaryList()
          }
        }
        srcIn.addEventListener('keydown', onKey)
        tgtIn.addEventListener('keydown', onKey)

        act.append(saveBtn, cancelBtn)
        editGrid.append(srcIn, tgtIn, act)
        row.append(editGrid)
      } else {
        const textWrap = document.createElement('div')
        textWrap.className = 'ps-gl-row-text'
        const srcSpan = document.createElement('span')
        srcSpan.className = 'ps-gl-src'
        srcSpan.textContent = entry.source
        const arrow = document.createElement('span')
        arrow.className = 'ps-gl-arrow'
        arrow.textContent = '→'
        const tgtSpan = document.createElement('span')
        tgtSpan.className = 'ps-gl-tgt'
        tgtSpan.textContent = entry.target
        textWrap.append(srcSpan, arrow, tgtSpan)

        const act = document.createElement('div')
        act.className = 'ps-gl-row-actions'

        const editBtn = document.createElement('button')
        editBtn.type = 'button'
        editBtn.className = 'ps-bi-action ps-gl-edit-btn'
        editBtn.textContent = '编辑'
        editBtn.disabled = glossaryBusy
        editBtn.onclick = () => {
          glossaryEditingSource = entry.source
          renderGlossaryList()
          const input = glossaryList.querySelector('.ps-gl-edit-tgt')
          if (input) {
            input.focus()
            input.select()
          }
        }

        const delBtn = document.createElement('button')
        delBtn.type = 'button'
        delBtn.className = 'ps-bi-action ps-bi-danger ps-gl-del-btn'
        delBtn.textContent = '删除'
        delBtn.disabled = glossaryBusy
        delBtn.onclick = () => submitGlossaryDelete(entry.source)

        act.append(editBtn, delBtn)
        row.append(textWrap, act)
      }
      frag.append(row)
    }
    glossaryList.append(frag)
  }

  async function loadGlossary({ quiet = false } = {}) {
    glossaryBusy = true
    if (!quiet) showGlossaryBanner('正在加载术语表…', 'info', false)
    try {
      const res = await fetch('/glossary')
      if (!res.ok) throw new Error(await parseErrorMessage(res, '加载术语表失败'))
      const data = await res.json()
      glossaryFileVersion = data.version || ''
      glossaryEntries = Array.isArray(data.entries) ? data.entries : []
      glossaryEditingSource = null
      if (!quiet) showGlossaryBanner('', 'info', false)
      renderGlossaryList()
      return data
    } catch (err) {
      showGlossaryBanner(err?.message || '加载术语表失败', 'error', true)
      return null
    } finally {
      glossaryBusy = false
      renderGlossaryList()
    }
  }

  async function handleGlossaryMutated(data, successMessage) {
    const prevVer = glossaryVersion
    glossaryFileVersion = data.version || ''
    glossaryEntries = Array.isArray(data.entries) ? data.entries : []
    glossaryEditingSource = null
    showGlossaryBanner(successMessage, 'info', false)
    renderGlossaryList()
    if (data.glossary_version && data.glossary_version !== prevVer) {
      stopFullJob('idle')
      clearEpoch++
      await loadBilingualState(mode, { preserveActive: true })
      if (typeof onGlossaryChanged === 'function') onGlossaryChanged(data)
    }
  }

  async function postGlossary(endpoint, body, successMessage) {
    if (glossaryBusy) return false
    glossaryBusy = true
    glossaryAddBtn.disabled = true
    renderGlossaryList()
    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (res.status === 409) {
        const errData = await res.json().catch(() => ({}))
        showGlossaryBanner(
          errData?.error || '术语表已在其他窗口更新，请先刷新后再保存，避免覆盖',
          'conflict',
          true,
        )
        return false
      }
      if (!res.ok) {
        throw new Error(await parseErrorMessage(res, '保存术语失败'))
      }
      const data = await res.json()
      await handleGlossaryMutated(data, successMessage)
      return true
    } catch (err) {
      showGlossaryBanner(err?.message || '保存术语失败，请检查输入', 'error', false)
      return false
    } finally {
      glossaryBusy = false
      glossaryAddBtn.disabled = false
      renderGlossaryList()
    }
  }

  async function submitGlossaryAdd(e) {
    e.preventDefault()
    const source = glossaryAddSource.value.trim()
    const target = glossaryAddTarget.value.trim()
    if (!source || !target) {
      showGlossaryBanner('请填写完整的英文术语和中文译法', 'error', false)
      return
    }
    if (source.includes('=')) {
      showGlossaryBanner('英文术语不能包含等号（=）', 'error', false)
      return
    }
    const ok = await postGlossary(
      '/glossary/add',
      { source, target, version: glossaryFileVersion },
      `已新增术语「${source} → ${target}」，下次翻译立即生效`,
    )
    if (ok) {
      glossaryAddSource.value = ''
      glossaryAddTarget.value = ''
      glossaryAddSource.focus()
    }
  }

  async function submitGlossaryUpdate(origSource, rawSource, rawTarget) {
    const source = rawSource.trim()
    const target = rawTarget.trim()
    if (!source || !target) {
      showGlossaryBanner('英文术语和中文译法均不能为空', 'error', false)
      return
    }
    await postGlossary(
      '/glossary/update',
      { orig_source: origSource, source, target, version: glossaryFileVersion },
      `已更新术语「${source} → ${target}」，下次翻译立即生效`,
    )
  }

  async function submitGlossaryDelete(source) {
    if (!window.confirm(`确定删除术语「${source}」吗？删除后旧译文缓存将不再复用。`)) {
      return
    }
    await postGlossary(
      '/glossary/delete',
      { source, version: glossaryFileVersion },
      `已删除术语「${source}」`,
    )
  }

  async function openGlossary(prefill = null) {
    glossaryOpen = true
    glossaryModal.hidden = false
    glossaryBtn.setAttribute('aria-expanded', 'true')
    clearHoverOverlay()
    showGlossaryBanner('', 'info', false)
    await loadGlossary({ quiet: false })
    if (prefill && (prefill.source || prefill.target)) {
      glossaryAddSource.value = String(prefill.source || '').trim().slice(0, 120)
      glossaryAddTarget.value = String(prefill.target || '').trim().slice(0, 120)
      if (glossaryAddSource.value && !glossaryAddTarget.value) {
        glossaryAddTarget.focus()
      } else if (glossaryAddTarget.value) {
        glossaryAddTarget.focus()
        glossaryAddTarget.select()
      } else {
        glossaryAddSource.focus()
      }
    } else {
      glossarySearchInput.focus()
    }
  }

  function closeGlossary() {
    if (!glossaryOpen) return
    glossaryOpen = false
    glossaryModal.hidden = true
    glossaryBtn.setAttribute('aria-expanded', 'false')
    glossaryEditingSource = null
  }

  // --- Wire UI events ---
  modeOriginalBtn.onclick = () => {
    closeBilingualPanel()
    syncViewModeButtons()
  }
  modeBilingualBtn.onclick = () => {
    openBilingualPanel()
    syncViewModeButtons()
  }
  bilingualClose.onclick = () => {
    closeBilingualPanel()
    syncViewModeButtons()
  }
  biModeContext.onclick = () => {
    if (mode !== 'context') loadBilingualState('context')
  }
  biModeFast.onclick = () => {
    if (mode !== 'fast') loadBilingualState('fast')
  }
  biScopePage.onclick = () => {
    if (scope !== 'page') {
      scope = 'page'
      syncScopeButtons()
      renderParaList()
    }
  }
  biScopeAll.onclick = () => {
    if (scope !== 'all') {
      scope = 'all'
      syncScopeButtons()
      renderParaList()
    }
  }
  biFullStartBtn.onclick = () => runFullTranslation({ onlyFailed: false })
  biFullPauseBtn.onclick = () => pauseFullTranslation()
  biFullResumeBtn.onclick = () => runFullTranslation({ onlyFailed: false })
  biFullRetryFailedBtn.onclick = () => runFullTranslation({ onlyFailed: true })
  biExportMdBtn.onclick = () => exportBilingualMarkdown()
  biClearBtn.onclick = () => clearDocumentTranslations()
  biReloadBtn.onclick = () => loadBilingualState(mode)

  glossaryBtn.onclick = () => {
    if (glossaryOpen) closeGlossary()
    else openGlossary()
  }
  glossaryClose.onclick = closeGlossary
  glossaryModal.addEventListener('click', e => {
    if (e.target === glossaryModal) closeGlossary()
  })
  glossarySearchInput.addEventListener('input', () => {
    glossarySearch = glossarySearchInput.value
    renderGlossaryList()
  })
  glossaryAddForm.addEventListener('submit', submitGlossaryAdd)
  glossaryReloadBtn.onclick = () => loadGlossary({ quiet: false })

  // PDF.js bus hooks
  bus.on('pagechanging', ({ pageNumber }) => {
    if (!Number.isInteger(pageNumber)) return
    currentPage = pageNumber
    clearHoverOverlay()
    if (scope === 'page') {
      renderParaList()
    } else {
      biPageTag.textContent = `第 ${currentPage} / ${totalPages || doc?.numPages || 1} 页`
    }
  })
  bus.on('pagerendered', ({ pageNumber, error }) => {
    if (!error) renderPageParaOverlay(pageNumber)
  })
  bus.on('textlayerrendered', ({ pageNumber }) => {
    renderPageParaOverlay(pageNumber)
  })
  bus.on('scalechanging', () => {
    clearHoverOverlay()
    if (activeParaId) {
      const p = byId.get(activeParaId)
      if (p) requestAnimationFrame(() => renderPageParaOverlay(p.page))
    }
  })

  // Initial sync & background paragraph load
  syncModeButtons()
  syncScopeButtons()
  syncViewModeButtons()
  loadBilingualState(mode)

  return {
    syncViewModeButtons,
    openGlossary,
    closeGlossary,
    isGlossaryOpen: () => glossaryOpen,
    isJobRunning: () => jobState === 'running',
    pauseFullTranslation,
    reloadState: () => loadBilingualState(mode),
  }
}
