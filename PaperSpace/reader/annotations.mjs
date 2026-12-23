const COLORS = [
  { id: 'yellow', label: '黄色高亮', name: '黄色' },
  { id: 'green', label: '绿色高亮', name: '绿色' },
  { id: 'blue', label: '蓝色高亮', name: '蓝色' },
  { id: 'pink', label: '粉色高亮', name: '粉色' },
  { id: 'purple', label: '紫色高亮', name: '紫色' },
]
const VALID_COLORS = new Set(COLORS.map(c => c.id))
const COLOR_NAME_MAP = new Map(COLORS.map(c => [c.id, c.name]))
const MAX_QUOTE_LEN = 4000
const MAX_RECTS = 200
const MAX_TRANSLATE_LEN = 2000
const MAX_CONTEXT_SIDE_LEN = 350
const CONTEXT_SCAN_CHAR_LIMIT = 1800
const TRANSLATE_TIMEOUT_MS = 150_000
const TRANSLATE_MODE_KEY = 'paper-translate-mode'
const DEFAULT_TRANSLATE_PROVIDER = '本机离线翻译'
const DEFAULT_CONTEXT_PROVIDER = '本机语境翻译'
const KEEPALIVE_MAX_BYTES = 56 * 1024
const utf8Encoder = new TextEncoder()
const ABBREV_RE = /(?:^|[\s([{"'“‘])(?:(?:[a-z]\.){2,}|(?:e\.g|i\.e|et\s+al|vs|cf|etc|fig|figs|eq|eqs|sec|secs|tab|tabs|ref|refs|no|nos|vol|pp|p|ch|chap|app|alg|def|thm|lem|prop|cor|ex|dr|prof|mr|mrs|ms|st|ph\.d|inc|ltd|co|corp|dept|univ|approx|resp|min|max|avg|est|std|var|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec|[a-z])\.)$/i

function normalizeTranslateMode(raw) {
  return raw === 'fast' ? 'fast' : 'context'
}

function loadSavedTranslateMode() {
  try {
    return normalizeTranslateMode(localStorage.getItem(TRANSLATE_MODE_KEY))
  } catch {
    return 'context'
  }
}

function utf8ByteLength(str) {
  return utf8Encoder.encode(str).length
}

function codePointLength(str) {
  let n = 0
  for (const _ of str) n++
  return n
}

function normalizeTerms(raw) {
  if (!Array.isArray(raw)) return []
  const out = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const source = typeof item.source === 'string' ? item.source.trim() : ''
    const target = typeof item.target === 'string' ? item.target.trim() : ''
    if (source && target) {
      out.push({ source, target })
      if (out.length >= 8) break
    }
  }
  return out
}

function shouldShowTerms(terms, sourceText, resultText) {
  if (!terms.length) return false
  if (terms.length === 1) {
    const only = terms[0]
    if (only.source.toLowerCase() === sourceText.trim().toLowerCase() && only.target === resultText.trim()) {
      return false
    }
  }
  return true
}

function clamp01(v) {
  return Math.min(1, Math.max(0, v))
}

function round6(v) {
  return Math.round(v * 1e6) / 1e6
}

function safeColor(color) {
  return VALID_COLORS.has(color) ? color : 'yellow'
}

export function normalizeFilterQuery(raw) {
  return String(raw || '').trim().toLowerCase()
}

export function normalizeColorFilter(raw) {
  return VALID_COLORS.has(raw) ? raw : ''
}

export function matchesAnnotationFilter(anno, query, color) {
  if (!anno) return false
  const normColor = normalizeColorFilter(color)
  if (normColor && safeColor(anno.color) !== normColor) return false
  const normQuery = normalizeFilterQuery(query)
  if (!normQuery) return true
  const quote = String(anno.quote || '').toLowerCase()
  const note = String(anno.note || '').toLowerCase()
  return quote.includes(normQuery) || note.includes(normQuery)
}

export function filterAnnotations(list, query, color) {
  if (!Array.isArray(list)) return []
  const normQuery = normalizeFilterQuery(query)
  const normColor = normalizeColorFilter(color)
  const sorted = sortAnnotations([...list])
  if (!normQuery && !normColor) return sorted
  return sorted.filter(a => matchesAnnotationFilter(a, normQuery, normColor))
}

function buildZeroHitMessage(query, color) {
  const rawTrimmed = String(query || '').trim()
  const displayQuery = rawTrimmed.length > 24 ? rawTrimmed.slice(0, 24) + '…' : rawTrimmed
  const normColor = normalizeColorFilter(color)
  const colorName = normColor ? (COLOR_NAME_MAP.get(normColor) || normColor) : ''
  if (displayQuery && colorName) {
    return `没有找到同时符合“${displayQuery}”且为${colorName}的批注。`
  }
  if (displayQuery) {
    return `没有找到包含“${displayQuery}”的原文摘录或批注。`
  }
  if (colorName) {
    return `当前没有${colorName}高亮的批注。`
  }
  return '未找到匹配的批注，可修改关键词或颜色条件。'
}

function formatClock(date = new Date()) {
  const pad = n => String(n).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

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

function mergeNormalizedRects(rawRects) {
  const cleaned = []
  for (const r of rawRects) {
    if (!Number.isFinite(r.x) || !Number.isFinite(r.y) || !Number.isFinite(r.w) || !Number.isFinite(r.h)) continue
    const x1 = clamp01(r.x)
    const y1 = clamp01(r.y)
    const x2 = clamp01(r.x + r.w)
    const y2 = clamp01(r.y + r.h)
    const w = x2 - x1
    const h = y2 - y1
    if (w < 0.0005 || h < 0.0005) continue
    cleaned.push({ x: x1, y: y1, w, h })
  }
  if (!cleaned.length) return []
  cleaned.sort((a, b) => (Math.abs(a.y - b.y) > 0.006 ? a.y - b.y : a.x - b.x))
  const merged = []
  for (const cur of cleaned) {
    const prev = merged[merged.length - 1]
    if (prev) {
      const prevBottom = prev.y + prev.h
      const curBottom = cur.y + cur.h
      const overlapY = Math.min(prevBottom, curBottom) - Math.max(prev.y, cur.y)
      const minH = Math.min(prev.h, cur.h)
      const sameLine = overlapY >= minH * 0.45 && Math.abs(prev.y - cur.y) <= Math.max(prev.h, cur.h) * 0.55
      const horizClose = cur.x <= prev.x + prev.w + 0.014
      if (sameLine && horizClose) {
        const nx1 = Math.min(prev.x, cur.x)
        const ny1 = Math.min(prev.y, cur.y)
        const nx2 = Math.max(prev.x + prev.w, cur.x + cur.w)
        const ny2 = Math.max(prevBottom, curBottom)
        prev.x = nx1
        prev.y = ny1
        prev.w = nx2 - nx1
        prev.h = ny2 - ny1
        continue
      }
    }
    merged.push({ ...cur })
  }
  return merged.map(r => ({
    x: round6(r.x),
    y: round6(r.y),
    w: round6(Math.max(0.0005, Math.min(r.w, 1 - r.x))),
    h: round6(Math.max(0.0005, Math.min(r.h, 1 - r.y))),
  }))
}

function collectTextRangeRects(range, textLayer) {
  const rects = []
  const walker = document.createTreeWalker(textLayer, NodeFilter.SHOW_TEXT)
  let node
  while ((node = walker.nextNode())) {
    if (!node.nodeValue || !node.nodeValue.trim()) continue
    try {
      if (!range.intersectsNode(node)) continue
    } catch {
      continue
    }
    const sub = document.createRange()
    const startOffset = node === range.startContainer ? range.startOffset : 0
    const endOffset = node === range.endContainer ? range.endOffset : node.nodeValue.length
    if (endOffset <= startOffset) continue
    sub.setStart(node, startOffset)
    sub.setEnd(node, endOffset)
    for (const cr of sub.getClientRects()) {
      if (cr.width >= 1 && cr.height >= 1) rects.push(cr)
    }
  }
  if (!rects.length) {
    for (const cr of range.getClientRects()) {
      if (cr.width >= 1 && cr.height >= 1) rects.push(cr)
    }
  }
  return rects
}

function getTextItemSpan(textNode, textLayer) {
  let el = textNode?.parentElement
  while (el && el !== textLayer) {
    if (el.tagName === 'SPAN' && !el.classList.contains('highlight')) {
      return el
    }
    el = el.parentElement
  }
  return textNode?.parentElement || null
}

function isInsideHighlight(textNode, textLayer) {
  let el = textNode?.parentElement
  while (el && el !== textLayer) {
    if (el.classList?.contains('highlight')) return true
    el = el.parentElement
  }
  return false
}

function hasBrBetween(nodeA, nodeB, root) {
  if (!nodeA || !nodeB || nodeA === nodeB) return false
  let cur = nodeA
  let steps = 0
  while (cur && cur !== root && steps++ < 16) {
    if (cur.nextSibling) {
      cur = cur.nextSibling
      if (cur === nodeB || (cur.nodeType === 1 && cur.contains(nodeB))) return false
      if (cur.nodeType === 1) {
        if (cur.tagName === 'BR' || cur.querySelector('br')) return true
      }
    } else {
      cur = cur.parentNode
    }
  }
  return false
}

function getSegmentEdgeRect(seg, which) {
  if (!seg?.node || seg.end <= seg.start) return null
  try {
    const r = document.createRange()
    r.setStart(seg.node, seg.start)
    r.setEnd(seg.node, seg.end)
    const rects = r.getClientRects()
    if (rects && rects.length) {
      const picked = which === 'end' ? rects[rects.length - 1] : rects[0]
      if (picked && (picked.width > 0 || picked.height > 0)) return picked
    }
    const br = r.getBoundingClientRect()
    if (br && (br.width > 0 || br.height > 0)) return br
  } catch {
    // ignore
  }
  return null
}

function computeSegmentSeparator(segA, segB, textLayer) {
  if (!segA || !segB || segA.node === segB.node) return ''
  const hasTrailingWs = /[\s\u00A0]$/.test(segA.text)
  const hasLeadingWs = /^[\s\u00A0]/.test(segB.text)
  const br = hasBrBetween(segA.node, segB.node, textLayer)
  const spanA = getTextItemSpan(segA.node, textLayer)
  const spanB = getTextItemSpan(segB.node, textLayer)
  if (!br && spanA && spanA === spanB) return ''

  const rectA = getSegmentEdgeRect(segA, 'end')
  const rectB = getSegmentEdgeRect(segB, 'start')
  if (rectA && rectB) {
    const lineH = Math.max(rectA.height, rectB.height, 8)
    const sameLine = !br && Math.abs(rectB.top - rectA.top) <= lineH * 0.45
    if (!sameLine) {
      const verticalGap = rectB.top - rectA.bottom
      const isParaBreak = verticalGap > lineH * 0.75 || rectB.top < rectA.top - lineH * 1.5
      if (isParaBreak) return '\n'
      if (hasTrailingWs || hasLeadingWs) return ''
      if (/[A-Za-z]-$/.test(segA.text) && /^[a-z]/.test(segB.text)) return ''
      return ' '
    }
    if (hasTrailingWs || hasLeadingWs) return ''
    const gap = rectB.left - rectA.right
    const spaceThreshold = Math.max(1.5, Math.min(rectA.height, rectB.height) * 0.12)
    if (gap > spaceThreshold || gap < -lineH * 0.5) return ' '
    return ''
  }

  if (hasTrailingWs || hasLeadingWs) return ''
  if (br) {
    if (/[A-Za-z]-$/.test(segA.text) && /^[a-z]/.test(segB.text)) return ''
    return ' '
  }
  if (isInsideHighlight(segA.node, textLayer) || isInsideHighlight(segB.node, textLayer)) return ''
  if (/^[,.;:!?)}\]]/.test(segB.text) || /[({[\-]$/.test(segA.text)) return ''
  return ' '
}

function joinContextSegments(segs, textLayer) {
  let out = ''
  for (let i = 0; i < segs.length; i++) {
    if (i > 0) out += computeSegmentSeparator(segs[i - 1], segs[i], textLayer)
    out += segs[i].text
  }
  return out
}

function normalizeContextWhitespace(raw) {
  return String(raw || '')
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t\f\v\u00A0]+/g, ' ')
    .replace(/ *\n */g, '\n')
    .replace(/\n{2,}/g, '\n')
}

function findSentenceBoundaries(str) {
  const bounds = []
  const re = /(?:([.!?])(['"”’)\]]*)(\s+)|([。！？])(['"”’)\]]*)(\s*))/g
  let m
  while ((m = re.exec(str))) {
    const punct = m[1] || m[4]
    const closers = m[1] ? m[2] : m[5]
    const ws = m[1] ? m[3] : m[6]
    if (punct === '.') {
      const prefix = str.slice(Math.max(0, m.index - 24), m.index + 1)
      if (ABBREV_RE.test(prefix)) continue
    }
    const end = m.index + punct.length + closers.length
    const nextStart = end + ws.length
    bounds.push({ end, nextStart })
  }
  return bounds
}

function endsWithSentenceEnd(str) {
  const trimmed = String(str || '').trimEnd()
  if (!trimmed) return false
  const m = trimmed.match(/([.!?。！？])(['"”’)\]]*)$/)
  if (!m) return false
  if (m[1] === '.') {
    const idx = trimmed.length - m[0].length
    const prefix = trimmed.slice(Math.max(0, idx - 24), idx + 1)
    if (ABBREV_RE.test(prefix)) return false
  }
  return true
}

function sliceTailAtWordBoundary(str, budget) {
  const cps = Array.from(str)
  if (cps.length <= budget) return str
  const cutStart = cps.length - budget
  const prevChar = cps[cutStart - 1]
  const cand = cps.slice(cutStart).join('')
  if (/\s/.test(prevChar)) return cand.replace(/^[\s\u00A0]+/, '')
  const wsIdx = cand.search(/\s/)
  if (wsIdx > 0 && wsIdx < cand.length - 1) {
    const trimmed = cand.slice(wsIdx + 1).replace(/^[\s\u00A0]+/, '')
    if (trimmed) return trimmed
  }
  return cand
}

function sliceHeadAtWordBoundary(str, budget) {
  const cps = Array.from(str)
  if (cps.length <= budget) return str
  const cand = cps.slice(0, budget).join('')
  const nextChar = cps[budget]
  if (/[\s,.;:!?)]/.test(nextChar)) return cand.replace(/[\s\u00A0]+$/, '')
  const lastWs = cand.search(/\s[^\s]*$/)
  if (lastWs > 0) {
    const trimmed = cand.slice(0, lastWs).replace(/[\s\u00A0]+$/, '')
    if (trimmed) return trimmed
  }
  return cand
}

function trimContextBefore(rawBefore, maxChars = MAX_CONTEXT_SIDE_LEN) {
  if (maxChars <= 0) return ''
  let s = normalizeContextWhitespace(rawBefore)
  if (s.endsWith('\n')) return ''
  const lastNl = s.lastIndexOf('\n')
  if (lastNl >= 0) s = s.slice(lastNl + 1)
  s = s.replace(/^[\s\u00A0]+/, '')
  if (!s.trim()) return ''

  let trailingWs = ''
  if (s.endsWith(' ')) {
    trailingWs = ' '
    s = s.slice(0, -1).replace(/[\s\u00A0]+$/, '')
  }
  if (!s) return ''
  const budget = maxChars - codePointLength(trailingWs)
  if (budget <= 0) return ''

  const bounds = findSentenceBoundaries(s).filter(b => b.nextStart < s.length)
  let chosen = ''
  if (endsWithSentenceEnd(s)) {
    const prevSent = bounds.length
      ? s.slice(bounds[bounds.length - 1].nextStart).replace(/^[\s\u00A0]+/, '')
      : s
    chosen = codePointLength(prevSent) <= budget
      ? prevSent
      : sliceTailAtWordBoundary(prevSent, budget)
  } else {
    const curStart = bounds.length ? bounds[bounds.length - 1].nextStart : 0
    const curBefore = s.slice(curStart).replace(/^[\s\u00A0]+/, '')
    const withPrevStart = bounds.length >= 2 ? bounds[bounds.length - 2].nextStart : 0
    const withPrev = bounds.length ? s.slice(withPrevStart).replace(/^[\s\u00A0]+/, '') : curBefore
    if (codePointLength(withPrev) <= budget) {
      chosen = withPrev
    } else if (codePointLength(curBefore) <= budget) {
      chosen = curBefore
    } else {
      chosen = sliceTailAtWordBoundary(curBefore, budget)
    }
  }

  let out = chosen ? chosen + trailingWs : ''
  const outCps = Array.from(out)
  if (outCps.length > maxChars) {
    out = outCps.slice(outCps.length - maxChars).join('')
  }
  return out.trim() ? out : ''
}

function trimContextAfter(rawAfter, maxChars = MAX_CONTEXT_SIDE_LEN, selectedText = '') {
  if (maxChars <= 0) return ''
  let s = normalizeContextWhitespace(rawAfter)
  if (s.startsWith('\n')) return ''
  const firstNl = s.indexOf('\n')
  if (firstNl >= 0) s = s.slice(0, firstNl)
  s = s.replace(/[\s\u00A0]+$/, '')
  if (!s.trim()) return ''

  let leadingWs = ''
  if (s.startsWith(' ')) {
    leadingWs = ' '
    s = s.slice(1).replace(/^[\s\u00A0]+/, '')
  }
  if (!s) return ''
  const budget = maxChars - codePointLength(leadingWs)
  if (budget <= 0) return ''

  const afterStartsCloser = /^[)"'”’\].,!?;:。！？，；：]/.test(s)
  const atSentEnd = !afterStartsCloser && endsWithSentenceEnd(selectedText)
  const bounds = findSentenceBoundaries(s).filter(b => b.end > 0)
  let chosen = ''
  if (atSentEnd) {
    const nextSent = bounds.length
      ? s.slice(0, bounds[0].end).replace(/[\s\u00A0]+$/, '')
      : s
    chosen = codePointLength(nextSent) <= budget
      ? nextSent
      : sliceHeadAtWordBoundary(nextSent, budget)
  } else {
    const curAfter = bounds.length
      ? s.slice(0, bounds[0].end).replace(/[\s\u00A0]+$/, '')
      : s
    let withNext = curAfter
    if (bounds.length >= 2) {
      withNext = s.slice(0, bounds[1].end).replace(/[\s\u00A0]+$/, '')
    } else if (bounds.length === 1 && s.slice(bounds[0].nextStart).trim().length > 0) {
      withNext = s
    }
    if (codePointLength(withNext) <= budget) {
      chosen = withNext
    } else if (codePointLength(curAfter) <= budget) {
      const hasWordContent = /[A-Za-z0-9\u4e00-\u9fff]/.test(curAfter)
      chosen = hasWordContent ? curAfter : sliceHeadAtWordBoundary(withNext, budget)
    } else {
      chosen = sliceHeadAtWordBoundary(curAfter, budget)
    }
  }

  let out = chosen ? leadingWs + chosen : ''
  const outCps = Array.from(out)
  if (outCps.length > maxChars) {
    out = outCps.slice(0, maxChars).join('')
  }
  return out.trim() ? out : ''
}

function extractPageContext(range, textLayer, selectedText) {
  const empty = { before: '', after: '', hasContext: false, reason: 'unlocated' }
  if (!range || !textLayer || !selectedText) return empty
  try {
    const selStart = document.createRange()
    selStart.setStart(range.startContainer, range.startOffset)
    selStart.collapse(true)
    const selEnd = document.createRange()
    selEnd.setStart(range.endContainer, range.endOffset)
    selEnd.collapse(true)

    const beforeSegs = []
    const selectedSegs = []
    const afterSegs = []
    const pt = document.createRange()
    const walker = document.createTreeWalker(textLayer, NodeFilter.SHOW_TEXT)
    let node
    while ((node = walker.nextNode())) {
      const val = node.nodeValue
      if (!val) continue
      const parent = node.parentElement
      if (!parent || parent.closest('.endOfContent, script, style, noscript')) continue
      const len = val.length
      pt.setStart(node, 0)
      pt.collapse(true)
      if (pt.compareBoundaryPoints(Range.START_TO_START, selEnd) >= 0) {
        afterSegs.push({ node, start: 0, end: len, text: val })
        continue
      }
      pt.setStart(node, len)
      pt.collapse(true)
      if (pt.compareBoundaryPoints(Range.START_TO_START, selStart) <= 0) {
        beforeSegs.push({ node, start: 0, end: len, text: val })
        continue
      }
      const s = node === range.startContainer ? Math.max(0, Math.min(len, range.startOffset)) : 0
      const e = node === range.endContainer ? Math.max(s, Math.min(len, range.endOffset)) : len
      if (s > 0) beforeSegs.push({ node, start: 0, end: s, text: val.slice(0, s) })
      if (e > s) selectedSegs.push({ node, start: s, end: e, text: val.slice(s, e) })
      if (e < len) afterSegs.push({ node, start: e, end: len, text: val.slice(e) })
    }

    if (!selectedSegs.length) return empty
    const rawSelected = joinContextSegments(selectedSegs, textLayer)
    if (!rawSelected.trim()) return empty

    let beforeChars = 0
    let beforeIdx = beforeSegs.length
    while (beforeIdx > 0 && beforeChars < CONTEXT_SCAN_CHAR_LIMIT) {
      beforeIdx--
      beforeChars += beforeSegs[beforeIdx].text.length
    }
    const tailBefore = beforeSegs.slice(beforeIdx)

    let afterChars = 0
    let afterEnd = 0
    while (afterEnd < afterSegs.length && afterChars < CONTEXT_SCAN_CHAR_LIMIT) {
      afterChars += afterSegs[afterEnd].text.length
      afterEnd++
    }
    const headAfter = afterSegs.slice(0, afterEnd)

    let rawBefore = joinContextSegments(tailBefore, textLayer)
    if (tailBefore.length) {
      rawBefore += computeSegmentSeparator(tailBefore[tailBefore.length - 1], selectedSegs[0], textLayer)
    }
    const leadWsMatch = rawSelected.match(/^[\s\u00A0]+/)
    if (leadWsMatch) rawBefore += leadWsMatch[0]

    let rawAfter = ''
    const trailWsMatch = rawSelected.match(/[\s\u00A0]+$/)
    if (trailWsMatch) rawAfter += trailWsMatch[0]
    if (headAfter.length) {
      rawAfter += computeSegmentSeparator(selectedSegs[selectedSegs.length - 1], headAfter[0], textLayer)
      rawAfter += joinContextSegments(headAfter, textLayer)
    }

    const before = trimContextBefore(rawBefore, MAX_CONTEXT_SIDE_LEN)
    const after = trimContextAfter(rawAfter, MAX_CONTEXT_SIDE_LEN, selectedText)
    const hasContext = Boolean(before || after)
    return {
      before,
      after,
      hasContext,
      reason: hasContext ? 'ok' : 'empty',
    }
  } catch {
    return empty
  }
}

function sortAnnotations(list) {
  return list.sort((a, b) => {
    if (a.page !== b.page) return a.page - b.page
    if (a.anchor_y !== b.anchor_y) return a.anchor_y - b.anchor_y
    if (a.created_at !== b.created_at) return a.created_at < b.created_at ? -1 : 1
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0
  })
}

export function createTranslationBridge(getContext, builtinTranslate = null) {
  const translation = {
    provider: null,
    lastRequest: null,
    register(fn) {
      if (typeof fn !== 'function') throw new TypeError('翻译扩展必须是一个函数')
      this.provider = fn
      return () => {
        if (this.provider === fn) this.provider = null
      }
    },
    unregister() {
      this.provider = null
    },
    async translate(input, options = {}) {
      const ctx = getContext()
      const signal = options?.signal || input?.signal || null
      const payload = {
        paperKey: input.paperKey || ctx.paperKey,
        page: Number.isInteger(input.page) ? input.page : ctx.page,
        text: String(input.text || ''),
        rects: Array.isArray(input.rects) ? input.rects : [],
        source: input.source || 'selection',
        createdAt: new Date().toISOString(),
      }
      this.lastRequest = payload
      let eventResult = null
      let hasEventResult = false
      const evt = new CustomEvent('paperspace:translate-request', {
        detail: {
          ...payload,
          signal,
          respond(result) {
            hasEventResult = true
            eventResult = result
          },
        },
        cancelable: true,
      })
      window.dispatchEvent(evt)
      if (typeof this.provider === 'function') {
        const res = await this.provider(payload, { signal })
        if (typeof res === 'string') {
          return { status: 'ok', text: res, provider: '本地翻译', isOffline: false, isExtension: true, terms: [], request: payload }
        }
        if (res && typeof res === 'object' && typeof res.text === 'string') {
          return {
            status: 'ok',
            text: res.text,
            provider: res.provider || '本地翻译',
            isOffline: false,
            isExtension: true,
            terms: normalizeTerms(res.terms),
            request: payload,
          }
        }
        return { status: 'error', message: '本地翻译返回结果格式异常', isExtension: true, retryable: true, request: payload }
      }
      if (hasEventResult && eventResult !== null && eventResult !== undefined) {
        const resolved = await eventResult
        if (typeof resolved === 'string') {
          return { status: 'ok', text: resolved, provider: '本地翻译', isOffline: false, isExtension: true, terms: [], request: payload }
        }
        if (resolved && typeof resolved === 'object' && typeof resolved.text === 'string') {
          return {
            status: 'ok',
            text: resolved.text,
            provider: resolved.provider || '本地翻译',
            isOffline: false,
            isExtension: true,
            terms: normalizeTerms(resolved.terms),
            request: payload,
          }
        }
        return { status: 'error', message: '本地翻译返回结果格式异常', isExtension: true, retryable: true, request: payload }
      }
      if (typeof builtinTranslate === 'function') {
        return builtinTranslate(payload, {
          signal,
          mode: options?.mode,
          before: options?.before,
          after: options?.after,
        })
      }
      return {
        status: 'unconfigured',
        message: '本地翻译功能待接入，当前不会发送任何外部网络请求。可先复制选中文字进行翻译。',
        request: payload,
      }
    },
  }

  const api = {
    version: '4.1',
    getContext,
    translation,
  }
  window.PaperSpaceReader = api
  return api
}

export function initAnnotations(opts) {
  const {
    key,
    token,
    viewer,
    doc,
    bus,
    container,
    surface,
    viewerEl,
    jumpToPageOffset,
    alignPageOffset,
    openNotesPanel,
    isNotesOpen,
    onDismissOverlays,
    onQuickAddTerm,
  } = opts

  const $ = id => document.getElementById(id)
  const selToolbar = $('selectionToolbar')
  const selCrossPageHint = $('selCrossPageHint')
  const selFeedback = $('selFeedback')
  const selAnnotateBtn = $('selAnnotateBtn')
  const selCopyBtn = $('selCopyBtn')
  const selTranslateBtn = $('selTranslateBtn')
  const selRetryBtn = $('selRetryBtn')
  const selColorBtns = Array.from(selToolbar.querySelectorAll('.ps-color-btn'))

  const trPopover = $('translatePopover')
  const trStatus = $('translateStatus')
  const trModeGroup = $('translateModeGroup')
  const trModeContextBtn = $('translateModeContext')
  const trModeFastBtn = $('translateModeFast')
  const trMeta = $('translateMeta')
  const trBody = trPopover.querySelector('.ps-tr-body')
  const trSource = $('translateSource')
  const trContext = $('translateContext')
  const trContextHint = $('translateContextHint')
  const trContextBody = $('translateContextBody')
  const trResult = $('translateResult')
  const trTerms = $('translateTerms')
  const trTermsList = $('translateTermsList')
  const trAddTermBtn = $('translateAddTermBtn')
  const trSwitchFastBtn = $('translateSwitchFastBtn')
  const trRetryBtn = $('translateRetryBtn')
  const trCopyBtn = $('translateCopyBtn')
  const trCopyResultBtn = $('translateCopyResultBtn')
  const trClose = $('translateClose')

  const notesBadge = $('notesBadge')
  const notesSaveStatus = $('notesSaveStatus')
  const notesRetryBtn = $('notesRetryBtn')
  const notesReloadBtn = $('notesReloadBtn')
  const notesTabAnnos = $('notesTabAnnos')
  const notesTabFree = $('notesTabFree')
  const annoCount = $('annoCount')
  const annoListPane = $('annoListPane')
  const annoFilterBar = $('annoFilterBar')
  const annoSearch = $('annoSearch')
  const annoColorFilter = $('annoColorFilter')
  const annoFilterCount = $('annoFilterCount')
  const annoFilterClear = $('annoFilterClear')
  const annoEmpty = $('annoEmpty')
  const annoFilterEmpty = $('annoFilterEmpty')
  const annoFilterEmptyText = $('annoFilterEmptyText')
  const annoFilterEmptyClear = $('annoFilterEmptyClear')
  const annoList = $('annoList')
  const freeNotePane = $('freeNotePane')
  const freeNoteHint = $('freeNoteHint')
  const freeNoteInput = $('freeNoteInput')

  let annotations = []
  let filterQuery = ''
  let filterColor = ''
  let searchComposing = false
  let hlPointerStart = null
  let hlClickTimer = null
  let activeColor = localStorage.getItem('paper-hl-color')
  if (!VALID_COLORS.has(activeColor)) activeColor = 'yellow'
  let activeAnnoId = null
  let activeFlashTimer = null
  let pendingAnnoJump = null
  let pendingJumpTimer = null
  let currentSelection = null
  let feedbackTimer = null
  let selChangeTimer = null
  let activeTab = 'annos'
  let loadState = 'loading' // 'loading' | 'ready' | 'error'
  let loadSeq = 0
  let pendingEntryLocate = null
  let pendingCreate = null
  let creatingHighlight = false
  let pointerDown = false
  let lastSavedClock = ''
  let exitWarnNotice = ''

  // Freeform note serialized save state
  const noteState = {
    version: 0,
    savedContent: '',
    fromNotesMd: false,
    dirty: false,
    saving: false,
    queued: false,
    inFlightBody: null,
    inFlightKeepalive: false,
    inFlightPromise: null,
    error: '',
    conflict: false,
    timer: null,
    composing: false,
  }

  // Per-annotation serialized save state
  const annoStates = new Map()
  function getAnnoState(id) {
    let st = annoStates.get(id)
    if (!st) {
      st = {
        dirty: false,
        saving: false,
        deleting: false,
        queued: false,
        inFlightBody: null,
        inFlightKeepalive: false,
        inFlightPromise: null,
        error: '',
        conflict: false,
        timer: null,
        pendingColor: null,
        pendingNote: null,
      }
      annoStates.set(id, st)
    }
    return st
  }

  function withFastFallbackHint(msg, isContextMode) {
    if (!isContextMode) return msg
    if (!msg) return '语境翻译失败，请重试或切换为「快速直译」。'
    if (msg.includes('快速直译')) return msg
    const trimmed = msg.replace(/[。！!]+$/, '')
    return `${trimmed}。可切换为「快速直译」继续翻译。`
  }

  async function builtinTranslate(payload, { signal, mode, before = '', after = '' } = {}) {
    const isContextMode = mode === 'context'
    const text = String(payload.text || '').trim()
    if (!text) {
      return { status: 'error', message: '请先选择需要翻译的文字', retryable: false, request: payload }
    }
    const charCount = codePointLength(text)
    if (charCount > MAX_TRANSLATE_LEN) {
      return {
        status: 'too-long',
        message: `选中内容共 ${charCount} 字，超过单次 ${MAX_TRANSLATE_LEN} 字上限，请分段选择后再翻译。`,
        retryable: false,
        request: payload,
      }
    }
    if (!token) {
      return {
        status: 'error',
        message: '页面校验凭证缺失，请刷新阅读页后重试',
        retryable: true,
        request: payload,
      }
    }

    let reqBody
    if (isContextMode) {
      const safeBefore = typeof before === 'string'
        ? (codePointLength(before) > MAX_CONTEXT_SIDE_LEN ? trimContextBefore(before, MAX_CONTEXT_SIDE_LEN) : before)
        : ''
      const safeAfter = typeof after === 'string'
        ? (codePointLength(after) > MAX_CONTEXT_SIDE_LEN ? trimContextAfter(after, MAX_CONTEXT_SIDE_LEN, text) : after)
        : ''
      reqBody = {
        text,
        mode: 'context',
        before: safeBefore,
        after: safeAfter,
      }
    } else {
      reqBody = { text }
    }

    const controller = new AbortController()
    let timedOut = false
    const onExternalAbort = () => controller.abort()
    if (signal) {
      if (signal.aborted) return { status: 'aborted', request: payload }
      signal.addEventListener('abort', onExternalAbort, { once: true })
    }
    const timeoutId = setTimeout(() => {
      timedOut = true
      controller.abort()
    }, TRANSLATE_TIMEOUT_MS)

    try {
      const res = await fetch('/translate', {
        method: 'POST',
        headers: {
          'X-Key': token,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(reqBody),
        signal: controller.signal,
      })
      if (res.status === 404 || res.status === 405 || res.status === 501) {
        return {
          status: 'error',
          message: isContextMode
            ? '当前后台仍是旧版服务，暂不支持本机语境翻译。请返回主页点击右上角「退出程序」，再双击「打开论文库」快捷方式重启；也可先切换为「快速直译」。'
            : '当前后台仍是旧版服务，暂不支持本机翻译。请返回主页点击右上角「退出程序」，再双击「打开论文库」快捷方式重启。',
          retryable: true,
          request: payload,
        }
      }
      if (res.status === 403) {
        return {
          status: 'error',
          message: '本机访问校验失败，请刷新页面或重新从论文库打开。',
          retryable: true,
          request: payload,
        }
      }
      if (!res.ok) {
        let msg = ''
        try {
          const rawBody = await res.text()
          if (rawBody) {
            try {
              const data = JSON.parse(rawBody)
              if (typeof data === 'string') msg = data.trim()
              else if (data && typeof data === 'object' && typeof data.error === 'string') msg = data.error.trim()
              else if (data && typeof data === 'object' && typeof data.message === 'string') msg = data.message.trim()
            } catch {
              msg = rawBody.trim().slice(0, 200)
            }
          }
        } catch {
          // ignore unreadable body
        }
        const isOldService400 = res.status === 400 && (
          /翻译参数无效/i.test(msg)
          || (isContextMode && (
            !msg
            || /参数无效|翻译参数|不支持.*语境|不支持.*mode|未知参数|多余参数|invalid.*param|unknown.*field|unexpected.*key/i.test(msg)
          ))
        )
        if (isOldService400) {
          return {
            status: 'error',
            message: isContextMode
              ? '当前后台仍是旧版服务，暂不支持语境翻译。请返回主页点击右上角「退出程序」，再双击「打开论文库」快捷方式重启；也可先切换为「快速直译」。'
              : '当前后台仍是旧版服务，翻译参数不兼容。请返回主页点击右上角「退出程序」，再双击「打开论文库」快捷方式重启。',
            retryable: true,
            request: payload,
          }
        }
        if (!msg) {
          if (res.status === 504) msg = isContextMode ? '本机语境翻译超时，请缩短选中段落后重试' : '本机翻译超时，请缩短选中段落后重试'
          else if (res.status === 503) msg = isContextMode ? '本机语境翻译服务尚未就绪或暂时繁忙，请稍后重试' : '本机离线翻译服务尚未就绪或暂时繁忙，请稍后重试'
          else if (res.status === 400) msg = '待翻译内容无效或超出长度限制，请分段选择后重试'
          else msg = isContextMode ? '本机语境翻译出错，请稍后重试' : '本机离线翻译出错，请稍后重试'
        }
        return {
          status: 'error',
          message: withFastFallbackHint(msg, isContextMode),
          retryable: true,
          request: payload,
        }
      }
      let data
      try {
        data = await res.json()
      } catch {
        return {
          status: 'error',
          message: withFastFallbackHint('本机翻译返回数据格式异常，请重试', isContextMode),
          retryable: true,
          request: payload,
        }
      }
      if (!data || typeof data.text !== 'string') {
        return {
          status: 'error',
          message: withFastFallbackHint('本机翻译返回结果格式异常，请重试', isContextMode),
          retryable: true,
          request: payload,
        }
      }
      return {
        status: 'ok',
        text: data.text,
        provider: typeof data.provider === 'string' && data.provider.trim()
          ? data.provider.trim()
          : (isContextMode ? DEFAULT_CONTEXT_PROVIDER : DEFAULT_TRANSLATE_PROVIDER),
        isOffline: true,
        mode: isContextMode ? 'context' : 'fast',
        terms: normalizeTerms(data.terms),
        request: payload,
      }
    } catch {
      if (controller.signal.aborted) {
        if (timedOut) {
          return {
            status: 'error',
            message: withFastFallbackHint(
              isContextMode ? '本机语境翻译超时，请缩短选中段落后重试' : '本机翻译超时，请缩短选中段落后重试',
              isContextMode,
            ),
            retryable: true,
            request: payload,
          }
        }
        return { status: 'aborted', request: payload }
      }
      return {
        status: 'error',
        message: withFastFallbackHint('无法连接本机翻译服务，请确认论文库程序正在运行后重试', isContextMode),
        retryable: true,
        request: payload,
      }
    } finally {
      clearTimeout(timeoutId)
      if (signal) signal.removeEventListener('abort', onExternalAbort)
    }
  }

  const readerApi = createTranslationBridge(() => ({
    paperKey: key,
    page: viewer?.currentPageNumber || 1,
    totalPages: doc?.numPages || 0,
  }), builtinTranslate)

  function clearPendingJump() {
    clearTimeout(pendingJumpTimer)
    pendingJumpTimer = null
    pendingAnnoJump = null
  }

  function syncEditableLock() {
    const locked = loadState !== 'ready'
    freeNoteInput.disabled = locked
    annoList.inert = locked
    if (annoSearch) annoSearch.disabled = locked
    if (annoColorFilter) annoColorFilter.disabled = locked
    if (annoFilterClear) annoFilterClear.disabled = locked
    if (annoFilterEmptyClear) annoFilterEmptyClear.disabled = locked
    if (loadState === 'loading') {
      freeNoteInput.placeholder = '正在加载笔记…'
    } else if (loadState === 'error') {
      freeNoteInput.placeholder = '笔记加载失败，请先点击上方“重试”'
    } else {
      freeNoteInput.placeholder = '记录整篇论文的要点、想法或总结…（自动保存）'
    }
  }

  function hasUnsaved() {
    if (pendingCreate) return true
    if (noteState.dirty || noteState.saving || Boolean(noteState.error) || noteState.conflict) return true
    for (const st of annoStates.values()) {
      if (st.dirty || st.saving || Boolean(st.error) || st.conflict) return true
    }
    return false
  }

  // --- Save status summary ---
  function updateSaveBanner() {
    let hasConflict = noteState.conflict
    let hasError = loadState === 'error' || Boolean(pendingCreate) || Boolean(noteState.error)
    let hasSaving = creatingHighlight || noteState.saving
    let hasDirty = noteState.dirty
    for (const st of annoStates.values()) {
      if (st.conflict) hasConflict = true
      if (st.error) hasError = true
      if (st.saving || st.deleting) hasSaving = true
      if (st.dirty) hasDirty = true
    }

    notesRetryBtn.hidden = true
    notesReloadBtn.hidden = true

    if (loadState === 'loading') {
      notesSaveStatus.dataset.state = 'saving'
      notesSaveStatus.textContent = '正在加载笔记与批注…'
    } else if (hasConflict && loadState === 'ready') {
      notesSaveStatus.dataset.state = 'conflict'
      notesSaveStatus.textContent = '内容已在其他窗口更新，请先刷新'
      notesReloadBtn.hidden = false
      notesReloadBtn.disabled = hasSaving
    } else if (hasError) {
      notesSaveStatus.dataset.state = 'error'
      notesSaveStatus.textContent = loadState === 'error'
        ? '加载失败，请重试'
        : (pendingCreate ? '高亮保存失败，请重试' : '保存失败，本地内容已保留')
      notesRetryBtn.hidden = false
    } else if (exitWarnNotice) {
      notesSaveStatus.dataset.state = 'error'
      notesSaveStatus.textContent = exitWarnNotice
      notesRetryBtn.hidden = false
    } else if (hasSaving) {
      notesSaveStatus.dataset.state = 'saving'
      notesSaveStatus.textContent = '正在保存…'
    } else if (hasDirty) {
      notesSaveStatus.dataset.state = 'dirty'
      notesSaveStatus.textContent = '有未保存更改…'
    } else if (lastSavedClock) {
      notesSaveStatus.dataset.state = 'saved'
      notesSaveStatus.textContent = '已保存 ' + lastSavedClock
    } else {
      notesSaveStatus.dataset.state = 'idle'
      notesSaveStatus.textContent = '自动保存已就绪'
    }
  }

  function isFilterActive() {
    return Boolean(normalizeFilterQuery(filterQuery) || normalizeColorFilter(filterColor))
  }

  function resetFilterState() {
    filterQuery = ''
    filterColor = ''
    if (annoSearch) annoSearch.value = ''
    if (annoColorFilter) annoColorFilter.value = ''
  }

  function ensureAnnotationVisible(anno) {
    if (!anno || !isFilterActive()) return false
    if (matchesAnnotationFilter(anno, filterQuery, filterColor)) return false
    resetFilterState()
    return true
  }

  function clearAnnotationFilters({ render = true, focusSearch = false } = {}) {
    const hadAny = Boolean(filterQuery || filterColor || (annoSearch && annoSearch.value) || (annoColorFilter && annoColorFilter.value))
    resetFilterState()
    if (render && hadAny) {
      renderAnnoList()
    } else if (render) {
      updateCountUI(annotations.length, annotations.length)
    }
    if (focusSearch && annoSearch && !annoFilterBar.hidden && !annoSearch.disabled) {
      annoSearch.focus()
    }
  }

  function updateCountUI(matchedCount = annotations.length, totalCount = annotations.length) {
    const n = totalCount
    const active = isFilterActive()
    annoCount.textContent = String(n)
    annoEmpty.hidden = n > 0
    if (annoFilterBar) annoFilterBar.hidden = n === 0
    if (n > 0) {
      notesBadge.textContent = n > 99 ? '99+' : String(n)
      notesBadge.hidden = false
      if (annoFilterCount) {
        if (active) {
          annoFilterCount.textContent = `命中 ${matchedCount} / ${n} 条`
          annoFilterCount.dataset.state = matchedCount === 0 ? 'empty' : 'filtered'
        } else {
          annoFilterCount.textContent = `显示 ${n} / ${n} 条`
          annoFilterCount.dataset.state = 'all'
        }
      }
      if (annoFilterClear) annoFilterClear.hidden = !active
      if (annoFilterEmpty) {
        const showZero = active && matchedCount === 0
        annoFilterEmpty.hidden = !showZero
        if (showZero && annoFilterEmptyText) {
          annoFilterEmptyText.textContent = buildZeroHitMessage(filterQuery, filterColor)
        }
      }
    } else {
      notesBadge.hidden = true
      if (annoFilterCount) {
        annoFilterCount.textContent = ''
        annoFilterCount.removeAttribute('data-state')
      }
      if (annoFilterClear) annoFilterClear.hidden = true
      if (annoFilterEmpty) annoFilterEmpty.hidden = true
    }
  }

  function switchNotesTab(tab) {
    activeTab = tab === 'free' ? 'free' : 'annos'
    const isAnnos = activeTab === 'annos'
    notesTabAnnos.setAttribute('aria-pressed', String(isAnnos))
    notesTabFree.setAttribute('aria-pressed', String(!isAnnos))
    annoListPane.hidden = !isAnnos
    freeNotePane.hidden = isAnnos
  }
  notesTabAnnos.onclick = () => switchNotesTab('annos')
  notesTabFree.onclick = () => {
    pendingEntryLocate = null
    switchNotesTab('free')
  }
  if (annoSearch) {
    annoSearch.addEventListener('compositionstart', () => { searchComposing = true })
    annoSearch.addEventListener('compositionend', () => {
      searchComposing = false
      filterQuery = annoSearch.value
      renderAnnoList()
    })
    annoSearch.addEventListener('input', e => {
      if ((e.isComposing || searchComposing) && annoSearch.value !== '') return
      if (annoSearch.value === '') searchComposing = false
      filterQuery = annoSearch.value
      renderAnnoList()
    })
    annoSearch.addEventListener('blur', () => { searchComposing = false })
    annoSearch.addEventListener('keydown', e => {
      if (e.isComposing || searchComposing || e.keyCode === 229) return
      if (e.key === 'Escape') {
        e.stopPropagation()
        if (annoSearch.value) {
          annoSearch.value = ''
          filterQuery = ''
          renderAnnoList()
        } else {
          annoSearch.blur()
        }
      }
    })
  }
  if (annoColorFilter) {
    annoColorFilter.addEventListener('change', () => {
      filterColor = normalizeColorFilter(annoColorFilter.value)
      renderAnnoList()
    })
  }
  if (annoFilterClear) {
    annoFilterClear.onclick = () => clearAnnotationFilters({ render: true, focusSearch: true })
  }
  if (annoFilterEmptyClear) {
    annoFilterEmptyClear.onclick = () => clearAnnotationFilters({ render: true, focusSearch: true })
  }
  switchNotesTab('annos')
  updateCountUI(0, 0)
  syncEditableLock()
  updateSaveBanner()

  // --- Highlight layer rendering ---
  function renderPageHighlights(pageNumber) {
    if (!viewer || !Number.isInteger(pageNumber) || pageNumber < 1) return
    const pageView = viewer.getPageView(pageNumber - 1)
    const pageEl = pageView?.div
    if (!pageEl) return

    const pageAnnos = annotations.filter(a => a.page === pageNumber)
    let layer = pageEl.querySelector(':scope > .ps-highlight-layer')
    if (!pageAnnos.length) {
      if (layer) layer.remove()
      return
    }
    if (!layer) {
      layer = document.createElement('div')
      layer.className = 'ps-highlight-layer'
      layer.setAttribute('aria-hidden', 'true')
    }
    const textLayer = pageEl.querySelector('.textLayer')
    if (textLayer && textLayer.parentElement === pageEl) {
      if (layer.nextSibling !== textLayer) pageEl.insertBefore(layer, textLayer)
    } else if (!layer.parentElement) {
      pageEl.append(layer)
    }

    layer.textContent = ''
    const frag = document.createDocumentFragment()
    for (const anno of pageAnnos) {
      const color = safeColor(anno.color)
      const isAct = anno.id === activeAnnoId
      for (const r of anno.rects || []) {
        if (!Number.isFinite(r.x) || !Number.isFinite(r.y) || !Number.isFinite(r.w) || !Number.isFinite(r.h)) continue
        const div = document.createElement('div')
        div.className = isAct ? 'ps-hl-rect is-active' : 'ps-hl-rect'
        div.dataset.id = anno.id
        div.dataset.color = color
        div.style.left = (clamp01(r.x) * 100).toFixed(4) + '%'
        div.style.top = (clamp01(r.y) * 100).toFixed(4) + '%'
        div.style.width = (clamp01(r.w) * 100).toFixed(4) + '%'
        div.style.height = (clamp01(r.h) * 100).toFixed(4) + '%'
        frag.append(div)
      }
    }
    layer.append(frag)
  }

  function renderAllLoadedPages() {
    if (!viewer || !doc) return
    for (let p = 1; p <= doc.numPages; p++) {
      const pv = viewer.getPageView(p - 1)
      if (pv?.div) renderPageHighlights(p)
    }
  }

  function flashActiveAnnotation(anno) {
    activeAnnoId = anno.id
    clearTimeout(activeFlashTimer)
    renderPageHighlights(anno.page)
    for (const el of annoList.querySelectorAll('.ps-anno-card')) {
      el.classList.toggle('is-active', el.dataset.id === anno.id)
    }
    activeFlashTimer = setTimeout(() => {
      if (activeAnnoId === anno.id) {
        activeAnnoId = null
        renderPageHighlights(anno.page)
      }
    }, 2200)
  }

  function jumpToAnnotation(anno) {
    if (!anno || !doc || anno.page < 1 || anno.page > doc.numPages) return
    if (ensureAnnotationVisible(anno)) renderAnnoList()
    const targetOffset = Math.max(0, Math.min(1, (anno.anchor_y || 0) - 0.18))
    clearPendingJump()
    const pv = viewer.getPageView(anno.page - 1)
    const alreadyRendered = Boolean(pv && (pv.renderingState === 3 || (pv.div?.querySelector('canvas') && pv.div.clientHeight > 0)))
    if (!alreadyRendered) {
      pendingAnnoJump = { id: anno.id, page: anno.page, offset: targetOffset }
      pendingJumpTimer = setTimeout(clearPendingJump, 1200)
    }
    jumpToPageOffset(anno.page, targetOffset)
    onDismissOverlays()
    flashActiveAnnotation(anno)
    requestAnimationFrame(() => {
      if (alreadyRendered) {
        jumpToPageOffset(anno.page, targetOffset)
        renderPageHighlights(anno.page)
      } else if (pendingAnnoJump && pendingAnnoJump.id === anno.id) {
        jumpToPageOffset(anno.page, targetOffset)
        renderPageHighlights(anno.page)
      }
    })
  }

  function locateAnnotation(id, { jump = false, openPanel = true, focusNote = false } = {}) {
    const anno = annotations.find(a => a.id === id)
    if (!anno) return false
    if (ensureAnnotationVisible(anno)) renderAnnoList()
    if (openPanel) {
      openNotesPanel()
      switchNotesTab('annos')
    }
    if (jump) {
      jumpToAnnotation(anno)
    } else {
      flashActiveAnnotation(anno)
    }
    const card = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(anno.id)}"]`)
    if (card) {
      card.scrollIntoView({ block: 'nearest' })
      if (focusNote) {
        const ta = card.querySelector('.ps-anno-note')
        if (ta) ta.focus()
      }
    }
    return true
  }

  function locateEntryAnnotation(id, alignPage = null) {
    if (!id) return false
    const anno = annotations.find(a => a.id === id)
    if (!anno) return false
    if (ensureAnnotationVisible(anno)) renderAnnoList()
    flashActiveAnnotation(anno)
    const card = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(anno.id)}"]`)
    if (card) {
      card.scrollIntoView({ block: 'nearest' })
      requestAnimationFrame(() => {
        if (card.isConnected) card.scrollIntoView({ block: 'nearest' })
      })
    }
    if (
      typeof alignPageOffset === 'function'
      && Number.isInteger(alignPage)
      && anno.page === alignPage
      && typeof anno.anchor_y === 'number'
      && Number.isFinite(anno.anchor_y)
    ) {
      const targetOffset = Math.max(0, Math.min(1, anno.anchor_y - 0.18))
      alignPageOffset(anno.page, targetOffset)
    }
    return true
  }

  function findAnnotationAtPoint(pageNumber, normX, normY) {
    const tol = 0.002
    let best = null
    let bestArea = Infinity
    for (const anno of annotations) {
      if (anno.page !== pageNumber || !Array.isArray(anno.rects)) continue
      for (const r of anno.rects) {
        if (!Number.isFinite(r.x) || !Number.isFinite(r.y) || !Number.isFinite(r.w) || !Number.isFinite(r.h)) continue
        if (normX >= r.x - tol && normX <= r.x + r.w + tol && normY >= r.y - tol && normY <= r.y + r.h + tol) {
          const area = r.w * r.h
          if (area < bestArea) {
            bestArea = area
            best = anno
          }
        }
      }
    }
    return best
  }

  // --- Annotation card rendering & editing ---
  function updateCardStatusUI(card, st) {
    const statusRow = card.querySelector('.ps-anno-card-status')
    if (!statusRow) return
    statusRow.textContent = ''
    if (st.conflict) {
      statusRow.hidden = false
      statusRow.dataset.state = 'error'
      const msg = document.createElement('span')
      msg.textContent = st.error || '已在其他窗口更新，请先刷新'
      statusRow.append(msg)
    } else if (st.error) {
      statusRow.hidden = false
      statusRow.dataset.state = 'error'
      const msg = document.createElement('span')
      msg.textContent = st.error
      const retry = document.createElement('button')
      retry.type = 'button'
      retry.className = 'ps-anno-card-retry'
      retry.textContent = '重试'
      retry.onclick = () => saveAnnotation(card.dataset.id, { keepalive: false, force: true })
      statusRow.append(msg, retry)
    } else if (st.deleting) {
      statusRow.hidden = false
      statusRow.dataset.state = 'saving'
      statusRow.textContent = '删除中…'
    } else if (st.saving) {
      statusRow.hidden = false
      statusRow.dataset.state = 'saving'
      statusRow.textContent = '保存中…'
    } else {
      statusRow.hidden = true
      statusRow.removeAttribute('data-state')
    }
  }

  function buildAnnoCard(anno) {
    const card = document.createElement('article')
    card.className = anno.id === activeAnnoId ? 'ps-anno-card is-active' : 'ps-anno-card'
    card.dataset.id = anno.id
    card.dataset.page = String(anno.page)
    card.dataset.color = safeColor(anno.color)
    card.dataset.composing = 'false'

    const head = document.createElement('div')
    head.className = 'ps-anno-head'

    const jumpBtn = document.createElement('button')
    jumpBtn.type = 'button'
    jumpBtn.className = 'ps-anno-jump'
    jumpBtn.textContent = `第 ${anno.page} 页 · 回跳`
    jumpBtn.title = `跳转到第 ${anno.page} 页对应原文`
    jumpBtn.onclick = () => {
      const cur = annotations.find(a => a.id === anno.id)
      if (cur) jumpToAnnotation(cur)
    }

    const tools = document.createElement('div')
    tools.className = 'ps-anno-tools'

    const colorGroup = document.createElement('div')
    colorGroup.className = 'ps-anno-colors'
    colorGroup.setAttribute('role', 'group')
    colorGroup.setAttribute('aria-label', '修改高亮颜色')
    for (const c of COLORS) {
      const dot = document.createElement('button')
      dot.type = 'button'
      dot.className = 'ps-dot-btn'
      dot.dataset.color = c.id
      dot.title = c.label
      dot.setAttribute('aria-label', c.label)
      dot.setAttribute('aria-pressed', String(c.id === safeColor(anno.color)))
      dot.onclick = () => changeAnnotationColor(anno.id, c.id)
      colorGroup.append(dot)
    }

    const delBtn = document.createElement('button')
    delBtn.type = 'button'
    delBtn.className = 'ps-anno-delete'
    delBtn.textContent = '删除'
    delBtn.title = '删除此高亮与批注'
    delBtn.setAttribute('aria-label', '删除批注')
    delBtn.onclick = () => removeAnnotation(anno.id)

    tools.append(colorGroup, delBtn)
    head.append(jumpBtn, tools)

    const quoteBtn = document.createElement('button')
    quoteBtn.type = 'button'
    quoteBtn.className = 'ps-anno-quote'
    quoteBtn.textContent = anno.quote
    quoteBtn.title = `点击回跳至第 ${anno.page} 页原文`
    quoteBtn.onclick = () => {
      const cur = annotations.find(a => a.id === anno.id)
      if (cur) jumpToAnnotation(cur)
    }

    const noteArea = document.createElement('textarea')
    noteArea.className = 'ps-anno-note'
    noteArea.placeholder = '输入批注内容…（自动保存）'
    noteArea.setAttribute('aria-label', `第 ${anno.page} 页批注`)
    noteArea.value = anno.note || ''
    let noteComposing = false
    noteArea.addEventListener('compositionstart', () => {
      noteComposing = true
      card.dataset.composing = 'true'
    })
    noteArea.addEventListener('compositionend', () => {
      noteComposing = false
      card.dataset.composing = 'false'
      if (loadState !== 'ready') return
      const target = annotations.find(a => a.id === anno.id)
      if (target) target.note = noteArea.value
      scheduleAnnotationNoteSave(anno.id, noteArea.value)
    })
    noteArea.addEventListener('input', e => {
      if (loadState !== 'ready') return
      const target = annotations.find(a => a.id === anno.id)
      if (target) target.note = noteArea.value
      if (e.isComposing || noteComposing) return
      scheduleAnnotationNoteSave(anno.id, noteArea.value)
    })
    noteArea.addEventListener('blur', () => {
      noteComposing = false
      card.dataset.composing = 'false'
      const st = annoStates.get(anno.id)
      if (st?.dirty) saveAnnotation(anno.id, { keepalive: false })
      if (isFilterActive()) {
        const cur = annotations.find(a => a.id === anno.id)
        if (cur && !matchesAnnotationFilter(cur, filterQuery, filterColor)) {
          renderAnnoList()
        }
      }
    })
    noteArea.addEventListener('keydown', e => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        noteArea.blur()
      }
    })

    const statusRow = document.createElement('div')
    statusRow.className = 'ps-anno-card-status'
    statusRow.hidden = true

    card.append(head, quoteBtn, noteArea, statusRow)
    const st = annoStates.get(anno.id)
    if (st) updateCardStatusUI(card, st)
    return card
  }

  function syncAnnoCard(card, anno, { forceSyncInputs = false } = {}) {
    const color = safeColor(anno.color)
    card.dataset.page = String(anno.page)
    card.dataset.color = color
    card.classList.toggle('is-active', anno.id === activeAnnoId)
    const jumpBtn = card.querySelector('.ps-anno-jump')
    if (jumpBtn) {
      jumpBtn.textContent = `第 ${anno.page} 页 · 回跳`
      jumpBtn.title = `跳转到第 ${anno.page} 页对应原文`
    }
    for (const dot of card.querySelectorAll('.ps-dot-btn')) {
      dot.setAttribute('aria-pressed', String(dot.dataset.color === color))
    }
    const quoteBtn = card.querySelector('.ps-anno-quote')
    if (quoteBtn && quoteBtn.textContent !== anno.quote) {
      quoteBtn.textContent = anno.quote
    }
    const noteArea = card.querySelector('.ps-anno-note')
    if (noteArea) {
      const expected = anno.note || ''
      if ((forceSyncInputs || document.activeElement !== noteArea) && noteArea.value !== expected) {
        noteArea.value = expected
      }
    }
    const st = annoStates.get(anno.id)
    if (st) {
      updateCardStatusUI(card, st)
    } else {
      const statusRow = card.querySelector('.ps-anno-card-status')
      if (statusRow) {
        statusRow.textContent = ''
        statusRow.hidden = true
        statusRow.removeAttribute('data-state')
      }
    }
  }

  function renderAnnoList({ forceSyncInputs = false } = {}) {
    sortAnnotations(annotations)
    const total = annotations.length
    if (total === 0 && (filterQuery || filterColor || (annoSearch && annoSearch.value) || (annoColorFilter && annoColorFilter.value))) {
      resetFilterState()
    }

    const existing = new Map()
    for (const el of Array.from(annoList.children)) {
      if (el.classList?.contains('ps-anno-card') && el.dataset.id) {
        existing.set(el.dataset.id, el)
      }
    }

    const active = isFilterActive()
    const visibleAnnos = active
      ? annotations.filter(a => matchesAnnotationFilter(a, filterQuery, filterColor))
      : annotations

    const visibleIds = new Set(visibleAnnos.map(a => a.id))
    for (const [id, el] of existing.entries()) {
      if (!visibleIds.has(id)) el.remove()
    }

    let cursor = annoList.firstElementChild
    for (const anno of visibleAnnos) {
      let card = existing.get(anno.id)
      if (card) {
        syncAnnoCard(card, anno, { forceSyncInputs })
      } else {
        card = buildAnnoCard(anno)
      }
      if (card === cursor) {
        cursor = cursor.nextElementSibling
      } else {
        annoList.insertBefore(card, cursor)
      }
    }

    updateCountUI(visibleAnnos.length, total)
  }

  function updateCardColorDOM(id, color) {
    const card = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(id)}"]`)
    if (!card) return
    card.dataset.color = color
    for (const btn of card.querySelectorAll('.ps-dot-btn')) {
      btn.setAttribute('aria-pressed', String(btn.dataset.color === color))
    }
  }

  function scheduleAnnotationNoteSave(id, text, delay = 600) {
    if (loadState !== 'ready') return
    const st = getAnnoState(id)
    if (st.deleting) return
    exitWarnNotice = ''
    st.pendingNote = text
    st.dirty = true
    st.error = ''
    clearTimeout(st.timer)
    st.timer = setTimeout(() => saveAnnotation(id, { keepalive: false }), delay)
    updateSaveBanner()
  }

  function changeAnnotationColor(id, color) {
    if (loadState !== 'ready') return
    const valid = safeColor(color)
    const anno = annotations.find(a => a.id === id)
    if (!anno || anno.color === valid) return
    const st = getAnnoState(id)
    if (st.deleting || st.conflict) return
    exitWarnNotice = ''
    activeColor = valid
    localStorage.setItem('paper-hl-color', valid)
    anno.color = valid
    updateCardColorDOM(id, valid)
    renderPageHighlights(anno.page)
    st.pendingColor = valid
    st.dirty = true
    st.error = ''
    clearTimeout(st.timer)
    st.timer = null
    updateSaveBanner()
    saveAnnotation(id, { keepalive: false })
    if (isFilterActive()) {
      renderAnnoList()
    }
  }

  function saveAnnotation(id, { keepalive = false, force = false, budget = null } = {}) {
    if (loadState !== 'ready' || !token) return { ok: true, skipped: true }
    const anno = annotations.find(a => a.id === id)
    const st = annoStates.get(id)
    if (!anno || !st || st.deleting) return { ok: true, skipped: true }
    clearTimeout(st.timer)
    st.timer = null
    if (st.conflict) return { ok: false, unsafe: true }
    if (!force && !st.dirty) return { ok: true, skipped: true }

    const sentColor = st.pendingColor !== null ? st.pendingColor : anno.color
    const sentNote = st.pendingNote !== null ? st.pendingNote : (anno.note || '')
    const body = JSON.stringify({ color: sentColor, note: sentNote, version: anno.version })
    const bytes = utf8ByteLength(body)

    if (st.saving) {
      if (st.inFlightBody === body) {
        if (!keepalive || st.inFlightKeepalive) {
          return { ok: true, promise: st.inFlightPromise, deduped: true }
        }
        return { ok: false, unsafe: true, promise: st.inFlightPromise }
      }
      st.queued = true
      return { ok: !keepalive, unsafe: keepalive, promise: st.inFlightPromise }
    }

    const remaining = budget ? budget.remaining : KEEPALIVE_MAX_BYTES
    const useKeepalive = bytes <= KEEPALIVE_MAX_BYTES && bytes <= remaining
    if (useKeepalive && budget) budget.remaining -= bytes
    const unsafe = keepalive && !useKeepalive

    st.saving = true
    st.queued = false
    st.error = ''
    st.conflict = false
    st.inFlightBody = body
    st.inFlightKeepalive = useKeepalive
    const cardEl = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(id)}"]`)
    if (cardEl) updateCardStatusUI(cardEl, st)
    updateSaveBanner()

    const promise = fetch(`/annotations/${key}/${id}`, {
      method: 'POST',
      headers: { 'X-Key': token, 'Content-Type': 'application/json' },
      body,
      keepalive: useKeepalive,
    }).then(async res => {
      if (res.status === 409) {
        st.conflict = true
        st.error = '批注已在其他窗口更新，请先刷新'
        st.dirty = true
        return false
      }
      if (!res.ok) {
        const msg = await res.json().catch(() => '保存失败')
        throw new Error(typeof msg === 'string' ? msg : (msg?.error || '保存失败'))
      }
      const updated = await res.json()
      const current = annotations.find(a => a.id === id)
      if (current) {
        current.version = updated.version
        current.updated_at = updated.updated_at
      }
      const colorChanged = st.pendingColor !== null && st.pendingColor !== sentColor
      const noteChanged = st.pendingNote !== null && st.pendingNote !== sentNote
      if (!colorChanged) st.pendingColor = null
      if (!noteChanged) st.pendingNote = null
      st.dirty = colorChanged || noteChanged
      st.error = ''
      st.conflict = false
      exitWarnNotice = ''
      lastSavedClock = formatClock()
      if (st.dirty) st.queued = true
      return true
    }).catch(err => {
      st.dirty = true
      st.error = err?.message || '批注保存失败'
      return false
    }).finally(() => {
      st.saving = false
      st.inFlightBody = null
      st.inFlightKeepalive = false
      st.inFlightPromise = null
      const card = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(id)}"]`)
      if (card) updateCardStatusUI(card, st)
      updateSaveBanner()
      if (st.queued && !st.conflict && !st.error && !st.deleting) {
        st.queued = false
        saveAnnotation(id, { keepalive: false })
      } else if (!st.dirty && !st.conflict && !st.error && !st.deleting && isFilterActive()) {
        const cur = annotations.find(a => a.id === id)
        const isComposingNow = card?.dataset?.composing === 'true'
        if (cur && !isComposingNow) {
          const shouldShow = matchesAnnotationFilter(cur, filterQuery, filterColor)
          if (Boolean(card) !== shouldShow) {
            renderAnnoList()
          }
        }
      }
    })

    st.inFlightPromise = promise
    return { ok: !unsafe, unsafe, promise }
  }

  async function awaitAnnotationSettled(id) {
    const st = annoStates.get(id)
    if (!st) return true
    clearTimeout(st.timer)
    st.timer = null
    let guard = 0
    while (guard++ < 8) {
      if (st.conflict || st.error) return false
      if (st.saving && st.inFlightPromise) {
        await st.inFlightPromise
        continue
      }
      if (st.dirty) {
        const res = saveAnnotation(id, { keepalive: false, force: true })
        if (res.promise) await res.promise
        continue
      }
      return true
    }
    return !st.dirty && !st.saving && !st.conflict && !st.error
  }

  async function removeAnnotation(id) {
    if (loadState !== 'ready' || !token) return
    const idx = annotations.findIndex(a => a.id === id)
    if (idx < 0) return
    const st = getAnnoState(id)
    if (st.deleting) return
    if (st.conflict) {
      updateSaveBanner()
      return
    }
    if (!window.confirm('确定删除这条高亮与批注吗？')) return

    // Flush & await any pending or in-flight save on this annotation before deleting
    if (noteState.dirty && !noteState.saving && !noteState.conflict) {
      saveFreeNote({ keepalive: false })
    }
    const settled = await awaitAnnotationSettled(id)
    if (!settled) {
      const card = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(id)}"]`)
      if (card) updateCardStatusUI(card, st)
      updateSaveBanner()
      return
    }

    const latest = annotations.find(a => a.id === id)
    if (!latest) return
    st.deleting = true
    st.error = ''
    const cardBefore = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(id)}"]`)
    if (cardBefore) updateCardStatusUI(cardBefore, st)
    updateSaveBanner()

    try {
      const res = await fetch(`/annotations/${key}/${id}/delete`, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ version: latest.version }),
      })
      if (res.status === 409) {
        st.conflict = true
        st.error = '批注已在其他窗口更新，未删除，请先刷新'
        return
      }
      if (!res.ok && res.status !== 404) {
        const msg = await res.json().catch(() => '删除失败')
        throw new Error(typeof msg === 'string' ? msg : (msg?.error || '删除失败'))
      }
      annotations = annotations.filter(a => a.id !== id)
      annoStates.delete(id)
      renderPageHighlights(latest.page)
      renderAnnoList()
      lastSavedClock = formatClock()
      updateSaveBanner()
    } catch (err) {
      st.error = err?.message || '删除失败，请重试'
    } finally {
      if (annoStates.has(id)) {
        st.deleting = false
        const card = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(id)}"]`)
        if (card) updateCardStatusUI(card, st)
        updateSaveBanner()
      }
    }
  }

  async function submitCreateHighlight(payload, openEditor = false) {
    if (loadState !== 'ready' || !token || creatingHighlight) return
    creatingHighlight = true
    pendingCreate = null
    selRetryBtn.hidden = true
    for (const btn of selColorBtns) btn.disabled = true
    selAnnotateBtn.disabled = true
    if (!selToolbar.hidden) {
      selCrossPageHint.hidden = true
      showToolbarFeedback('正在保存…')
    }
    updateSaveBanner()
    try {
      const res = await fetch(`/annotations/${key}`, {
        method: 'POST',
        headers: { 'X-Key': token, 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      if (!res.ok) {
        const msg = await res.json().catch(() => '创建高亮失败')
        throw new Error(typeof msg === 'string' ? msg : (msg?.error || '创建高亮失败'))
      }
      const created = await res.json()
      annotations.push(created)
      ensureAnnotationVisible(created)
      renderAnnoList()
      renderPageHighlights(created.page)
      lastSavedClock = formatClock()
      exitWarnNotice = ''
      hideSelectionToolbar(true)
      if (openEditor) {
        openNotesPanel()
        switchNotesTab('annos')
        const card = annoList.querySelector(`.ps-anno-card[data-id="${CSS.escape(created.id)}"]`)
        if (card) {
          card.scrollIntoView({ block: 'nearest' })
          const ta = card.querySelector('.ps-anno-note')
          if (ta) ta.focus()
        }
        flashActiveAnnotation(created)
      }
    } catch (err) {
      pendingCreate = { payload, openEditor }
      // Keep toolbar & selection visible so user sees a clear failure prompt and can retry directly
      if (currentSelection) {
        selToolbar.hidden = false
        selCrossPageHint.hidden = false
        selCrossPageHint.textContent = (err?.message || '高亮保存失败') + '，请点击重试'
        selRetryBtn.hidden = false
        for (const btn of selColorBtns) btn.disabled = false
        selAnnotateBtn.disabled = false
      }
    } finally {
      creatingHighlight = false
      updateSaveBanner()
    }
  }

  async function createHighlight(color, openEditor = false) {
    if (loadState !== 'ready' || !currentSelection || creatingHighlight || !token) return
    if (currentSelection.crossPage || currentSelection.tooLong || currentSelection.tooManyRects) return
    const chosen = safeColor(color || activeColor)
    activeColor = chosen
    localStorage.setItem('paper-hl-color', chosen)

    const payload = {
      page: currentSelection.page,
      color: chosen,
      quote: currentSelection.text,
      note: '',
      rects: currentSelection.rects,
    }
    await submitCreateHighlight(payload, openEditor)
  }

  // --- Freeform note auto-save ---
  function updateFreeNoteHint() {
    freeNoteHint.hidden = false
    if (noteState.fromNotesMd) {
      freeNoteHint.textContent = '已载入原有 notes.md 内容。此处的编辑会独立保存在本机，不会覆盖原文件。'
    } else {
      freeNoteHint.textContent = '整篇笔记独立保存在本机，不会改动原 PDF 或覆盖原有 notes.md 文件。'
    }
  }

  function scheduleFreeNoteSave(delay = 600) {
    if (loadState !== 'ready') return
    exitWarnNotice = ''
    const cur = freeNoteInput.value
    noteState.dirty = cur !== noteState.savedContent || Boolean(noteState.error)
    noteState.error = ''
    clearTimeout(noteState.timer)
    if (noteState.dirty && !noteState.conflict) {
      noteState.timer = setTimeout(() => saveFreeNote({ keepalive: false }), delay)
    }
    updateSaveBanner()
  }

  function saveFreeNote({ keepalive = false, force = false, budget = null } = {}) {
    if (loadState !== 'ready' || !token) return { ok: true, skipped: true }
    clearTimeout(noteState.timer)
    noteState.timer = null
    if (noteState.conflict) return { ok: false, unsafe: true }
    const content = freeNoteInput.value
    if (!force && !noteState.dirty && content === noteState.savedContent) {
      return { ok: true, skipped: true }
    }

    const body = JSON.stringify({ content, version: noteState.version })
    const bytes = utf8ByteLength(body)

    if (noteState.saving) {
      if (noteState.inFlightBody === body) {
        if (!keepalive || noteState.inFlightKeepalive) {
          return { ok: true, promise: noteState.inFlightPromise, deduped: true }
        }
        return { ok: false, unsafe: true, promise: noteState.inFlightPromise }
      }
      noteState.queued = true
      return { ok: !keepalive, unsafe: keepalive, promise: noteState.inFlightPromise }
    }

    const remaining = budget ? budget.remaining : KEEPALIVE_MAX_BYTES
    const useKeepalive = bytes <= KEEPALIVE_MAX_BYTES && bytes <= remaining
    if (useKeepalive && budget) budget.remaining -= bytes
    const unsafe = keepalive && !useKeepalive

    noteState.saving = true
    noteState.queued = false
    noteState.error = ''
    noteState.conflict = false
    noteState.inFlightBody = body
    noteState.inFlightKeepalive = useKeepalive
    updateSaveBanner()

    const promise = fetch(`/notes/${key}`, {
      method: 'POST',
      headers: { 'X-Key': token, 'Content-Type': 'application/json' },
      body,
      keepalive: useKeepalive,
    }).then(async res => {
      if (res.status === 409) {
        noteState.conflict = true
        noteState.error = '笔记已在其他窗口更新'
        noteState.dirty = true
        return false
      }
      if (!res.ok) {
        const msg = await res.json().catch(() => '笔记保存失败')
        throw new Error(typeof msg === 'string' ? msg : (msg?.error || '笔记保存失败'))
      }
      const saved = await res.json()
      noteState.version = saved.version
      noteState.savedContent = content
      noteState.fromNotesMd = false
      noteState.error = ''
      noteState.conflict = false
      noteState.dirty = freeNoteInput.value !== content
      exitWarnNotice = ''
      lastSavedClock = formatClock()
      updateFreeNoteHint()
      if (noteState.dirty) noteState.queued = true
      return true
    }).catch(err => {
      noteState.dirty = true
      noteState.error = err?.message || '笔记保存失败'
      return false
    }).finally(() => {
      noteState.saving = false
      noteState.inFlightBody = null
      noteState.inFlightKeepalive = false
      noteState.inFlightPromise = null
      updateSaveBanner()
      if (noteState.queued && !noteState.conflict && !noteState.error) {
        noteState.queued = false
        saveFreeNote({ keepalive: false })
      }
    })

    noteState.inFlightPromise = promise
    return { ok: !unsafe, unsafe, promise }
  }

  freeNoteInput.addEventListener('compositionstart', () => { noteState.composing = true })
  freeNoteInput.addEventListener('compositionend', () => {
    noteState.composing = false
    scheduleFreeNoteSave(600)
  })
  freeNoteInput.addEventListener('input', e => {
    if (e.isComposing || noteState.composing) return
    scheduleFreeNoteSave(600)
  })
  freeNoteInput.addEventListener('blur', () => {
    if (noteState.dirty) saveFreeNote({ keepalive: false })
  })
  freeNoteInput.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      e.stopPropagation()
      freeNoteInput.blur()
    }
  })

  function flushAll(keepalive = false, force = false) {
    if (loadState !== 'ready') return { safe: !hasUnsaved() }
    const budget = keepalive ? { remaining: KEEPALIVE_MAX_BYTES } : null
    let safe = !pendingCreate && !creatingHighlight
    if (noteState.conflict || noteState.error) safe = false
    if (noteState.dirty || noteState.saving || (force && noteState.error)) {
      const r = saveFreeNote({ keepalive, force, budget })
      if (r.unsafe) safe = false
    }
    for (const [id, st] of annoStates.entries()) {
      if (st.conflict || st.error || st.deleting) safe = false
      if (st.dirty || st.saving || (force && st.error)) {
        const r = saveAnnotation(id, { keepalive, force, budget })
        if (r.unsafe) safe = false
      }
    }
    if (keepalive && !safe) {
      exitWarnNotice = '有内容尚未安全保存，请等待保存完成后再离开'
      updateSaveBanner()
    }
    return { safe }
  }

  notesRetryBtn.onclick = () => {
    if (loadState === 'error') {
      loadData(true)
      return
    }
    exitWarnNotice = ''
    if (pendingCreate) {
      const { payload, openEditor } = pendingCreate
      submitCreateHighlight(payload, openEditor)
    }
    flushAll(false, true)
  }

  notesReloadBtn.onclick = () => {
    if (hasUnsaved() && !window.confirm('当前有未保存的笔记或批注，刷新将放弃本地未保存修改，确定继续吗？')) {
      return
    }
    clearTimeout(noteState.timer)
    noteState.timer = null
    for (const st of annoStates.values()) {
      clearTimeout(st.timer)
      st.timer = null
    }
    pendingCreate = null
    exitWarnNotice = ''
    loadData(true)
  }

  // --- Initial load / reload ---
  async function loadData(forceOverwrite = false) {
    const mySeq = ++loadSeq
    loadState = 'loading'
    syncEditableLock()
    updateSaveBanner()
    try {
      const res = await fetch(`/annotations/${key}`, {
        headers: token ? { 'X-Key': token } : {},
      })
      if (!res.ok) throw new Error('加载笔记与批注失败')
      const data = await res.json()
      if (mySeq !== loadSeq) return
      annotations = Array.isArray(data.annotations) ? data.annotations : []
      if (forceOverwrite) {
        annoStates.clear()
      }
      if (data.note && (forceOverwrite || (!noteState.dirty && !noteState.saving))) {
        noteState.version = Number.isInteger(data.note.version) ? data.note.version : 0
        noteState.savedContent = typeof data.note.content === 'string' ? data.note.content : ''
        noteState.fromNotesMd = Boolean(data.note.from_notes_md)
        noteState.dirty = false
        noteState.error = ''
        noteState.conflict = false
        freeNoteInput.value = noteState.savedContent
      }
      loadState = 'ready'
      syncEditableLock()
      updateFreeNoteHint()
      renderAnnoList({ forceSyncInputs: forceOverwrite })
      renderAllLoadedPages()
      updateSaveBanner()
      if (pendingEntryLocate) {
        const pending = pendingEntryLocate
        pendingEntryLocate = null
        if (isNotesOpen() && activeTab === 'annos') {
          locateEntryAnnotation(pending.id, pending.alignPage)
        }
      }
    } catch {
      if (mySeq !== loadSeq) return
      if (loadState !== 'ready' || forceOverwrite) {
        loadState = 'error'
        syncEditableLock()
      }
      updateSaveBanner()
    }
  }

  // --- Text selection & floating toolbar ---
  function extractSelectionInfo() {
    const sel = window.getSelection()
    if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null
    const range = sel.getRangeAt(0)
    const startEl = range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement
    const endEl = range.endContainer.nodeType === 1 ? range.endContainer : range.endContainer.parentElement
    if (!startEl || !endEl || !viewerEl.contains(startEl) || !viewerEl.contains(endEl)) return null

    const startLayer = startEl.closest('.textLayer')
    const endLayer = endEl.closest('.textLayer')
    const startPageEl = startEl.closest('.page[data-page-number]')
    const endPageEl = endEl.closest('.page[data-page-number]')
    if (!startPageEl || !endPageEl || (!startLayer && !endLayer)) return null

    const text = sel.toString().replace(/\r\n/g, '\n').trim()
    if (!text) return null

    const startPage = Number(startPageEl.dataset.pageNumber)
    const endPage = Number(endPageEl.dataset.pageNumber)
    if (!Number.isInteger(startPage) || !Number.isInteger(endPage)) return null

    const rangeRect = range.getBoundingClientRect()
    if (!rangeRect || (rangeRect.width === 0 && rangeRect.height === 0)) return null

    if (startPage !== endPage) {
      return {
        crossPage: true,
        tooLong: text.length > MAX_QUOTE_LEN,
        tooManyRects: false,
        page: Math.min(startPage, endPage),
        endPage: Math.max(startPage, endPage),
        text,
        rects: [],
        anchorRect: rangeRect,
        context: { before: '', after: '', hasContext: false, reason: 'cross-page' },
      }
    }

    const pageEl = startPageEl
    const textLayer = pageEl.querySelector('.textLayer')
    const pageRect = pageEl.getBoundingClientRect()
    if (!textLayer || pageRect.width <= 0 || pageRect.height <= 0) return null

    const clientRects = collectTextRangeRects(range, textLayer)
    const normalized = mergeNormalizedRects(
      clientRects.map(cr => ({
        x: (cr.left - pageRect.left) / pageRect.width,
        y: (cr.top - pageRect.top) / pageRect.height,
        w: cr.width / pageRect.width,
        h: cr.height / pageRect.height,
      })),
    )
    if (!normalized.length) return null

    const tooManyRects = normalized.length > MAX_RECTS
    const context = extractPageContext(range, textLayer, text)
    return {
      crossPage: false,
      tooLong: text.length > MAX_QUOTE_LEN,
      tooManyRects,
      page: startPage,
      text,
      rects: tooManyRects ? [] : normalized,
      anchorRect: rangeRect,
      context,
    }
  }

  function positionSelectionToolbar(anchorRect) {
    const sRect = surface.getBoundingClientRect()
    selToolbar.hidden = false
    const tbW = selToolbar.offsetWidth
    const tbH = selToolbar.offsetHeight
    const pad = 6
    const centerX = anchorRect.left - sRect.left + anchorRect.width / 2
    let left = Math.round(centerX - tbW / 2)
    left = Math.max(pad, Math.min(left, Math.max(pad, sRect.width - tbW - pad)))

    let top = Math.round(anchorRect.top - sRect.top - tbH - 10)
    if (top < pad) {
      top = Math.round(anchorRect.bottom - sRect.top + 10)
    }
    top = Math.max(pad, Math.min(top, Math.max(pad, sRect.height - tbH - pad)))

    selToolbar.style.left = left + 'px'
    selToolbar.style.top = top + 'px'
  }

  function showSelectionToolbar(info) {
    if (translateAbort) {
      closeTranslate()
    }
    currentSelection = info
    pendingCreate = null
    selRetryBtn.hidden = true
    selFeedback.hidden = true
    selFeedback.textContent = ''
    selToolbar.dataset.crossPage = String(info.crossPage)

    const highlightDisabled = info.crossPage || info.tooLong || info.tooManyRects || loadState !== 'ready'
    let hint = ''
    if (info.crossPage) {
      hint = `选区跨越第 ${info.page}–${info.endPage} 页，请按页分别高亮或批注（仍可完整复制）`
    } else if (info.tooLong) {
      hint = `已选 ${info.text.length} 字，超过单条高亮 ${MAX_QUOTE_LEN} 字上限，请分段高亮（仍可完整复制）`
    } else if (info.tooManyRects) {
      hint = '选中区域过大，请分段高亮或批注（仍可完整复制）'
    } else if (loadState === 'loading') {
      hint = '正在加载笔记，稍后可创建高亮（现在可先复制）'
    } else if (loadState === 'error') {
      hint = '笔记加载失败，请先在笔记面板重试加载（现在可先复制）'
    }

    selCrossPageHint.hidden = !hint
    selCrossPageHint.textContent = hint
    for (const btn of selColorBtns) {
      btn.disabled = highlightDisabled
    }
    selAnnotateBtn.disabled = highlightDisabled
    positionSelectionToolbar(info.anchorRect)
  }

  function hideSelectionToolbar(clearBrowserSelection = false) {
    selToolbar.hidden = true
    selRetryBtn.hidden = true
    currentSelection = null
    clearTimeout(feedbackTimer)
    selFeedback.hidden = true
    if (clearBrowserSelection) {
      try {
        window.getSelection()?.removeAllRanges()
      } catch {
        // ignore
      }
    }
  }

  function showToolbarFeedback(text) {
    clearTimeout(feedbackTimer)
    selFeedback.textContent = text
    selFeedback.hidden = false
    feedbackTimer = setTimeout(() => {
      selFeedback.hidden = true
    }, 1800)
  }

  function refreshSelectionToolbar() {
    if (creatingHighlight) return
    const info = extractSelectionInfo()
    if (!info) {
      if (!pendingCreate) hideSelectionToolbar(false)
      return
    }
    showSelectionToolbar(info)
  }

  selToolbar.addEventListener('mousedown', e => {
    e.preventDefault()
  })

  for (const btn of selColorBtns) {
    btn.onclick = () => createHighlight(btn.dataset.color, false)
  }
  selAnnotateBtn.onclick = () => createHighlight(activeColor, true)
  selRetryBtn.onclick = () => {
    if (pendingCreate) {
      const { payload, openEditor } = pendingCreate
      submitCreateHighlight(payload, openEditor)
    }
  }
  selCopyBtn.onclick = () => {
    if (!currentSelection?.text) return
    copyText(currentSelection.text)
      .then(() => showToolbarFeedback('已复制'))
      .catch(() => showToolbarFeedback('复制失败'))
  }

  // --- Local offline translation popover ---
  let translateSeq = 0
  let translateAbort = null
  let activeTranslateSnap = null
  let translateMode = loadSavedTranslateMode()
  let lastTranslatedSource = ''
  let lastTranslatedResult = ''
  let copySourceTimer = null
  let copyResultTimer = null

  function syncTranslateModeUI() {
    const isContext = translateMode === 'context'
    trPopover.dataset.mode = translateMode
    if (trModeContextBtn) trModeContextBtn.setAttribute('aria-pressed', String(isContext))
    if (trModeFastBtn) trModeFastBtn.setAttribute('aria-pressed', String(!isContext))
  }
  syncTranslateModeUI()

  function setTranslateMode(mode, { rerun = false } = {}) {
    const next = normalizeTranslateMode(mode)
    const changed = next !== translateMode
    translateMode = next
    try {
      localStorage.setItem(TRANSLATE_MODE_KEY, next)
    } catch {
      // ignore storage errors
    }
    syncTranslateModeUI()
    if (rerun && activeTranslateSnap && !trPopover.hidden && (changed || trStatus.dataset.state === 'error')) {
      runTranslate(activeTranslateSnap, next, { resetContextOpen: false })
    }
  }

  function resetTranslateCopyButtons() {
    clearTimeout(copySourceTimer)
    clearTimeout(copyResultTimer)
    copySourceTimer = null
    copyResultTimer = null
    trCopyBtn.textContent = '复制原文'
    trCopyResultBtn.textContent = '复制译文'
  }

  function scrollContextToFocus() {
    if (!trContext || !trContext.open || !trContextBody) return
    const focusEl = trContextBody.querySelector('.ps-tr-ctx-focus')
    if (!focusEl) return
    const bodyRect = trContextBody.getBoundingClientRect()
    const focusRect = focusEl.getBoundingClientRect()
    if (!bodyRect.height || !focusRect.height) return
    const relativeTop = focusRect.top - bodyRect.top + trContextBody.scrollTop
    const targetTop = relativeTop - Math.max(8, (trContextBody.clientHeight - focusRect.height) / 2)
    const maxScroll = Math.max(0, trContextBody.scrollHeight - trContextBody.clientHeight)
    trContextBody.scrollTop = Math.max(0, Math.min(maxScroll, Math.round(targetTop)))
  }

  function resetTranslateScroll() {
    trSource.scrollTop = 0
    trResult.scrollTop = 0
    if (trBody) trBody.scrollTop = 0
    if (trContext?.open) scrollContextToFocus()
    else if (trContextBody) trContextBody.scrollTop = 0
  }

  function clearTranslateContext() {
    if (trContextBody) trContextBody.textContent = ''
    if (trContextHint) trContextHint.textContent = ''
    if (trContext) {
      trContext.open = false
      trContext.hidden = true
      trContext.removeAttribute('data-has-context')
    }
  }

  function renderTranslateContext(snap, isContextMode, resetOpen = false) {
    if (!trContext || !trContextBody || !trContextHint) return
    if (!isContextMode) {
      clearTranslateContext()
      return
    }
    const ctx = snap?.context || { before: '', after: '', hasContext: false, reason: 'unlocated' }
    const before = typeof ctx.before === 'string' ? ctx.before : ''
    const after = typeof ctx.after === 'string' ? ctx.after : ''
    const hasCtx = Boolean(ctx.hasContext && (before || after))
    trContext.hidden = false
    trContext.dataset.hasContext = String(hasCtx)
    if (resetOpen) trContext.open = false
    trContextBody.textContent = ''

    const frag = document.createDocumentFragment()
    if (hasCtx) {
      trContextHint.textContent = '同页上下文'
      if (before) {
        const beforeEl = document.createElement('span')
        beforeEl.className = 'ps-tr-ctx-before'
        beforeEl.textContent = before
        frag.append(beforeEl)
      }
      const focusEl = document.createElement('mark')
      focusEl.className = 'ps-tr-ctx-focus'
      focusEl.textContent = snap.text
      frag.append(focusEl)
      if (after) {
        const afterEl = document.createElement('span')
        afterEl.className = 'ps-tr-ctx-after'
        afterEl.textContent = after
        frag.append(afterEl)
      }
    } else {
      const isCrossPage = ctx.reason === 'cross-page' || snap.crossPage
      trContextHint.textContent = isCrossPage ? '仅选区（跨页）' : '仅选区（无上下文）'
      const noteEl = document.createElement('div')
      noteEl.className = 'ps-tr-ctx-empty'
      noteEl.textContent = isCrossPage
        ? '跨页选区无法提取同页上下文，当前仅使用选中文字。'
        : '未提取到同页相邻上下文，当前仅使用选中文字。'
      const focusEl = document.createElement('mark')
      focusEl.className = 'ps-tr-ctx-focus'
      focusEl.textContent = snap.text
      frag.append(noteEl, focusEl)
    }
    trContextBody.append(frag)
    if (trContext.open) {
      scrollContextToFocus()
      requestAnimationFrame(scrollContextToFocus)
    }
  }

  function clearTranslateTerms() {
    if (trTermsList) trTermsList.textContent = ''
    if (trTerms) trTerms.hidden = true
  }

  function renderTranslateTerms(terms, sourceText, resultText) {
    clearTranslateTerms()
    if (!trTerms || !trTermsList) return
    const cleaned = normalizeTerms(terms)
    if (!shouldShowTerms(cleaned, sourceText, resultText)) return
    const frag = document.createDocumentFragment()
    for (const item of cleaned) {
      const li = document.createElement('li')
      li.className = 'ps-tr-term-item'
      const src = document.createElement('span')
      src.className = 'ps-tr-term-src'
      src.textContent = item.source
      const sep = document.createElement('span')
      sep.className = 'ps-tr-term-sep'
      sep.textContent = '→'
      const tgt = document.createElement('span')
      tgt.className = 'ps-tr-term-tgt'
      tgt.textContent = item.target
      li.append(src, sep, tgt)
      frag.append(li)
    }
    trTermsList.append(frag)
    trTerms.hidden = false
  }

  function cancelActiveTranslate() {
    translateSeq++
    if (translateAbort) {
      const ac = translateAbort
      translateAbort = null
      try {
        ac.abort()
      } catch {
        // ignore
      }
    }
  }

  function closeTranslate() {
    cancelActiveTranslate()
    activeTranslateSnap = null
    lastTranslatedSource = ''
    lastTranslatedResult = ''
    clearTranslateTerms()
    clearTranslateContext()
    if (trSwitchFastBtn) trSwitchFastBtn.hidden = true
    if (trAddTermBtn) trAddTermBtn.hidden = true
    resetTranslateCopyButtons()
    resetTranslateScroll()
    trPopover.hidden = true
  }

  async function runTranslate(snap, mode = translateMode, { resetContextOpen = false } = {}) {
    if (!snap?.text) return
    const activeMode = normalizeTranslateMode(mode)
    const isContextMode = activeMode === 'context'
    translateMode = activeMode
    syncTranslateModeUI()

    cancelActiveTranslate()
    const mySeq = ++translateSeq
    const ac = new AbortController()
    translateAbort = ac
    activeTranslateSnap = snap
    lastTranslatedSource = snap.text
    lastTranslatedResult = ''
    clearTranslateTerms()
    resetTranslateCopyButtons()

    const pageLabel = snap.crossPage && snap.endPage
      ? `第 ${snap.page}–${snap.endPage} 页`
      : `第 ${snap.page} 页`
    trMeta.textContent = `${pageLabel} · ${codePointLength(snap.text)} 字`
    trSource.textContent = snap.text
    trPopover.dataset.paperKey = key
    trPopover.dataset.page = String(snap.page)
    const hasRegisteredExt = typeof readerApi.translation.provider === 'function'
    renderTranslateContext(snap, isContextMode && !hasRegisteredExt, resetContextOpen)

    trStatus.dataset.state = 'loading'
    trStatus.textContent = isContextMode ? '语境翻译中…' : '快速直译中…'
    trStatus.title = ''
    trResult.dataset.state = 'loading'
    trResult.textContent = isContextMode ? '正在结合上下文翻译，请稍候…' : '正在翻译，请稍候…'
    trRetryBtn.hidden = true
    if (trSwitchFastBtn) trSwitchFastBtn.hidden = true
    if (trAddTermBtn) trAddTermBtn.hidden = true
    trCopyBtn.disabled = false
    trCopyResultBtn.disabled = true
    trPopover.hidden = false
    resetTranslateScroll()

    const ctxBefore = isContextMode && typeof snap.context?.before === 'string' ? snap.context.before : ''
    const ctxAfter = isContextMode && typeof snap.context?.after === 'string' ? snap.context.after : ''

    try {
      const out = await readerApi.translation.translate({
        paperKey: key,
        page: snap.page,
        text: snap.text,
        rects: snap.rects,
        source: 'selection',
      }, {
        signal: ac.signal,
        mode: activeMode,
        before: ctxBefore,
        after: ctxAfter,
      })
      if (mySeq !== translateSeq || trPopover.hidden) return
      if (!out || out.status === 'aborted') return
      if (out.isExtension) clearTranslateContext()
      if (out.status === 'ok') {
        lastTranslatedResult = out.text
        trStatus.dataset.state = 'ok'
        const statusLabel = out.isExtension
          ? (out.provider || '本地翻译')
          : (out.provider || (isContextMode ? DEFAULT_CONTEXT_PROVIDER : '本机离线'))
        trStatus.textContent = statusLabel
        trStatus.title = statusLabel
        trResult.dataset.state = 'ok'
        trResult.textContent = out.text
        renderTranslateTerms(out.terms, snap.text, out.text)
        trRetryBtn.hidden = true
        if (trSwitchFastBtn) trSwitchFastBtn.hidden = true
        if (trAddTermBtn) {
          const cleanSrc = snap.text.trim()
          const canAdd = typeof onQuickAddTerm === 'function'
            && cleanSrc.length > 0 && cleanSrc.length <= 120
            && /[A-Za-z]/.test(cleanSrc) && !cleanSrc.includes('=') && !/[\r\n]/.test(cleanSrc)
          trAddTermBtn.hidden = !canAdd
        }
        trCopyResultBtn.disabled = !out.text
      } else if (out.status === 'too-long') {
        lastTranslatedResult = ''
        clearTranslateTerms()
        trStatus.dataset.state = 'too-long'
        trStatus.textContent = '超出字数上限'
        trStatus.title = ''
        trResult.dataset.state = 'too-long'
        trResult.textContent = out.message
        trRetryBtn.hidden = true
        if (trSwitchFastBtn) trSwitchFastBtn.hidden = true
        trCopyResultBtn.disabled = true
      } else if (out.status === 'unconfigured') {
        lastTranslatedResult = ''
        clearTranslateTerms()
        trStatus.dataset.state = 'unconfigured'
        trStatus.textContent = '翻译待接入'
        trStatus.title = ''
        trResult.dataset.state = 'error'
        trResult.textContent = out.message
        trRetryBtn.hidden = true
        if (trSwitchFastBtn) trSwitchFastBtn.hidden = true
        trCopyResultBtn.disabled = true
      } else {
        lastTranslatedResult = ''
        clearTranslateTerms()
        trStatus.dataset.state = 'error'
        trStatus.textContent = '翻译失败'
        trStatus.title = ''
        trResult.dataset.state = 'error'
        trResult.textContent = out.message || withFastFallbackHint('翻译暂不可用，请重试', isContextMode && !out.isExtension)
        trRetryBtn.hidden = out.retryable === false
        if (trSwitchFastBtn) trSwitchFastBtn.hidden = !(isContextMode && !out.isExtension)
        trCopyResultBtn.disabled = true
      }
      resetTranslateScroll()
    } catch (err) {
      if (mySeq !== translateSeq || trPopover.hidden) return
      if (err?.name === 'AbortError') return
      lastTranslatedResult = ''
      clearTranslateTerms()
      trStatus.dataset.state = 'error'
      trStatus.textContent = '翻译失败'
      trStatus.title = ''
      trResult.dataset.state = 'error'
      trResult.textContent = withFastFallbackHint(err?.message || '翻译调用失败，请重试', isContextMode && !hasRegisteredExt)
      trRetryBtn.hidden = false
      if (trSwitchFastBtn) trSwitchFastBtn.hidden = !(isContextMode && !hasRegisteredExt)
      trCopyResultBtn.disabled = true
      resetTranslateScroll()
    } finally {
      if (translateAbort === ac) translateAbort = null
    }
  }

  function openTranslateForSelection() {
    if (!currentSelection?.text) return
    const snap = { ...currentSelection }
    // Clear browser selection before starting translation so dragging won't conflict
    hideSelectionToolbar(true)
    runTranslate(snap, translateMode, { resetContextOpen: true })
  }

  if (trContext) {
    trContext.addEventListener('toggle', () => {
      if (trContext.open) {
        scrollContextToFocus()
        requestAnimationFrame(scrollContextToFocus)
      }
    })
  }
  selTranslateBtn.onclick = openTranslateForSelection
  trClose.onclick = closeTranslate
  if (trModeContextBtn) trModeContextBtn.onclick = () => setTranslateMode('context', { rerun: true })
  if (trModeFastBtn) trModeFastBtn.onclick = () => setTranslateMode('fast', { rerun: true })
  if (trSwitchFastBtn) trSwitchFastBtn.onclick = () => setTranslateMode('fast', { rerun: true })
  if (trAddTermBtn) {
    trAddTermBtn.onclick = () => {
      if (typeof onQuickAddTerm !== 'function') return
      const cleanSource = lastTranslatedSource.trim().replace(/^[\s.,;:!?()[\]"'“”‘’]+|[\s.,;:!?()[\]"'“”‘’]+$/g, '')
      const cleanTarget = lastTranslatedResult.trim().replace(/^[。；，、\s]+|[。；，、\s]+$/g, '')
      onQuickAddTerm({
        source: cleanSource || lastTranslatedSource.trim(),
        target: cleanTarget,
      })
    }
  }
  trRetryBtn.onclick = () => {
    if (activeTranslateSnap) runTranslate(activeTranslateSnap, translateMode, { resetContextOpen: false })
  }
  trCopyBtn.onclick = () => {
    if (!lastTranslatedSource) return
    copyText(lastTranslatedSource).then(() => {
      clearTimeout(copySourceTimer)
      trCopyBtn.textContent = '已复制'
      copySourceTimer = setTimeout(() => { trCopyBtn.textContent = '复制原文' }, 1400)
    }).catch(() => {
      clearTimeout(copySourceTimer)
      trCopyBtn.textContent = '复制失败'
      copySourceTimer = setTimeout(() => { trCopyBtn.textContent = '复制原文' }, 1400)
    })
  }
  trCopyResultBtn.onclick = () => {
    if (!lastTranslatedResult) return
    copyText(lastTranslatedResult).then(() => {
      clearTimeout(copyResultTimer)
      trCopyResultBtn.textContent = '已复制'
      copyResultTimer = setTimeout(() => { trCopyResultBtn.textContent = '复制译文' }, 1400)
    }).catch(() => {
      clearTimeout(copyResultTimer)
      trCopyResultBtn.textContent = '复制失败'
      copyResultTimer = setTimeout(() => { trCopyResultBtn.textContent = '复制译文' }, 1400)
    })
  }

  // Selection event listeners
  for (const evt of ['wheel', 'pointerdown', 'touchstart']) {
    container.addEventListener(evt, clearPendingJump, { passive: true })
  }
  container.addEventListener('pointerdown', () => {
    pointerDown = true
  }, { passive: true })
  window.addEventListener('pointerup', () => {
    if (pointerDown) {
      pointerDown = false
      setTimeout(refreshSelectionToolbar, 15)
    }
  }, { passive: true })
  window.addEventListener('pointercancel', () => {
    pointerDown = false
  }, { passive: true })
  container.addEventListener('mouseup', () => {
    pointerDown = false
    setTimeout(refreshSelectionToolbar, 10)
  })
  container.addEventListener('touchend', () => {
    pointerDown = false
    setTimeout(refreshSelectionToolbar, 40)
  }, { passive: true })
  container.addEventListener('keyup', e => {
    if (e.shiftKey || e.key === 'Shift') {
      setTimeout(refreshSelectionToolbar, 10)
    }
  })
  document.addEventListener('selectionchange', () => {
    clearTimeout(selChangeTimer)
    const curSel = window.getSelection()
    if (curSel && !curSel.isCollapsed && hlClickTimer) {
      clearTimeout(hlClickTimer)
      hlClickTimer = null
    }
    selChangeTimer = setTimeout(() => {
      if (creatingHighlight) return
      const sel = window.getSelection()
      if (!sel || sel.isCollapsed) {
        if (!selToolbar.hidden && !pendingCreate) hideSelectionToolbar(false)
        return
      }
      if (!pointerDown) {
        refreshSelectionToolbar()
      }
    }, 80)
  })
  viewerEl.addEventListener('pointerdown', e => {
    if (hlClickTimer) {
      clearTimeout(hlClickTimer)
      hlClickTimer = null
    }
    if (e.button !== 0) {
      hlPointerStart = null
      return
    }
    const sel = window.getSelection()
    hlPointerStart = {
      x: e.clientX,
      y: e.clientY,
      hadSelection: Boolean(sel && !sel.isCollapsed),
    }
  }, { passive: true })
  viewerEl.addEventListener('click', e => {
    if (hlClickTimer) {
      clearTimeout(hlClickTimer)
      hlClickTimer = null
    }
    const activateHighlight = hit => {
      locateAnnotation(hit.id, { jump: false, openPanel: true, focusNote: false })
    }
    if (e.target instanceof Element) {
      const directHl = e.target.closest('.ps-hl-rect[data-id]')
      if (directHl) {
        const directHit = annotations.find(a => a.id === directHl.dataset.id)
        if (directHit) {
          activateHighlight(directHit)
          return
        }
      }
    }
    const start = hlPointerStart
    hlPointerStart = null
    if (e.detail > 1 || !start || start.hadSelection) return
    if (Math.hypot(e.clientX - start.x, e.clientY - start.y) > 5) return
    const sel = window.getSelection()
    if (sel && !sel.isCollapsed) return
    if (!(e.target instanceof Element)) return
    if (e.target.closest('a, .linkAnnotation, button, input, textarea, select')) return
    const pageEl = e.target.closest('.page[data-page-number]')
    if (!pageEl) return
    const pageNum = Number(pageEl.dataset.pageNumber)
    if (!Number.isInteger(pageNum) || pageNum < 1) return
    const rect = pageEl.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return
    const nx = (e.clientX - rect.left) / rect.width
    const ny = (e.clientY - rect.top) / rect.height
    const hit = findAnnotationAtPoint(pageNum, nx, ny)
    if (!hit) return
    if (isNotesOpen()) {
      activateHighlight(hit)
    } else {
      hlClickTimer = setTimeout(() => {
        hlClickTimer = null
        const latestSel = window.getSelection()
        if (latestSel && !latestSel.isCollapsed) return
        activateHighlight(hit)
      }, 220)
    }
  })
  document.addEventListener('pointerdown', e => {
    if (!selToolbar.hidden && !selToolbar.contains(e.target)) {
      if (pendingCreate && (e.target instanceof Element) && e.target.closest('#notesPanel,#notesBtn')) {
        return
      }
      if (!viewerEl.contains(e.target)) {
        hideSelectionToolbar(false)
      }
    }
  })
  container.addEventListener('scroll', () => {
    if (!selToolbar.hidden && !pendingCreate) hideSelectionToolbar(false)
  }, { passive: true })

  // PDF.js bus hooks for zoom, page change, page render, textLayer render
  bus.on('pagechanging', ({ pageNumber }) => {
    if (pendingAnnoJump && pendingAnnoJump.page !== pageNumber) {
      clearPendingJump()
    }
  })
  bus.on('pagerendered', ({ pageNumber, error }) => {
    if (error) return
    renderPageHighlights(pageNumber)
    if (pendingAnnoJump && pendingAnnoJump.page === pageNumber) {
      const target = pendingAnnoJump
      clearPendingJump()
      jumpToPageOffset(target.page, target.offset)
      renderPageHighlights(pageNumber)
    }
  })
  bus.on('textlayerrendered', ({ pageNumber }) => {
    renderPageHighlights(pageNumber)
  })
  bus.on('scalechanging', () => {
    clearPendingJump()
    if (!selToolbar.hidden && !pendingCreate) hideSelectionToolbar(false)
    requestAnimationFrame(renderAllLoadedPages)
  })

  // Start initial load
  loadData(false)

  return {
    flushAll,
    hasUnsaved,
    isTranslateOpen() {
      return !trPopover.hidden
    },
    closeTranslate,
    isSelectionOpen() {
      return !selToolbar.hidden
    },
    hideSelection() {
      pendingCreate = null
      hideSelectionToolbar(false)
    },
    renderAllLoadedPages,
    switchNotesTab,
    isNotesOpen,
    locateAnnotation,
    openPanel(tab, { annotationId = '', alignPage = null } = {}) {
      const nextTab = tab === 'free' ? 'free' : 'annos'
      pendingEntryLocate = null
      openNotesPanel()
      switchNotesTab(nextTab)
      if (nextTab === 'annos' && annotationId) {
        if (loadState === 'ready') {
          locateEntryAnnotation(annotationId, alignPage)
        } else {
          pendingEntryLocate = { id: annotationId, alignPage }
          if (loadState === 'error') loadData(false)
        }
      }
    },
  }
}
