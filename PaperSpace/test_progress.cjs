const { chromium } = require(process.env.USERPROFILE+'/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright')
const assert = require('node:assert/strict')
const [url,phase] = process.argv.slice(2)
assert.equal(new URL(url).port,'18768')
;(async()=>{
 const browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true,args:['--no-first-run','--disable-background-networking']})
 let page
 try {
  const ctx=await browser.newContext({viewport:{width:1280,height:810}})
  ctx.setDefaultTimeout(6500)
  const errors=[]
  ctx.on('page',p=>{
   p.on('pageerror',e=>{errors.push(e.message);console.error(e.message)})
   p.on('response',r=>{if(!r.ok() && !r.url().includes('favicon')) console.log('response',r.status(),r.url())})
  })
  const main=await ctx.newPage()
  await main.goto(url)
  const rows=async()=>(await(await ctx.request.get(url+'/state')).json()).rows
  const papers=await rows()
  const key=title=>papers.find(r=>r.title===title).sha256
  async function open(title,selector='.open'){
   await main.click('[data-id="'+key(title)+'"]')
   const [child]=await Promise.all([ctx.waitForEvent('page'),main.click(selector)])
   page=child
   await page.waitForSelector('#viewer .canvasWrapper canvas')
   await page.waitForSelector('#loading',{state:'hidden'})
   await page.waitForTimeout(450)
  }
  async function checkPage(n){
   await page.waitForFunction(n=>Number(document.getElementById('pageNo').value)===n,n)
   await page.waitForSelector('[data-page-number="'+n+'"] canvas')
  }
  async function offset(n){
   return page.evaluate(n=>{
    const box=document.querySelector('[data-page-number="'+n+'"]').getBoundingClientRect()
    return (document.getElementById('container').getBoundingClientRect().top-box.top)/box.height
   },n)
  }
  async function locate(n,fraction){
   await page.fill('#pageNo',String(n));await page.press('#pageNo','Enter');await checkPage(n)
   await page.evaluate(([n,f])=>{
    const box=document.querySelector('[data-page-number="'+n+'"]').getBoundingClientRect()
    const scroller=document.getElementById('container')
    scroller.scrollTop+=box.top-scroller.getBoundingClientRect().top+box.height*f
   },[n,fraction])
   await page.waitForTimeout(1100)
   console.log('scrolled',n,await offset(n))
  }
  async function verifyOffset(n,fraction){
   await checkPage(n)
   const actual=await offset(n)
   console.log('restored',n,actual)
   assert(Math.abs(actual-fraction)<.035,'expected '+fraction+', actual '+actual)
  }
  if(phase==='restart'){
   await open('Alpha')
   await verifyOffset(4,.245)
   await page.close()
   await open('Beta')
   await verifyOffset(2,.19)
   assert((await rows()).every(p=>p.reading==='未读'))
   console.log('isolated progress and manual reading status after restart OK')
   return
  }
  await open('Alpha')
  await checkPage(1)
  await page.keyboard.press('Control+f')
  await page.waitForFunction(()=>document.activeElement.tagName==='INPUT'&&document.activeElement.id!=='pageNo')
  const search=page.locator('#findInput')
  await search.fill('needle')
  await page.waitForSelector('.textLayer .highlight.selected')
  await checkPage(2)
  await page.waitForFunction(()=>document.getElementById('findStatus').textContent.replaceAll(' ','')==='1/2')
  await page.keyboard.press('Enter');await checkPage(5)
  assert.equal((await page.innerText('#findStatus')).replaceAll(' ',''),'2/2')
  await page.keyboard.press('Shift+Enter');await checkPage(2)
  await search.fill('中文全文搜索')
  await page.waitForFunction(()=>document.querySelector('.textLayer .highlight.selected')?.textContent.includes('中'))
  await search.fill('NoMatchPossible9999')
  await page.waitForFunction(()=>!document.querySelector('.textLayer .highlight'))
  await page.waitForTimeout(450)
  assert.equal(await page.innerText('#findStatus'),'无结果')
  await page.click('#findClear')
  assert.equal(await page.inputValue('#findInput'),'')
  await search.fill('needle')
  await page.waitForSelector('.textLayer .highlight.selected')
  await page.keyboard.press('Escape')
  await page.waitForFunction(()=>!document.querySelector('.textLayer .highlight'))
  console.log('Find, navigation, CJK, Escape OK')
  // Hold an earlier server acknowledgement until after the next navigation.
  let release, arrived
  const held=new Promise(resolve=>release=resolve)
  const intercepted=new Promise(resolve=>arrived=resolve)
  await page.waitForTimeout(850)
  await page.route('**/position/*',async route=>{
    const result=await route.fetch()
    arrived()
    await held
    await route.fulfill({response:result})
  },{times:1})
  await page.click('#outline button:nth-child(2)')
  await Promise.race([intercepted,page.waitForTimeout(2400)])
  await page.click('#outline button:nth-child(3)')
  await checkPage(5)
  await page.waitForTimeout(100)
  release()
  await page.waitForTimeout(1200)
  const raced=(await rows()).find(p=>p.title==='Alpha').last_page
  console.log('page saved after delayed acknowledgement',raced)
  await locate(3,.27)
  assert.equal((await rows()).find(p=>p.title==='Alpha').last_page,3)
  await page.close()
  await open('Alpha')
  await verifyOffset(3,.27)
  await page.click('#restart')
  await checkPage(1)
  await page.waitForTimeout(600)
  assert.equal((await rows()).find(p=>p.title==='Alpha').last_page,1)
  await locate(3,.27)
  await page.close()
  await open('Alpha','#contents .toc:first-child')
  await checkPage(1)
  await page.close()
  await open('Alpha')
  await locate(3,.27)
  await page.close()
  await main.reload()
  await main.click('[data-id="'+key('Alpha')+'"]')
  await main.waitForSelector('#detailRestart')
  assert((await main.innerText('#detailProgressText')).includes('3 / 6'))
  // Restart with a PDF that cannot render. The old resume point must survive.
  await ctx.route('**/pdf/'+key('Alpha'),r=>r.fulfill({contentType:'application/pdf',body:'%PDF-broken'}))
  await openError()
  await ctx.unroute('**/pdf/'+key('Alpha'))
  async function openError(){
   const [child]=await Promise.all([ctx.waitForEvent('page'),main.click('#detailRestart')])
   await child.waitForSelector('#problem')
   await child.close()
   await main.waitForTimeout(500)
   assert.equal((await rows()).find(p=>p.title==='Alpha').last_page,3)
  }
  await open('Alpha','#detailRestart')
  await checkPage(1)
  await page.waitForTimeout(750)
  assert.equal((await rows()).find(p=>p.title==='Alpha').last_page,1)
  await page.close()
  console.log('Failed and successful restart OK')
  await open('Alpha','#contents .toc:nth-child(2)')
  await checkPage(4)
  await locate(4,.245)
  await page.close()
  await open('Beta')
  await checkPage(1)
  await page.setViewportSize({width:390,height:844})
  await page.evaluate(()=>document.body.classList.add('dark'))
  await page.keyboard.press('Control+f')
  await page.fill('#findInput','needle')
  await page.waitForSelector('.textLayer .highlight.selected')
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
  assert(await page.evaluate(()=>document.querySelector('#findClose').getBoundingClientRect().right<=innerWidth))
  await page.click('#findClear')
  await page.waitForFunction(()=>!document.querySelector('.textLayer .highlight'))
  await page.keyboard.press('Escape')
  await page.setViewportSize({width:1280,height:810})
  await page.waitForTimeout(350)
  await locate(2,.19)
  await page.close()
  await main.waitForTimeout(600)
  console.log('catalog progress',(await rows()).map(p=>[p.title,p.last_page,p.last_offset]))
  assert.equal(raced,5,'A delayed save must not discard a later page change')
  await open('Beta')
  await verifyOffset(2,.19)
  await page.route('**/position/*',route=>route.fulfill({status:503,body:'Unavailable'}))
  await page.click('#next')
  await page.getByText('位置保存失败',{exact:false}).waitFor()
  await page.unroute('**/position/*')
  await page.getByText('位置保存失败',{exact:false}).click()
  await page.getByText('位置保存失败',{exact:false}).waitFor({state:'hidden'})
  assert.equal((await rows()).find(p=>p.title==='Beta').last_page,3)
  await locate(2,.19)
  await page.close()
  console.log('Save failure and manual retry OK')
  assert.deepEqual(errors,[])
 }catch(err){
  if(page&&!page.isClosed()){
    console.log((await page.locator('body').innerText()).slice(0,390))
    await page.screenshot({path:'本机数据/验收32.png'})
  }
  throw err
 }finally{await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1})
