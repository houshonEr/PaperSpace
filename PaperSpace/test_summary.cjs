const assert = require('node:assert/strict')

function loadPlaywright() {
  const candidates = [
    process.env.USERPROFILE + '/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright',
    'playwright',
  ]
  for (const c of candidates) {
    try {
      return require(c)
    } catch {
      // try next
    }
  }
  throw new Error('Playwright not found')
}

const { chromium } = loadPlaywright()
const url = process.argv[2]
const enSha = process.argv[3]
const scanSha = process.argv[4]
const plainSha = process.argv[5]
assert.equal(url, 'http://127.0.0.1:18774')

async function checkToolbarNoOverlap(page, width) {
  await page.setViewportSize({ width, height: 800 })
  await page.waitForTimeout(180)
  const issues = await page.evaluate(() => {
    const tb = document.getElementById('toolbar')
    if (!tb) return ['no toolbar']
    const tbRect = tb.getBoundingClientRect()
    const btns = [...tb.querySelectorAll('button, select, input')].filter(el => {
      if (el.hidden) return false
      const st = getComputedStyle(el)
      if (st.display === 'none' || st.visibility === 'hidden') return false
      const r = el.getBoundingClientRect()
      return r.width > 1 && r.height > 1
    })
    const problems = []
    for (const el of btns) {
      const r = el.getBoundingClientRect()
      if (r.right > window.innerWidth + 1 || r.left < -1) {
        problems.push(`overflow:${el.id || el.className}:${Math.round(r.left)}..${Math.round(r.right)}/${window.innerWidth}`)
      }
      if (r.bottom > tbRect.bottom + 2) {
        problems.push(`outsideToolbar:${el.id || el.className}`)
      }
      const cx = Math.min(window.innerWidth - 1, Math.max(0, r.left + r.width / 2))
      const cy = Math.min(window.innerHeight - 1, Math.max(0, r.top + r.height / 2))
      const hit = document.elementFromPoint(cx, cy)
      if (!hit || (!el.contains(hit) && !hit.contains(el))) {
        problems.push(`occluded:${el.id || el.className}->${hit?.id || hit?.tagName}`)
      }
    }
    return problems
  })
  assert.deepEqual(issues, [], `Toolbar overlap at width ${width}px: ${JSON.stringify(issues)}`)
}

;(async () => {
  const browser = await chromium.launch({
    executablePath: 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
    headless: true,
    args: ['--no-first-run', '--disable-background-networking'],
  })
  try {
    const ctx = await browser.newContext({ viewport: { width: 1320, height: 840 }, acceptDownloads: true })
    ctx.setDefaultTimeout(20000)
    const errors = []
    const external = []
    await ctx.route('**/*', route => {
      const target = route.request().url()
      if (/^https?:/.test(target) && !target.startsWith(url + '/')) {
        external.push(target)
        return route.abort()
      }
      return route.continue()
    })

    const page = await ctx.newPage()
    page.on('pageerror', e => {
      errors.push(e.message)
      console.error('PAGEERROR:', e.message)
    })

    // 1. Library page detail entry point (#detailSummary) opens reader directly to summary panel
    await page.goto(url + '/')
    await page.waitForSelector('#detailSummary')
    const sumHref = await page.getAttribute('#detailSummary', 'href')
    assert(sumHref && sumHref.includes('#panel=summary'), sumHref)
    console.log('1. Library detail AI Summary entry OK')

    // 2. Open English paper with #panel=summary -> panel opens, cached summary loads immediately, no auto-generate POST!
    let autoGenerateCalls = 0
    await page.route(`${url}/summary/${enSha}/generate`, route => {
      autoGenerateCalls++
      return route.continue()
    })
    await page.goto(`${url}/reader/${enSha}#panel=summary`)
    await page.waitForSelector('.textLayer span')
    await page.waitForSelector('#summaryPanel:not([hidden])')
    await page.waitForSelector('#sumSections .ps-sum-section[data-section="overview"]')
    assert.equal(autoGenerateCalls, 0, 'Opening panel must NOT auto-trigger generation')
    assert.equal(await page.getAttribute('#summaryBtn', 'aria-expanded'), 'true')
    await page.unroute(`${url}/summary/${enSha}/generate`)

    // Verify original PDF sidebar bookmarks still exist
    assert(await page.locator('#outline button').count() >= 4, 'Original PDF bookmarks must remain intact')

    // Click an evidence card to jump to its PDF page
    const evCard = page.locator('.ps-sum-ev-card[data-page="2"], .ps-sum-ev-card[data-page="3"]').first()
    if (await evCard.count()) {
      const targetPage = await evCard.getAttribute('data-page')
      await evCard.click()
      await page.waitForFunction(p => document.getElementById('pageNo')?.value === p, targetPage)
    }

    // Keep chapter jumps in the PDF sidebar and check the independent import tab
    await page.click('#chapters')
    await page.locator('#outline button').filter({has:page.locator('small', {hasText:/^3$/})}).first().click()
    await page.waitForFunction(() => document.getElementById('pageNo')?.value === '3')
    await page.click('#sumTabImport')
    await page.waitForSelector('#sumImportPane:not([hidden])')
    await page.waitForSelector('#importEdit:enabled')
    assert.equal(await page.locator('#sumTabOutline').count(),0)
    assert.equal(await page.isVisible('#sumGenerateBtn'),false)
    await page.click('#sumTabSummary')
    console.log('2. Direct #panel=summary entry, cached display, citations & outline jump OK')

    // 3. Mutual exclusion with notes, bilingual, info panels
    await page.click('#notesBtn')
    await page.waitForSelector('#notesPanel:not([hidden])')
    await page.waitForSelector('#summaryPanel', { state: 'hidden' })
    await page.click('#modeBilingualBtn')
    await page.waitForSelector('#bilingualPanel:not([hidden])')
    await page.waitForSelector('#notesPanel', { state: 'hidden' })
    await page.click('#infoBtn')
    await page.waitForSelector('#info:not([hidden])')
    await page.waitForSelector('#bilingualPanel', { state: 'hidden' })
    await page.click('#summaryBtn')
    await page.waitForSelector('#summaryPanel:not([hidden])')
    await page.waitForSelector('#info', { state: 'hidden' })
    console.log('3. Panel mutual exclusion (summary/notes/bilingual/info) OK')

    // 4. Toolbar non-overlap check across 320-1600px viewports
    await page.click('#summaryClose')
    await page.waitForSelector('#summaryPanel', { state: 'hidden' })
    for (const w of [1600, 1280, 1024, 840, 640, 390, 320]) {
      await checkToolbarNoOverlap(page, w)
    }
    await page.setViewportSize({ width: 1320, height: 840 })
    console.log('4. Toolbar elementFromPoint non-overlap (320-1600px) OK')

    // 5. Failed regenerate preserves old cached summary; XSS-safe rendering; cancel flow; Markdown download
    await page.click('#summaryBtn')
    await page.waitForSelector('#summaryPanel:not([hidden])')
    const oldOverview = await page.locator('.ps-sum-section[data-section="overview"] .ps-sum-item-text').innerText()
    page.once('dialog', d => d.accept())
    await page.route(`${url}/summary/${enSha}/generate`, route =>
      route.fulfill({ status: 503, json: '模拟重新生成异常' })
    )
    await page.click('#sumGenerateBtn')
    await page.waitForSelector('#sumErrorBanner:not([hidden])')
    assert((await page.innerText('#sumErrorText')).includes('保留原有总结缓存'))
    assert.equal(
      await page.locator('.ps-sum-section[data-section="overview"] .ps-sum-item-text').innerText(),
      oldOverview,
    )
    await page.unroute(`${url}/summary/${enSha}/generate`)

    // XSS safety & expandable full-excerpt check on mocked regenerate response
    page.once('dialog', d => d.accept())
    await page.route(`${url}/summary/${enSha}/generate`, route =>
      route.fulfill({
        status: 200,
        json: {
          sha256: enSha,
          title: 'Test',
          total_pages: 4,
          has_text: true,
          outline: [{ id: 'o1', title: '<img src=x onerror=alert(1)>大纲', level: 1, page: 1, y: 0 }],
          outline_source: 'toc',
          outline_note: '测试',
          model_id: 'mock',
          summary_version: 'v2',
          cached: false,
          updated_at: '2026-12-19T00:00:00',
          coverage: { scope_note: '测试覆盖范围' },
          summary: {
            overview: {
              text: '<img src=x onerror=alert(1)>安全概述',
              evidences: [{
                page: 1,
                y: 0,
                section: 'Abstract',
                excerpt: '<script>alert(1)</script>短摘录…',
                full_excerpt: '<script>alert(1)</script>短摘录完整展开后的尾部原文内容',
                truncated: true,
              }],
            },
            problem: { items: [{ text: '问题', evidences: [] }] },
            method: { items: [{ text: '方法', evidences: [] }] },
            results_conclusions: { items: [{ text: '结果', evidences: [] }] },
            limitations: { not_stated: true, note: '原文未说明', items: [] },
          },
        },
      })
    )
    await page.click('#sumGenerateBtn')
    await page.waitForFunction(() =>
      document.querySelector('.ps-sum-section[data-section="overview"] .ps-sum-item-text')?.textContent?.includes('<img src=x')
    )
    assert.equal(await page.locator('#summaryPanel img, #summaryPanel script').count(), 0)
    const expandBtn = page.locator('.ps-sum-section[data-section="overview"] .ps-sum-ev-expand').first()
    await expandBtn.waitFor({ state: 'visible' })
    await expandBtn.click()
    assert.equal(await expandBtn.getAttribute('aria-expanded'), 'true')
    assert((await page.locator('.ps-sum-section[data-section="overview"] .ps-sum-ev-excerpt').first().innerText()).includes('完整展开后的尾部原文内容'))
    await expandBtn.click()
    assert.equal(await expandBtn.getAttribute('aria-expanded'), 'false')
    await page.unroute(`${url}/summary/${enSha}/generate`)

    // Markdown export download
    const [download] = await Promise.all([
      page.waitForEvent('download'),
      page.click('#sumExportBtn'),
    ])
    assert(download.suggestedFilename().endsWith('.md'), download.suggestedFilename())
    console.log('5. Failed regenerate preservation, XSS safety & Markdown export OK')

    // 6. Cancel in-flight generation on plain prose paper (also checks page-group outline & no auto-run)
    await page.goto(`${url}/reader/${plainSha}#panel=summary`)
    await page.waitForSelector('#summaryPanel:not([hidden])')
    await page.waitForSelector('#sumGenerateBtn:not([disabled])')
    await page.waitForSelector('#sumIdleNotice:not([hidden])')
    let releaseSlow = null
    await page.route(`${url}/summary/${plainSha}/generate`, async route => {
      await new Promise(resolve => { releaseSlow = resolve; setTimeout(resolve, 6000) })
      return route.abort()
    })
    await page.click('#sumGenerateBtn')
    await page.waitForSelector('#sumCancelBtn:not([hidden])')
    await page.waitForSelector('#sumProgressBar:not([hidden])')
    await page.click('#sumCancelBtn')
    if (releaseSlow) releaseSlow()
    await page.waitForSelector('#sumGenerateBtn:not([hidden])')
    assert((await page.innerText('#sumStatusText')).includes('已取消'))
    await page.unroute(`${url}/summary/${plainSha}/generate`)

    // Verify dark mode + narrow viewport (390px)
    await page.click('#themeBtn')
    await page.setViewportSize({ width: 390, height: 700 })
    await page.waitForTimeout(220)
    await page.waitForSelector('#summaryPanel', { state: 'hidden' })
    await page.click('#summaryBtn')
    await page.waitForSelector('#summaryPanel:not([hidden])')
    const closeBox = await page.locator('#summaryClose').boundingBox()
    assert(closeBox && closeBox.x >= 0 && closeBox.x + closeBox.width <= 390, JSON.stringify(closeBox))
    await page.click('#summaryClose')
    console.log('6. Cancel flow, dark mode & narrow viewport OK')

    // 7. Scanned PDF clear warning + existing search/notes/glossary regression check
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.goto(`${url}/reader/${scanSha}#panel=summary`)
    await page.waitForSelector('#summaryPanel:not([hidden])')
    await page.waitForSelector('#sumScannedNotice:not([hidden])')
    assert((await page.innerText('#sumScannedNotice')).includes('扫描'))
    assert(await page.isDisabled('#sumGenerateBtn'))

    // Quick regression check on search & glossary button on enSha
    await page.goto(`${url}/reader/${enSha}`)
    await page.waitForSelector('.textLayer span')
    await page.click('#findBtn')
    await page.fill('#findInput', 'silicon')
    await page.waitForSelector('.textLayer .highlight.selected')
    await page.click('#findClose')
    await page.click('#glossaryBtn')
    await page.waitForSelector('#glossaryModal:not([hidden])')
    await page.click('#glossaryClose')
    console.log('7. Scanned PDF notice & existing search/glossary regression OK')

    assert.deepEqual(errors, [])
    assert.deepEqual(external, [])
    console.log('ALL E2E SUMMARY & OUTLINE CHECKS PASSED')
  } finally {
    await browser.close()
  }
})().catch(e => {
  console.error(e)
  process.exitCode = 1
})
