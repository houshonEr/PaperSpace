const fs = require('node:fs')
const path = require('node:path')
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
const mainSha = process.argv[3]
const scannedSha = process.argv[4]
assert.equal(url, 'http://127.0.0.1:18772')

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
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: async text => { window.testClip = text } },
      })
    })
    page.on('pageerror', e => {
      errors.push(e.message)
      console.error('PAGEERROR:', e.message)
    })
    page.on('dialog', d => d.accept())

    // 1. Open two-column PDF
    await page.goto(`${url}/reader/${mainSha}`)
    await page.waitForSelector('.textLayer span')
    await page.waitForSelector('#modeBilingualBtn:not([disabled])')
    await page.waitForTimeout(400)

    // Verify 4.2 hover paragraph button appears on hover and does NOT block text selection!
    const biData = await (await ctx.request.get(`${url}/bilingual/${mainSha}?mode=fast`)).json()
    const p1Para2 = biData.paragraphs.find(p => p.id === 'p1_2')
    assert(p1Para2, 'p1_2 should exist')

    // Switch bilingual mode to fast first via UI so E2E full-text run is fast & real offline!
    await page.click('#modeBilingualBtn')
    await page.waitForSelector('#bilingualPanel:not([hidden])')
    assert.equal(await page.getAttribute('#modeBilingualBtn', 'aria-pressed'), 'true')
    await page.click('#biModeFast')
    await page.waitForSelector('.ps-bi-card[data-para-id="p1_2"]')
    // Switch back to original mode to test hover translate opening bilingual mode
    await page.click('#modeOriginalBtn')
    await page.waitForSelector('#bilingualPanel', { state: 'hidden' })
    assert.equal(await page.getAttribute('#modeOriginalBtn', 'aria-pressed'), 'true')

    const page1Box = await page.locator('#viewer .page[data-page-number="1"]').boundingBox()
    assert(page1Box, 'page 1 box must exist')
    const hoverX = page1Box.x + (p1Para2.bbox.x + p1Para2.bbox.w * 0.4) * page1Box.width
    const hoverY = page1Box.y + (p1Para2.bbox.y + p1Para2.bbox.h * 0.4) * page1Box.height
    await page.mouse.move(hoverX, hoverY)
    await page.waitForSelector('.ps-para-hover-btn[data-para-id="p1_2"]')

    // Click hover translate button -> opens bilingual mode and translates p1_2 with real offline engine!
    await page.click('.ps-para-hover-btn[data-para-id="p1_2"]')
    await page.waitForSelector('#bilingualPanel:not([hidden])')
    await page.waitForSelector('.ps-bi-card[data-para-id="p1_2"].is-active')
    await page.waitForSelector('.ps-bi-card[data-para-id="p1_2"] .ps-bi-target[data-state="ok"]', { timeout: 30000 })
    const p12Trans = await page.locator('.ps-bi-card[data-para-id="p1_2"] .ps-bi-target').innerText()
    assert(p12Trans.includes('晶格常数') && p12Trans.includes('3.5'), p12Trans)

    // Copy translation button
    await page.click('.ps-bi-card[data-para-id="p1_2"] .ps-bi-copy-btn')
    assert.equal(await page.evaluate(() => window.testClip), p12Trans)
    console.log('4.2 hover one-click translate, active highlight, copy OK')

    // Verify PDF text selection & 4.1 selection translate + quick-add to glossary (4.4)
    const span = page.locator('.textLayer span').filter({ hasText: 'lattice' }).first()
    await span.scrollIntoViewIfNeeded()
    await span.evaluate(el => {
      const range = document.createRange()
      range.selectNodeContents(el)
      getSelection().removeAllRanges()
      getSelection().addRange(range)
      el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
    })
    await page.waitForSelector('#selTranslateBtn')
    await page.click('#selTranslateBtn')
    await page.waitForSelector('#translateResult[data-state="ok"]', { timeout: 40000 })
    await page.waitForSelector('#translateAddTermBtn:not([hidden])')
    await page.click('#translateAddTermBtn')
    await page.waitForSelector('#glossaryModal:not([hidden])')
    const prefilledSrc = await page.inputValue('#glossaryAddSource')
    assert(prefilledSrc.toLowerCase().includes('lattice'), prefilledSrc)
    await page.keyboard.press('Escape')
    await page.waitForSelector('#glossaryModal', { state: 'hidden' })
    await page.keyboard.press('Escape')
    await page.waitForSelector('#translatePopover', { state: 'hidden' })
    console.log('4.1 selection translate non-blocked + 4.4 quick-add prefill OK')

    // 2. Test 4.3 Full-document translation (serial, includes unopened pages, pause/resume, failure retry, cache persist, export, clear)
    // Intercept one paragraph once to verify failure + retryFailed, delay one to test pause/resume, and verify XSS safety
    let failOnce = true
    let pauseGateResolve = null
    let delayedOnce = true
    await page.route(`${url}/bilingual/${mainSha}/translate`, async route => {
      const body = route.request().postDataJSON()
      if (body.para_id === 'p1_1' && delayedOnce) {
        delayedOnce = false
        await new Promise(resolve => { pauseGateResolve = resolve; setTimeout(resolve, 1500) })
      }
      if (body.para_id === 'p1_4' && failOnce) {
        failOnce = false
        return route.fulfill({ status: 503, json: '模拟暂时失败' })
      }
      if (body.para_id === 'p3_1') {
        return route.fulfill({
          status: 200,
          json: {
            para_id: 'p3_1',
            page: 3,
            mode: 'fast',
            model_id: 'mock',
            glossary_version: biData.glossary_version,
            source_hash: 'mock',
            text: '<img src=x onerror=alert(1)>第三页安全译文',
            provider: '本机离线翻译',
            terms: [],
            updated_at: '2026-12-19T00:00:00',
            cached: false,
          },
        })
      }
      return route.continue()
    })

    await page.click('#biFullStartBtn')
    // Verify page-stay notice and pause/resume controls
    await page.waitForSelector('#biFullPauseBtn:not([hidden])')
    await page.waitForSelector('#biPageStayHint:not([hidden])')
    await page.click('#biFullPauseBtn')
    if (pauseGateResolve) pauseGateResolve()
    await page.waitForSelector('#biFullResumeBtn:not([hidden])')
    await page.click('#biFullResumeBtn')

    await page.waitForSelector('#biFullRetryFailedBtn:not([hidden])', { timeout: 60000 })
    // Verify page 3 (unopened!) got translated safely without XSS
    await page.click('#biScopeAll')
    const p3Target = page.locator('.ps-bi-card[data-para-id="p3_1"] .ps-bi-target')
    assert.equal(await p3Target.innerText(), '<img src=x onerror=alert(1)>第三页安全译文')
    assert.equal(await p3Target.locator('img').count(), 0)
    await page.unroute(`${url}/bilingual/${mainSha}/translate`)

    // Retry failed paragraph p1_4
    await page.click('#biFullRetryFailedBtn')
    await page.waitForSelector('.ps-bi-card[data-para-id="p1_4"] .ps-bi-target[data-state="ok"]', { timeout: 30000 })
    assert(await page.isHidden('#biFullRetryFailedBtn'))

    // Switch back to page scope and verify page change syncs bilingual list
    await page.click('#biScopePage')
    await page.click('#next')
    await page.waitForSelector('.ps-bi-card[data-page="2"]')
    // Click locate on page 2 card
    await page.click('.ps-bi-card[data-page="2"] .ps-bi-locate-btn')

    // Reload page and confirm SQLite cache is reused automatically across pages!
    await page.reload()
    await page.waitForSelector('#modeBilingualBtn:not([disabled])')
    await page.click('#modeBilingualBtn')
    await page.click('#biScopeAll')
    await page.waitForSelector('.ps-bi-card[data-para-id="p1_2"] .ps-bi-target[data-state="ok"]')
    assert((await page.locator('.ps-bi-card[data-para-id="p1_2"] .ps-bi-target').innerText()).includes('晶格常数'))
    await page.waitForSelector('.ps-bi-card[data-para-id="p2_1"] .ps-bi-target[data-state="ok"]')

    // Export Markdown download
    const [download] = await Promise.all([
      page.waitForEvent('download'),
      page.click('#biExportMdBtn'),
    ])
    assert(download.suggestedFilename().endsWith('.md'), download.suggestedFilename())

    // Clear translations (dialog auto-accepted)
    await page.click('#biClearBtn')
    await page.waitForSelector('.ps-bi-card[data-para-id="p1_2"] .ps-bi-target[data-state="idle"]')
    console.log('4.3 full-text, retry, XSS safety, page sync, reload cache, export, clear OK')

    // 3. Test 4.4 Glossary Manager UI (search, add, edit, delete)
    await page.click('#glossaryBtn')
    await page.waitForSelector('#glossaryModal:not([hidden])')
    await page.fill('#glossaryAddSource', 'superconductor')
    await page.fill('#glossaryAddTarget', '超导体')
    await page.click('#glossaryAddBtn')
    await page.waitForSelector('.ps-gl-row[data-source="superconductor"]')
    await page.fill('#glossarySearchInput', 'super')
    assert.equal(await page.locator('.ps-gl-row').count(), 1)
    await page.click('.ps-gl-row[data-source="superconductor"] .ps-gl-edit-btn')
    await page.fill('.ps-gl-edit-tgt', '超导材料')
    await page.click('.ps-gl-save-btn')
    await page.waitForFunction(() => {
      const el = document.querySelector('.ps-gl-row[data-source="superconductor"] .ps-gl-tgt')
      return el && el.textContent === '超导材料'
    })
    await page.click('.ps-gl-row[data-source="superconductor"] .ps-gl-del-btn')
    await page.waitForFunction(() => !document.querySelector('.ps-gl-row[data-source="superconductor"]'))
    await page.fill('#glossarySearchInput', '')
    await page.click('#glossaryClose')
    await page.waitForSelector('#glossaryModal', { state: 'hidden' })
    console.log('4.4 glossary manager search/add/edit/delete OK')

    // 4. Verify search + dark mode + narrow viewport
    await page.click('#findBtn')
    await page.fill('#findInput', 'lattice')
    await page.waitForSelector('.textLayer .highlight.selected')
    await page.click('#findClose')
    await page.click('#themeBtn')
    await page.setViewportSize({ width: 390, height: 700 })
    await page.waitForTimeout(300)
    await page.click('#modeBilingualBtn')
    await page.waitForSelector('#bilingualPanel:not([hidden])')
    const closeBox = await page.locator('#bilingualClose').boundingBox()
    assert(closeBox && closeBox.x >= 0 && closeBox.x + closeBox.width <= 390, JSON.stringify(closeBox))
    await page.click('#bilingualClose')

    // 5. Scanned PDF friendly notice
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.goto(`${url}/reader/${scannedSha}`)
    await page.waitForSelector('#modeBilingualBtn:not([disabled])')
    await page.click('#modeBilingualBtn')
    await page.waitForSelector('#biScannedNotice:not([hidden])')
    assert((await page.innerText('#biScannedNotice')).includes('扫描'))
    console.log('Scanned PDF notice, search, dark mode, narrow viewport OK')

    assert.deepEqual(errors, [])
    assert.deepEqual(external, [])
    console.log('ALL E2E BILINGUAL / FULLTEXT / GLOSSARY CHECKS PASSED')
  } finally {
    await browser.close()
  }
})().catch(e => {
  console.error(e)
  process.exitCode = 1
})
