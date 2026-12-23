const {chromium}=require(process.env.USERPROFILE+'/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright')
const assert=require('node:assert/strict')
async function outcomes(page) {
 const url=process.argv[2]
 assert.equal(url,'http://127.0.0.1:18766')
 const ctx=page.context()
 const rows=async()=> (await (await ctx.request.get(url+'/state')).json()).rows
 const before=await rows()
 assert.equal(before.length,6)
 assert(!JSON.stringify(before).includes('ONLY_FIXTURE'))
 const byName=Object.fromEntries(before.map(p=>[p.title,p]))
 const id=name=>byName[name].sha256
 const names=Object.fromEntries(before.map(p=>[p.sha256,p.title]))
 const listed=async()=> (await page.locator('.entry[data-id]').evaluateAll(els=>els.map(e=>e.dataset.id))).map(s=>names[s])
 const filter=async (value,want)=>{
   await page.selectOption('#outcomeFilter',value)
   assert.deepEqual((await listed()).sort(),want.slice().sort(),value)
 }
 await page.waitForSelector('.entry')
 const all=Object.keys(byName)
 await filter('all',all)
 await filter('summarized',['Alpha','Beta'])
 await filter('ai',['Beta'])
 await filter('unsummarized',['Gamma','Delta','Epsilon','Zeta'])
 await filter('empty',['Epsilon','Zeta'])
 await filter('notes',['Gamma'])
 await filter('annotations',['Delta'])
 assert.equal(byName.Delta.annotation_count,2)
 await filter('all',all)
 await page.selectOption('#sort',{label:'最近阅读'})
 assert.deepEqual((await listed()).slice(0,3),['Beta','Gamma','Alpha'])
 await filter('imported',['Alpha'])
 await page.click('#nav button:has-text("我的收藏")')
 await page.fill('#q','Alp')
 assert.deepEqual(await listed(),['Alpha'])
 await page.fill('#q','Gamma')
 await page.click('[data-reset]')
 assert.equal(await page.inputValue('#outcomeFilter'),'all')
 assert.equal(await page.inputValue('#q'),'')
 assert.equal((await listed()).length,6)
 await filter('imported',['Alpha'])
 const pop=async (sel,tab)=>{
   const [reader]=await Promise.all([ctx.waitForEvent('page'),page.click(sel)])
   await reader.waitForSelector(tab)
   if(sel==='#detailImported'){
     assert(reader.url().endsWith('#panel=import'))
     assert.equal(await reader.innerText('#importResult'),'IMPORT_ONLY_FIXTURE')
     await reader.reload()
     await reader.waitForSelector(tab)
   }
   await reader.close()
 }
 await pop('#detailImported','#importResult')
 await pop('#detailSummary','#sumGenerateBtn')
 await page.bringToFront()
 const key=await page.evaluate(()=>document.querySelector('#detailImported').href)
 assert(key.includes(id('Alpha')))
 const reader=await ctx.newPage()
 await reader.goto(url+'/reader/'+id('Gamma'))
 await reader.waitForSelector('#notesBtn:enabled')
 const token=await reader.getAttribute('meta[name=paper-token]','content')
 const post=async(path,data)=>{
   const res=await ctx.request.post(url+path,{headers:{Origin:url,'X-Key':token},data})
   assert(res.ok(),await res.text())
 }
 await page.bringToFront()
 await post('/imported-summary/'+id('Gamma'),{content:'second summary',version:0})
 await page.waitForSelector('.entry[data-id="'+id('Gamma')+'"]')
 assert.equal(await page.inputValue('#outcomeFilter'),'imported')
 assert.equal(await page.getAttribute('.selected .entry','data-id'),id('Alpha'))
 await filter('notes',['Gamma'])
 await post('/notes/'+id('Gamma'),{content:'',version:1})
 await page.waitForSelector('[data-reset]')
 await page.click('[data-reset]')
 await reader.close()
 console.log('5.3 filters, summary isolation, old/invalid cache, navigation, ordering and live refresh OK')
 await page.click('#theme')
 for(const width of [1440,1150,961,840,720,390,320]){
   await page.setViewportSize({width,height:820})
   await page.waitForTimeout(230)
   const clipped=await page.evaluate(()=>{
     const nodes=['#q','#outcomeFilter','#sort','#pick']
     return nodes.filter(sel=>{
       const el=document.querySelector(sel),r=el.getBoundingClientRect()
       return r.width<36 || r.right>innerWidth+1 || r.x<0 || !el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))
     })
   })
   assert.deepEqual(clipped,[],'viewport '+width+': '+clipped)
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1))
 }
 await page.selectOption('#outcomeFilter','imported')
 await page.click('.entry[data-id="'+id('Alpha')+'"]')
 await page.waitForSelector('.drawer.visible')
 await pop('#detailImported','#importResult')
 console.log('5.3 narrow, dark, detail drawer and mobile reader OK')
}

;(async()=>{
 const browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true,args:['--disable-background-networking','--no-first-run']})
 try{
  const session=await browser.newContext({viewport:{width:1440,height:920}})
  const page=await session.newPage()
  const errors=[]
  page.on('pageerror',e=>{console.error(e);errors.push(e)})
  page.setDefaultTimeout(12000)
  await page.goto(process.argv[2])
  if(process.argv[3]==='--outcomes'){
   await outcomes(page)
   assert.deepEqual(errors,[])
   return
  }
  if(process.argv[3]){
   assert.equal(new URL(page.url()).port,'18766')
   await page.waitForSelector('#list .empty')
   await page.setInputFiles('#file',process.argv[3])
   await page.click('#scan')
   await page.waitForSelector('.entry')
   await page.click('.star')
   await page.waitForSelector('.star.fav')
   await page.selectOption('#state','在读')
   await page.waitForSelector('.row .status:text("在读")')
   await page.click('[data-edit]')
   await page.fill('#newTopic','原子模拟')
   await page.press('#newTopic','Enter')
   await page.fill('#newTopic','晶体缺陷')
   await page.click('#save')
   await page.waitForSelector('#tags .chip')
   await page.reload()
   await page.waitForSelector('.star.fav')
   assert.equal(await page.locator('#tags .chip').count(),2)
   assert.equal(await page.inputValue('#state'),'在读')
   await page.click('#nav button:has-text("晶体缺陷")')
   await page.fill('#q','无匹配')
   await page.click('[data-reset]')
   await page.click('[data-tab="1"]')
   assert((await page.innerText('dl')).includes('中文样本.pdf'))
   await page.click('[data-tab="0"]')
  }
  await page.waitForSelector('a.toc')
  assert(await page.locator('a.toc').first().evaluate(a=>a.href.endsWith('#page=1')))
  await page.waitForFunction(()=>document.querySelector('.page')?.naturalWidth>0)
  if(!process.argv[3]){
   await page.screenshot({path:'本机数据/三栏论文库.png'})
   console.log('Live outline count',await page.locator('a.toc').count())
  }
  await page.setViewportSize({width:390,height:844})
  await page.click('.entry')
  await page.waitForSelector('.drawer.visible')
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
  await page.keyboard.press('Escape')
  if(process.argv[3]){
   await page.click('#exit')
   await page.waitForSelector('.shell .empty')
  }
  assert.deepEqual(errors,[])
  console.log('Browser checks passed')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
