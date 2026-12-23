const {chromium}=require(process.env.USERPROFILE+'/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright')
const assert=require('node:assert/strict'), fs=require('node:fs')
const [url,key,blank,minor]=process.argv.slice(2), stage=Number(minor)
assert.equal(url,'http://127.0.0.1:18780')
;(async()=>{
 const browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true})
 const ctx=await browser.newContext({viewport:{width:1440,height:900},acceptDownloads:true})
 ctx.setDefaultTimeout(8500)
 const p=await ctx.newPage(), errors=[]
 p.on('pageerror',e=>errors.push(e.message))
 const click=id=>p.click('#'+id)
 const box=id=>p.locator('#exportDialog input[type=checkbox][value="'+id+'"]')
 const open=async()=>{
   await click('exportBtn')
   await p.waitForSelector('#exportDialog[open]')
   await p.waitForSelector('#exportConfirm:enabled')
 }
 const shot=async name=>{
  if(process.env.PAPERSPACE_QA) await p.screenshot({path:process.env.PAPERSPACE_QA+'/'+name+'-'+stage+'.png'})
 }
 const visit=async k=>{
   await p.goto(url+'/reader/'+k)
   await p.waitForSelector('#loading',{state:'hidden'})
   await p.waitForSelector('#notesBtn:enabled')
   await p.waitForTimeout(400)
 }
 const dismiss=async()=>{
   if(await p.isVisible('#exportDialog'))await p.keyboard.press('Escape')
   await p.waitForSelector('#exportDialog',{state:'hidden'})
 }
 try{
  await visit(key)
  await open()
  assert(await box('imported').isChecked())
  assert(await box('annotations').isChecked())
  if(stage>1)assert(!await box('bilingual').isChecked())
  await shot('dialog')
  await box('notes').uncheck()
  if(stage>=3)await p.selectOption('#exportFormat','docx')
  const [dl]=await Promise.all([p.waitForEvent('download'),click('exportConfirm')])
  assert(dl.suggestedFilename().includes('铜合金退火实验'))
  assert(dl.suggestedFilename().endsWith(stage>=3?'.docx':'.md'))
  if(stage<3)assert(!fs.readFileSync(await dl.path(),'utf8').includes('待验证'))
  await dismiss()
  await p.reload()
  await p.waitForSelector('#notesBtn:enabled')
  await open()
  assert(!await box('notes').isChecked())
  if(stage>=3)assert.equal(await p.inputValue('#exportFormat'),'docx')
  if(stage===4){
   await p.selectOption('#exportDestination','archive')
   await p.waitForSelector('#exportPolicy')
   assert.equal(await p.inputValue('#exportPolicy'),'version')
   await shot('save')
   const [response]=await Promise.all([p.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith('/reading-export/'+key)),click('exportConfirm')])
   assert(response.ok())
   assert((await response.json()).filename.endsWith('.docx'))
   if(!await p.isVisible('#exportDialog'))await open()
   await p.selectOption('#exportPolicy','overwrite')
   let cancelled=false
   p.once('dialog',async d=>{cancelled=true;await d.dismiss()})
   await click('exportConfirm')
   assert(cancelled && (await p.inputValue('#exportPolicy'))==='version')
  }
  await dismiss()
  await click('summaryBtn')
  await click('sumTabImport')
  await click('importEdit')
  await p.fill('#importText','未保存的演示草稿')
  await open()
  await p.waitForSelector('#exportUnsavedWarn:visible')
  await dismiss()
  assert.equal(await p.inputValue('#importText'),'未保存的演示草稿')
  await click('importCancel')
  await visit(blank)
  await open()
  assert(await box('notes').isDisabled() && await box('imported').isDisabled())
  await dismiss()
  await visit(key)
  await click('themeBtn')
  for(const width of [320,390,720,1180]){
   await p.setViewportSize({width,height:660})
   await p.waitForTimeout(150)
   await open()
   assert(await p.evaluate(()=>{let d=document.querySelector('#exportDialog'),r=d.getBoundingClientRect();return d.scrollWidth<=d.clientWidth+1&&r.x>=-1&&r.right<=innerWidth+1&&r.bottom<=innerHeight+1}))
   if(width===390)await shot('mobile')
   await dismiss()
  }
  assert.deepEqual(errors,[])
  console.log('Export UI, download, preferences, empty sections, mobile and dark mode OK')
 }catch(err){console.error(errors);await shot('error');throw err}
 finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
