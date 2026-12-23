import { initSplitters } from './splitters.mjs'
import * as pdfjs from '/assets/pdfjs/build/pdf.min.mjs'
import { EventBus, PDFViewer, PDFLinkService, PDFFindController, FindState, LinkTarget } from '/assets/pdfjs/web/pdf_viewer.mjs'
import { initAnnotations } from '/assets/annotations.mjs'
import { initBilingual } from '/assets/bilingual.mjs'
import { initSummary } from '/assets/summary.mjs'
import { initExport } from '/assets/export.mjs'

const $ = id => document.getElementById(id)
const key = location.pathname.split('/').pop()
const raw = '/pdf/' + key
const token = document.querySelector('meta[name="paper-token"]')?.content || ''
const sidebar = $('sidebar'), info = $('info'), notesPanel = $('notesPanel'), bilingualPanel = $('bilingualPanel'), summaryPanel = $('summaryPanel'), container = $('container')
const narrow = matchMedia('(max-width:840px)')
const overlayInfo = matchMedia('(max-width:1100px)')
const pageInput = $('pageNo')
const findBar = $('findbar'), findInput = $('findInput'), findStatus = $('findStatus')
const findPrev = $('findPrev'), findNext = $('findNext'), findClear = $('findClear')
const findWrap = findBar.querySelector('.findInputWrap')
function parseHashTarget(hash = location.hash) {
  const params = new URLSearchParams((hash || '').replace(/^#/, ''))
  const pageRaw = params.get('page')
  const page = pageRaw !== null && /^[1-9]\d*$/.test(pageRaw.trim()) ? Number(pageRaw.trim()) : null
  const panel = (params.get('panel') || '').trim().toLowerCase()
  const annoRaw = (params.get('annotation') || '').trim()
  const annotationId = /^[A-Za-z0-9_-]{1,64}$/.test(annoRaw) ? annoRaw : ''
  const restart = params.get('restart') === '1' && page === 1
  return { page, panel, annotationId, restart }
}
const initialHash = parseHashTarget(location.hash)
const explicitPage = initialHash.page
let pendingRestartSave = initialHash.restart
const bus = new EventBus()
const links = new PDFLinkService({eventBus:bus, externalLinkTarget:LinkTarget.BLANK, externalLinkRel:'noopener noreferrer nofollow'})
const finder = new PDFFindController({linkService:links, eventBus:bus})
let viewer, doc, ready=false, fit='page-width', chosenChapter, thumbsStarted=false
let sideOpen = !narrow.matches, infoOpen = false, notesOpen = false, bilingualOpen = false, summaryOpen = false, findOpen = false, composing = false
let annoCtrl = null, bilingualCtrl = null, summaryCtrl = null
const exportCtrl = initExport({
  key,
  token,
  getTitle: () => $('paperTitle')?.textContent || $('title')?.textContent || '',
  hasUnsavedNotes: () => Boolean(annoCtrl?.hasUnsaved()),
  hasUnsavedImport: () => Boolean(summaryCtrl?.hasDraft()),
})
let findTotal = 0, lastFindState = null
let savedPos = null, lastSaved = null, pendingRestore = null
let restoringCount = 0, renderOk = false, userMoved = false, saveTimer = null
let moveSeq = 0, saveSeq = 0, appliedSaveSeq = 0, inFlightCount = 0, queuedSave = false, queuedForce = false
const isRestoring = () => restoringCount > 0
function withRestoring(fn, frames = 2) {
  restoringCount++
  try {
    fn()
  } finally {
    const release = n => {
      if (n <= 0) restoringCount = Math.max(0, restoringCount - 1)
      else requestAnimationFrame(() => release(n - 1))
    }
    release(frames)
  }
}
let chapters = [], thumbnailButtons = []
function applyTheme(dark) {
  document.body.classList.toggle('dark', dark)
  const btn = $('themeBtn')
  if (btn) {
    btn.setAttribute('aria-pressed', String(dark))
    btn.title = dark ? '切换浅色模式' : '切换暗色模式'
    btn.setAttribute('aria-label', btn.title)
    const path = btn.querySelector('path')
    if (path) {
      path.setAttribute('d', dark
        ? 'M12 4v2m0 12v2M4 12h2m12 0h2M6.3 6.3l1.4 1.4m8.6 8.6 1.4 1.4m0-11.4-1.4 1.4M7.7 16.3l-1.4 1.4M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z'
        : 'M21 12.8A8.5 8.5 0 1 1 11.2 3a6.7 6.7 0 0 0 9.8 9.8Z')
    }
  }
}
const PALETTE_LABELS = { lavender: '薰衣草蓝紫', rosepine: '松木羊皮纸' }
function normalizePalette(name) { return name === 'rosepine' ? 'rosepine' : 'lavender' }
function applyPalette(name) {
  const p = normalizePalette(name)
  document.body.dataset.palette = p
  const btn = $('paletteBtn')
  if (btn) {
    const label = PALETTE_LABELS[p]
    const nextLabel = PALETTE_LABELS[p === 'lavender' ? 'rosepine' : 'lavender']
    const span = btn.querySelector('span')
    if (span) span.textContent = label
    btn.title = `当前配色：${label}（点击切换为${nextLabel}）`
    btn.setAttribute('aria-label', btn.title)
  }
}
applyPalette(localStorage.getItem('paper-palette'))
const paletteBtn = $('paletteBtn')
if (paletteBtn) {
  paletteBtn.onclick = () => {
    const next = document.body.dataset.palette === 'rosepine' ? 'lavender' : 'rosepine'
    localStorage.setItem('paper-palette', next)
    applyPalette(next)
  }
}
applyTheme(localStorage.getItem('paper-theme') === 'dark')
$('themeBtn').onclick = () => {
  const next = !document.body.classList.contains('dark')
  localStorage.setItem('paper-theme', next ? 'dark' : 'light')
  applyTheme(next)
}
window.addEventListener('storage', e => {
  if (e.key === 'paper-theme') applyTheme(e.newValue === 'dark')
  if (e.key === 'paper-palette') applyPalette(e.newValue)
})
$('original').href = $('fallback').href = raw
$('retry').onclick = () => location.reload()
$('back').onclick = e => {
  if (summaryCtrl?.hasDraft() && !confirm('导入总结尚未保存，确定离开吗？')) {
    e.preventDefault()
    return
  }
  const res = flushAllOnLeave(true)
  if (res && !res.safe) {
    if (!window.confirm('当前有尚未安全保存的笔记或批注，现在离开可能丢失更改，确定返回论文库吗？')) {
      e.preventDefault()
      return
    }
  } else if (bilingualCtrl?.isJobRunning()) {
    if (!window.confirm('全文翻译正在进行中，离开当前页将暂停未翻译段落（已译段落已自动缓存），确定返回论文库吗？')) {
      e.preventDefault()
      return
    }
    bilingualCtrl.pauseFullTranslation()
  } else if (summaryCtrl?.isGenerating()) {
    if (!window.confirm('AI 总结正在生成中，离开当前页将取消本次生成，确定返回论文库吗？')) {
      e.preventDefault()
      return
    }
    summaryCtrl.cancelGenerate()
  }
  summaryCtrl?.cancelQA()
  if (!e.ctrlKey && !e.metaKey && history.length === 1 && document.referrer.startsWith(location.origin + '/')) {
    e.preventDefault()
    window.close()
    setTimeout(()=>location.assign('/'),120)
  }
}

function fail(message) {
  $('loading').hidden=true
  $('reason').textContent=message
  $('problem').hidden=false
}
const resizePanels = initSplitters($('workspace'), sidebar, [info, notesPanel, bilingualPanel, summaryPanel])
function panelLayout() {
  sidebar.hidden=!sideOpen
  info.hidden=!infoOpen
  notesPanel.hidden=!notesOpen
  if(bilingualPanel)bilingualPanel.hidden=!bilingualOpen
  if(summaryPanel)summaryPanel.hidden=!summaryOpen
  resizePanels()
  $('sideBtn').setAttribute('aria-expanded',String(sideOpen))
  $('infoBtn').setAttribute('aria-expanded',String(infoOpen))
  $('notesBtn').setAttribute('aria-expanded',String(notesOpen))
  if($('summaryBtn'))$('summaryBtn').setAttribute('aria-expanded',String(summaryOpen))
  bilingualCtrl?.syncViewModeButtons()
  $('shade').hidden=!(sideOpen && narrow.matches || (infoOpen || notesOpen || bilingualOpen || summaryOpen) && overlayInfo.matches)
}
function dismiss() {
  if(narrow.matches)sideOpen=false
  if(overlayInfo.matches){infoOpen=false;notesOpen=false;bilingualOpen=false;summaryOpen=false}
  panelLayout()
}
$('sideBtn').onclick=()=>{
  sideOpen=!sideOpen
  if(overlayInfo.matches){infoOpen=false;notesOpen=false;bilingualOpen=false;summaryOpen=false}
  panelLayout()
}
$('infoBtn').onclick=()=>{
  infoOpen=!infoOpen
  if(infoOpen){notesOpen=false;bilingualOpen=false;summaryOpen=false}
  if(narrow.matches)sideOpen=false
  panelLayout()
}
$('infoClose').onclick=()=>{infoOpen=false;panelLayout()}
$('notesBtn').onclick=()=>{
  notesOpen=!notesOpen
  if(notesOpen){infoOpen=false;bilingualOpen=false;summaryOpen=false}
  if(narrow.matches)sideOpen=false
  panelLayout()
}
$('notesClose').onclick=()=>{notesOpen=false;panelLayout()}
$('shade').onclick=dismiss
narrow.onchange=()=>{sideOpen=!narrow.matches;infoOpen=false;if(narrow.matches){notesOpen=false;bilingualOpen=false;summaryOpen=false}panelLayout()}
overlayInfo.onchange=panelLayout
panelLayout()

function showInfo(paper) {
  $('title').textContent=$('title').title=$('paperTitle').textContent=paper.title
  document.title=paper.title+' · PaperSpace'
  for(const [label,value] of [['作者',paper.author],['年份',paper.year||'待核对'],['DOI',paper.doi],['页数',doc.numPages],['原文件名',paper.original_name]]){
    const dt=document.createElement('dt'),dd=document.createElement('dd')
    dt.textContent=label
    dd.textContent=value||'暂无'
    $('metadata').append(dt,dd)
  }
}
function readCurrentPosition(){
  if(!ready||!doc||!viewer)return null
  const page=viewer.currentPageNumber
  if(!Number.isInteger(page)||page<1||page>doc.numPages)return null
  const pageView=viewer.getPageView(page-1)
  let offset=0
  if(pageView?.div){
    const cRect=container.getBoundingClientRect()
    const pRect=pageView.div.getBoundingClientRect()
    const pageTop=pRect.top-cRect.top+container.scrollTop
    const height=pageView.div.clientHeight||pageView.div.offsetHeight
    if(height>0)offset=Math.min(1,Math.max(0,(container.scrollTop-pageTop)/height))
  }
  return {page,offset:Math.round(offset*10000)/10000}
}
function samePosition(a,b){
  return !!(a&&b&&a.page===b.page&&Math.abs(a.offset-b.offset)<0.001)
}
function scrollToPageOffset(page,offset=0){
  viewer.currentPageNumber=page
  const clamped=Math.min(1,Math.max(0,offset))
  if(page===1&&clamped===0){
    container.scrollTop=0
  }else if(clamped>0){
    const pageView=viewer.getPageView(page-1)
    if(pageView?.div){
      const cRect=container.getBoundingClientRect()
      const pRect=pageView.div.getBoundingClientRect()
      const pageTop=pRect.top-cRect.top+container.scrollTop
      const height=pageView.div.clientHeight||pageView.div.offsetHeight
      if(height>0){
        const maxScroll=Math.max(0,container.scrollHeight-container.clientHeight)
        container.scrollTop=Math.min(maxScroll,Math.max(0,pageTop+clamped*height))
      }
    }
  }
  viewer.update()
  updatePosition(viewer.currentPageNumber)
}
const saveNotice=document.createElement('button')
saveNotice.type='button'
saveNotice.id='saveNotice'
saveNotice.hidden=true
saveNotice.textContent='位置保存失败，点此重试'
saveNotice.title='阅读位置未能保存到本机，点击立即重试；继续阅读或离开时也会自动重试'
saveNotice.style.cssText='font-size:12px;padding:2px 6px;color:var(--warn);white-space:nowrap;flex:none'
saveNotice.onclick=()=>flushSave(false,true)
$('restart').before(saveNotice)
function showSaveError(){saveNotice.hidden=false}
function clearSaveError(){saveNotice.hidden=true}
function scheduleSave(delay=500){
  if(!ready||isRestoring()||!$('problem').hidden)return
  moveSeq++
  userMoved=true
  if(!renderOk)return
  clearTimeout(saveTimer)
  saveTimer=setTimeout(()=>flushSave(false),delay)
}
function flushSave(keepalive=false,force=false,overridePos=null){
  clearTimeout(saveTimer)
  saveTimer=null
  if(!ready||!renderOk||!$('problem').hidden||!token)return
  if(!force&&isRestoring())return
  if(!force&&!userMoved)return
  const pos=overridePos||readCurrentPosition()
  if(!pos)return
  if(!force&&samePosition(pos,lastSaved)){
    userMoved=false
    clearSaveError()
    return
  }
  if(!keepalive&&inFlightCount>0){
    queuedSave=true
    if(force)queuedForce=true
    return
  }
  const targetMoveSeq=moveSeq
  const reqSeq=++saveSeq
  if(!keepalive){
    inFlightCount++
    queuedSave=false
    queuedForce=false
  }
  fetch('/position/'+key,{
    method:'POST',
    headers:{'X-Key':token,'Content-Type':'application/json'},
    body:JSON.stringify(pos),
    keepalive
  }).then(r=>{
    if(!r.ok)throw Error('save failed')
    if(reqSeq>appliedSaveSeq){
      appliedSaveSeq=reqSeq
      lastSaved=pos
      clearSaveError()
    }
    const latestPos=readCurrentPosition()
    if(targetMoveSeq===moveSeq&&(!latestPos||samePosition(latestPos,pos))){
      userMoved=false
    }else if(!keepalive&&!saveTimer){
      queuedSave=true
    }
  }).catch(()=>{
    userMoved=true
    if(reqSeq>=appliedSaveSeq)showSaveError()
  }).finally(()=>{
    if(!keepalive){
      inFlightCount=Math.max(0,inFlightCount-1)
      if(inFlightCount===0&&queuedSave){
        const nextForce=queuedForce
        queuedSave=false
        queuedForce=false
        flushSave(false,nextForce)
      }
    }
  })
}
function jump(n,chapter=null){
  if(!ready)return
  if(!Number.isInteger(n)||n<1||n>doc.numPages){pageInput.value=viewer.currentPageNumber;return}
  pendingRestore=null
  chosenChapter=chapter
  viewer.currentPageNumber=n
  if(n===1)container.scrollTop=0
  updatePosition(n)
  dismiss()
  container.focus({preventScroll:true})
  if(!isRestoring())scheduleSave(300)
}
function updatePosition(n){
  if(document.activeElement!==pageInput)pageInput.value=n
  $('prev').disabled=n<=1
  $('next').disabled=n>=doc.numPages
  $('position').textContent='第 '+n+' / '+doc.numPages+' 页'
  $('progress').value=n/doc.numPages*100
  $('percent').textContent=Math.round(n/doc.numPages*100)+'%'
  if(chosenChapter?.page!==n)chosenChapter=null
  let active=chosenChapter
  if(!active){
    for(const item of chapters){
      if(item.page<=n&&(!active||item.page>active.page))active=item
    }
  }
  for(const c of chapters)c.button.setAttribute('aria-current',String(c===active))
  const last=$('thumbs').querySelector('[aria-current=true]')
  if(last)last.removeAttribute('aria-current')
  const thumb=thumbnailButtons[n-1]
  if(thumb){
    thumb.setAttribute('aria-current','true')
    if(!$('thumbs').hidden&&sideOpen)thumb.scrollIntoView({block:'nearest'})
  }
}
function drawOutline(outline){
  for(const [level,name,page] of outline){
    if(!Number.isInteger(page)||page<1||page>doc.numPages)continue
    const button=document.createElement('button'),text=document.createElement('span'),number=document.createElement('small')
    text.textContent=name
    number.textContent=page
    button.append(text,number)
    button.title=name+' · 第 '+page+' 页'
    if(level>1)button.className='sub'
    const item={button,page}
    button.onclick=()=>jump(page,item)
    chapters.push(item)
    $('outline').append(button)
  }
  if(!chapters.length){
    const note=document.createElement('p')
    note.textContent='此 PDF 没有可用的章节书签。可通过缩略图浏览页面。'
    $('outline').append(note)
  }
}

// Keep only thumbnails near the viewport in memory, even for large documents.
function setupThumbs(){
  if(thumbsStarted||!doc)return
  thumbsStarted=true
  const jobs=new Map()
  const observer=new IntersectionObserver(entries=>{
    for(const {target,isIntersecting} of entries){
      if(!isIntersecting){
        jobs.get(target)?.cancel()
        jobs.delete(target)
        const canvas=target.querySelector('canvas')
        canvas.width=canvas.height=1
        continue
      }
      render(target)
    }
  },{root:$('thumbs'),rootMargin:'250px'})
  async function render(button){
    const marker={cancel(){}}
    jobs.set(button,marker)
    try{
      const page=await doc.getPage(+button.dataset.page)
      if(jobs.get(button)!==marker)return
      const base=page.getViewport({scale:1})
      const viewport=page.getViewport({scale:Math.min(264/base.width,440/base.height)})
      const canvas=button.querySelector('canvas')
      canvas.width=Math.ceil(viewport.width)
      canvas.height=Math.ceil(viewport.height)
      canvas.style.aspectRatio=base.width+'/'+base.height
      const task=page.render({canvas,viewport})
      jobs.set(button,task)
      await task.promise
      if(jobs.get(button)===task)jobs.delete(button)
    }catch(err){
      if(err.name!=='RenderingCancelledException')button.title='缩略图不可用，点击跳转到该页'
    }
  }
  for(let i=1;i<=doc.numPages;i++){
    const button=document.createElement('button'),canvas=document.createElement('canvas')
    button.dataset.page=i
    button.onclick=()=>jump(i)
    canvas.width=canvas.height=1
    canvas.style.aspectRatio='1/1.414'
    button.append(canvas,'第 '+i+' 页')
    $('thumbs').append(button)
    thumbnailButtons.push(button)
    observer.observe(button)
  }
}
function showPages(enabled){
  $('chapters').setAttribute('aria-pressed',String(!enabled))
  $('pages').setAttribute('aria-pressed',String(enabled))
  $('thumbs').hidden=!enabled
  $('outline').hidden=enabled
  if(enabled)setupThumbs()
  if(ready)updatePosition(viewer.currentPageNumber)
}
$('chapters').onclick=()=>showPages(false)
$('pages').onclick=()=>showPages(true)

function updateZoom(scale){
  $('scale').options[0].textContent=Math.round(scale*100)+'%'
  $('scale').value='custom'
  $('fit').setAttribute('aria-pressed',String(fit==='page-width'))
  $('minus').disabled=scale<=0.1
  $('plus').disabled=scale>=5
}
function setZoom(value){
  if(!ready)return
  fit=value==='page-fit'||value==='page-width'?value:null
  viewer.currentScaleValue=value
  updateZoom(viewer.currentScale)
}
function step(dir){
  if(!ready)return
  fit=null
  if(dir>0)viewer.increaseScale()
  else viewer.decreaseScale()
  updateZoom(viewer.currentScale)
}
$('prev').onclick=()=>jump(viewer.currentPageNumber-1)
$('next').onclick=()=>jump(viewer.currentPageNumber+1)
pageInput.onfocus=()=>pageInput.select()
pageInput.onkeydown=e=>{
  if(e.key==='Enter')pageInput.blur()
  if(e.key==='Escape'){pageInput.value=viewer.currentPageNumber;pageInput.blur()}
}
pageInput.onblur=()=>{
  const n=Number(pageInput.value)
  if(n!==viewer.currentPageNumber)jump(n)
  pageInput.value=viewer.currentPageNumber
}
$('minus').onclick=()=>step(-1)
$('plus').onclick=()=>step(1)
$('fit').onclick=()=>setZoom('page-width')
$('scale').onchange=e=>setZoom(e.target.value)
function updateFindUI({state,matchesCount,rawQuery}={}){
  findClear.hidden=!findInput.value.length
  if(!findOpen)return
  const activeQuery=findInput.value.trim()
  if(!activeQuery){
    findTotal=0;lastFindState=null
    findStatus.textContent='';findStatus.removeAttribute('data-state')
    findWrap.classList.remove('notFound')
    findPrev.disabled=findNext.disabled=true
    return
  }
  if(typeof rawQuery==='string'&&rawQuery.trim()!==activeQuery)return
  if(state!==undefined)lastFindState=state
  const total=matchesCount?.total||0
  const current=matchesCount?.current||0
  findTotal=total
  if(lastFindState===FindState.NOT_FOUND){
    findStatus.textContent='无结果'
    findStatus.dataset.state='not-found'
    findStatus.title=''
    findWrap.classList.add('notFound')
    findPrev.disabled=findNext.disabled=true
  }else if(total>0){
    findStatus.textContent=current+' / '+total
    findStatus.dataset.state=lastFindState===FindState.WRAPPED?'wrapped':'found'
    findStatus.title=lastFindState===FindState.WRAPPED?'已到达文末或文首，循环继续查找':''
    findWrap.classList.remove('notFound')
    findPrev.disabled=findNext.disabled=false
  }else if(lastFindState===FindState.PENDING){
    findStatus.textContent='搜索中…'
    findStatus.dataset.state='pending'
    findStatus.title=''
    findWrap.classList.remove('notFound')
    findPrev.disabled=findNext.disabled=true
  }else{
    findStatus.textContent=''
    findStatus.removeAttribute('data-state')
    findStatus.title=''
    findWrap.classList.remove('notFound')
    findPrev.disabled=findNext.disabled=true
  }
}
function dispatchFind(type,findPrevious=false){
  if(!ready)return
  const rawQuery=findInput.value
  const trimmed=rawQuery.trim()
  findClear.hidden=!rawQuery.length
  if(!trimmed){
    findTotal=0;lastFindState=null
    findStatus.textContent='';findStatus.removeAttribute('data-state');findStatus.title=''
    findWrap.classList.remove('notFound')
    findPrev.disabled=findNext.disabled=true
    bus.dispatch('find',{
      source:findBar,type:'again',query:'',
      caseSensitive:false,entireWord:false,highlightAll:true,
      findPrevious:false,matchDiacritics:false
    })
    bus.dispatch('findbarclose',{source:findBar})
    return
  }
  bus.dispatch('find',{
    source:findBar,type,query:trimmed,
    caseSensitive:false,entireWord:false,highlightAll:true,
    findPrevious,matchDiacritics:false
  })
}
function openFind(){
  if(!ready)return
  const wasOpen=findOpen
  findOpen=true
  findBar.hidden=false
  $('findBtn').setAttribute('aria-expanded','true')
  findClear.hidden=!findInput.value.length
  const activeQuery=findInput.value.trim()
  if(!wasOpen&&activeQuery){
    if(lastFindState===FindState.PENDING){
      dispatchFind('')
    }else if(finder.state?.query===activeQuery&&lastFindState!==FindState.NOT_FOUND&&findTotal>0){
      bus.dispatch('find',{
        source:findBar,type:'highlightallchange',query:activeQuery,
        caseSensitive:false,entireWord:false,highlightAll:true,
        findPrevious:false,matchDiacritics:false
      })
    }
  }
  findInput.focus()
  findInput.select()
}
function closeFind(){
  if(!findOpen)return
  findOpen=false
  findBar.hidden=true
  $('findBtn').setAttribute('aria-expanded','false')
  bus.dispatch('findbarclose',{source:findBar})
  container.focus({preventScroll:true})
}
$('findBtn').onclick=()=>{
  if(!ready)return
  if(findOpen)closeFind()
  else openFind()
}
findInput.addEventListener('compositionstart',()=>{composing=true})
findInput.addEventListener('compositionend',()=>{
  composing=false
  dispatchFind('')
})
findInput.addEventListener('input',e=>{
  findClear.hidden=!findInput.value.length
  if(e.isComposing||composing)return
  dispatchFind('')
})
findInput.addEventListener('keydown',e=>{
  if(e.isComposing||composing||e.keyCode===229)return
  // A toolbar click can leave focus in search. Let the topmost overlay handle Esc first.
  if(e.key==='Escape'&&(exportCtrl?.isOpen()||bilingualCtrl?.isGlossaryOpen()||annoCtrl?.isTranslateOpen()||annoCtrl?.isSelectionOpen()))return
  if(e.key==='Enter'){
    e.preventDefault()
    if(findInput.value.trim())dispatchFind('again',e.shiftKey)
  }else if(e.key==='Escape'){
    e.preventDefault()
    e.stopPropagation()
    closeFind()
  }
})
findPrev.onclick=()=>{if(findInput.value.trim())dispatchFind('again',true)}
findNext.onclick=()=>{if(findInput.value.trim())dispatchFind('again',false)}
findClear.onclick=()=>{
  findInput.value=''
  dispatchFind('')
  findInput.focus()
}
$('findClose').onclick=closeFind
$('restart').onclick=()=>{
  if(!ready)return
  pendingRestore=null
  pendingRestartSave=false
  chosenChapter=null
  scrollToPageOffset(1,0)
  dismiss()
  container.focus({preventScroll:true})
  moveSeq++
  userMoved=true
  flushSave(false,true,{page:1,offset:0})
}
// Coalesce drag events so PDF.js can finish drawing its text and link layers.
let resizeTimer
function refitReader(){
  if(!ready)return
  const update=()=>{
    if(fit)setZoom(fit)
    viewer.update()
  }
  if(!userMoved)withRestoring(update,1)
  else update()
}
const resize=new ResizeObserver(()=>{
  clearTimeout(resizeTimer)
  if(ready)resizeTimer=setTimeout(refitReader,100)
})
resize.observe(container)
container.addEventListener('scroll',()=>{
  if(!ready||isRestoring())return
  scheduleSave(500)
},{passive:true})
for(const evt of ['wheel','pointerdown','touchstart']){
  container.addEventListener(evt,()=>{pendingRestore=null},{passive:true})
}
function flushAllOnLeave(keepalive=true){
  flushSave(keepalive)
  return annoCtrl ? annoCtrl.flushAll(keepalive) : {safe:true}
}
window.addEventListener('beforeunload',e=>{
  const res=flushAllOnLeave(true)
  if((res&&!res.safe)||bilingualCtrl?.isJobRunning()||summaryCtrl?.isGenerating()||summaryCtrl?.hasDraft()){
    e.preventDefault()
    e.returnValue=''
  }
})
window.addEventListener('pagehide',()=>flushAllOnLeave(true))
document.addEventListener('visibilitychange',()=>{
  if(document.visibilityState==='hidden')flushAllOnLeave(true)
})
async function fullscreen(){
  try{
    if(document.fullscreenElement)await document.exitFullscreen()
    else await document.documentElement.requestFullscreen()
  }catch{
    $('fullscreen').title='浏览器未允许全屏，请使用 F11'
    $('loading').textContent=$('fullscreen').title
    $('loading').hidden=false
    setTimeout(()=>$('loading').hidden=true,3000)
  }
}
$('fullscreen').onclick=fullscreen
document.onfullscreenchange=()=>{
  const on=!!document.fullscreenElement
  $('fullscreen').title=on?'退出全屏（Esc）':'全屏阅读（F）'
  $('fullscreen').setAttribute('aria-label',on?'退出全屏':'全屏阅读')
  $('fullscreen').querySelector('path').setAttribute('d',on?'M9 4v5H4m11-5v5h5M9 20v-5H4m11 5v-5h5':'M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5')
}
document.onkeydown=e=>{
  if(e.isComposing||e.keyCode===229)return
  if(exportCtrl?.isOpen()){
    if(e.key==='Escape'&&!(e.ctrlKey||e.metaKey||e.altKey)){
      e.preventDefault()
      exportCtrl.close()
    }
    return
  }
  if((e.ctrlKey||e.metaKey)&&e.shiftKey&&!e.altKey&&e.key.toLowerCase()==='e'){
    if(!bilingualCtrl?.isGlossaryOpen()){
      e.preventDefault()
      exportCtrl.open()
    }
    return
  }
  if(ready&&(e.ctrlKey||e.metaKey)&&!e.altKey&&e.key.toLowerCase()==='f'){
    e.preventDefault()
    openFind()
    return
  }
  if(ready&&(e.ctrlKey||e.metaKey)&&!e.altKey&&e.key.toLowerCase()==='s'){
    if((e.target instanceof Element&&notesPanel.contains(e.target))||annoCtrl?.hasUnsaved()){
      e.preventDefault()
      annoCtrl?.flushAll(false,true)
      return
    }
  }
  if(!ready)return
  const inEditable=e.target instanceof Element&&Boolean(e.target.closest('input,select,textarea,[contenteditable]'))
  if(e.key==='Escape'&&!(e.ctrlKey||e.metaKey||e.altKey)){
    if(bilingualCtrl?.isGlossaryOpen()){
      e.preventDefault()
      bilingualCtrl.closeGlossary()
      return
    }
    if(annoCtrl?.isTranslateOpen()){
      e.preventDefault()
      annoCtrl.closeTranslate()
      return
    }
    if(annoCtrl?.isSelectionOpen()){
      e.preventDefault()
      annoCtrl.hideSelection()
      return
    }
    if(inEditable){
      if(findOpen&&findBar.contains(e.target)){
        e.preventDefault()
        closeFind()
      }
      return
    }
    if(findOpen&&!(sideOpen&&narrow.matches||(infoOpen||notesOpen||bilingualOpen||summaryOpen)&&overlayInfo.matches)){
      e.preventDefault()
      closeFind()
      return
    }
  }
  if(e.ctrlKey||e.metaKey||e.altKey)return
  if(inEditable)return
  if(bilingualCtrl?.isGlossaryOpen())return
  const commands={
    ArrowLeft:()=>jump(viewer.currentPageNumber-1),ArrowRight:()=>jump(viewer.currentPageNumber+1),
    Home:()=>jump(1),End:()=>jump(doc.numPages),'+':()=>step(1),'=':()=>step(1),'-':()=>step(-1),
    f:fullscreen,F:fullscreen,Escape:dismiss
  }
  if(Object.hasOwn(commands,e.key)){e.preventDefault();commands[e.key]()}
}

function applyPanelHash(hash = location.hash, { applyPage = false } = {}) {
  const { page, panel, annotationId } = parseHashTarget(hash)
  if (applyPage && page !== null && doc && page >= 1 && page <= doc.numPages) {
    pendingRestore = null
    chosenChapter = null
    withRestoring(() => scrollToPageOffset(page, 0), 2)
  }
  if (panel === 'summary') summaryCtrl?.openPanel('summary')
  else if (panel === 'import') summaryCtrl?.openPanel('import')
  else if (panel === 'qa') summaryCtrl?.openPanel('qa')
  else if (panel === 'note') annoCtrl?.openPanel('free')
  else if (panel === 'annotations' || panel === 'annos') {
    annoCtrl?.openPanel('annos', { annotationId, alignPage: page })
  }
}
window.addEventListener('hashchange', () => {
  if (ready) applyPanelHash(location.hash, { applyPage: true })
})

async function start(){
  const response=await fetch('/document/'+key)
  if(!response.ok)throw Error('未找到这篇论文，请返回论文库重新选择。')
  const paper=await response.json()
  if(paper.position&&Number.isInteger(paper.position.page)){
    const rawOff=typeof paper.position.offset==='number'&&Number.isFinite(paper.position.offset)?paper.position.offset:0
    savedPos={page:paper.position.page,offset:Math.min(1,Math.max(0,Math.round(rawOff*10000)/10000))}
    lastSaved={...savedPos}
  }
  pdfjs.GlobalWorkerOptions.workerSrc='/assets/pdfjs/build/pdf.worker.min.mjs'
  viewer=new PDFViewer({
    container,viewer:$('viewer'),eventBus:bus,linkService:links,findController:finder,
    annotationEditorMode:pdfjs.AnnotationEditorType.DISABLE,
    annotationMode:pdfjs.AnnotationMode.ENABLE,
    imageResourcesPath:'/assets/pdfjs/web/images/'
  })
  links.setViewer(viewer)
  const task=pdfjs.getDocument({
    url:raw,cMapUrl:'/assets/pdfjs/cmaps/',cMapPacked:true,
    standardFontDataUrl:'/assets/pdfjs/standard_fonts/',wasmUrl:'/assets/pdfjs/wasm/',
    iccUrl:'/assets/pdfjs/iccs/',isEvalSupported:false,rangeChunkSize:262144
  })
  task.onProgress=({loaded,total})=>{
    if(total)$('loading').textContent='正在加载 PDF · '+Math.min(100,Math.round(loaded/total*100))+'%'
  }
  doc=await task.promise
  showInfo(paper)
  drawOutline(paper.outline||[])
  $('total').textContent=doc.numPages
  bus.on('pagesinit',()=>{
    ready=true
    $('pager').disabled=$('zoom').disabled=$('findBtn').disabled=$('notesBtn').disabled=$('restart').disabled=false
    $('modeOriginalBtn').disabled=$('modeBilingualBtn').disabled=$('glossaryBtn').disabled=$('summaryBtn').disabled=false
    withRestoring(()=>{
      setZoom('page-width')
      let targetPage=1,targetOffset=0
      if(explicitPage!==null&&explicitPage>=1&&explicitPage<=doc.numPages){
        targetPage=explicitPage
        targetOffset=0
      }else if(savedPos&&savedPos.page>=1&&savedPos.page<=doc.numPages){
        targetPage=savedPos.page
        targetOffset=savedPos.offset
      }
      pendingRestore=targetOffset>0?{page:targetPage,offset:targetOffset}:null
      scrollToPageOffset(targetPage,targetOffset)
      if(!chapters.length||!$('thumbs').hidden)showPages(true)
      requestAnimationFrame(()=>{
        if(pendingRestore&&viewer.currentPageNumber===pendingRestore.page){
          withRestoring(()=>scrollToPageOffset(pendingRestore.page,pendingRestore.offset),1)
        }
      })
    },2)
    applyPanelHash()
  })
  bus.on('pagechanging',({pageNumber})=>{
    updatePosition(pageNumber)
    if(!isRestoring())scheduleSave(400)
  })
  bus.on('scalechanging',({scale,presetValue})=>{
    fit=['page-width','page-fit'].includes(presetValue)?presetValue:null
    updateZoom(scale)
  })
  bus.on('pagerendered',({error,pageNumber})=>{
    $('loading').hidden=true
    if(error&&pageNumber===viewer.currentPageNumber){
      fail('该页渲染失败，可尝试打开原始 PDF。')
    }else{
      if(!error){
        renderOk=true
        if(pendingRestore&&pageNumber===pendingRestore.page){
          const target=pendingRestore
          pendingRestore=null
          withRestoring(()=>scrollToPageOffset(target.page,target.offset),1)
        }
        if(pendingRestartSave&&pageNumber===1){
          pendingRestartSave=false
          if(!userMoved&&viewer.currentPageNumber===1){
            moveSeq++
            userMoved=true
            flushSave(false,true,{page:1,offset:0})
          }
        }
        if(userMoved&&!isRestoring()&&!saveTimer&&inFlightCount===0)scheduleSave(400)
      }
      if(pageNumber===viewer.currentPageNumber)$('problem').hidden=true
    }
  })
  bus.on('updatefindcontrolstate',({state,matchesCount,rawQuery})=>updateFindUI({state,matchesCount,rawQuery}))
  bus.on('updatefindmatchescount',({matchesCount})=>updateFindUI({matchesCount}))
  annoCtrl=initAnnotations({
    key,
    token,
    viewer,
    doc,
    bus,
    container,
    surface:$('surface'),
    viewerEl:$('viewer'),
    jumpToPageOffset(page,offset=0){
      if(!ready||!Number.isInteger(page)||page<1||page>doc.numPages)return
      pendingRestore=null
      chosenChapter=null
      scrollToPageOffset(page,offset)
      if(!isRestoring())scheduleSave(300)
    },
    alignPageOffset(page,offset=0){
      if(!ready||!Number.isInteger(page)||page<1||page>doc.numPages||userMoved)return
      const clamped=Math.min(1,Math.max(0,offset))
      if(clamped<=0)return
      const pv=viewer.getPageView(page-1)
      const alreadyRendered=Boolean(pv&&(pv.renderingState===3||(pv.div?.querySelector('canvas')&&pv.div.clientHeight>0)))
      if(!alreadyRendered)pendingRestore={page,offset:clamped}
      withRestoring(()=>{
        scrollToPageOffset(page,clamped)
        if(viewer.currentPageNumber!==page)scrollToPageOffset(page,0)
      },2)
    },
    openNotesPanel(){
      notesOpen=true
      infoOpen=false
      bilingualOpen=false
      summaryOpen=false
      if(narrow.matches)sideOpen=false
      panelLayout()
    },
    isNotesOpen:()=>notesOpen,
    onDismissOverlays:dismiss,
    onQuickAddTerm(prefill){
      bilingualCtrl?.openGlossary(prefill)
    },
  })
  bilingualCtrl=initBilingual({
    key,
    token,
    viewer,
    doc,
    bus,
    container,
    viewerEl:$('viewer'),
    jumpToPageOffset(page,offset=0){
      if(!ready||!Number.isInteger(page)||page<1||page>doc.numPages)return
      pendingRestore=null
      chosenChapter=null
      scrollToPageOffset(page,offset)
      if(!isRestoring())scheduleSave(300)
    },
    alignPageOffset(page,offset=0){
      if(!ready||!Number.isInteger(page)||page<1||page>doc.numPages||userMoved)return
      const clamped=Math.min(1,Math.max(0,offset))
      if(clamped<=0)return
      const pv=viewer.getPageView(page-1)
      const alreadyRendered=Boolean(pv&&(pv.renderingState===3||(pv.div?.querySelector('canvas')&&pv.div.clientHeight>0)))
      if(!alreadyRendered)pendingRestore={page,offset:clamped}
      withRestoring(()=>{
        scrollToPageOffset(page,clamped)
        if(viewer.currentPageNumber!==page)scrollToPageOffset(page,0)
      },2)
    },
    openBilingualPanel(){
      bilingualOpen=true
      infoOpen=false
      notesOpen=false
      summaryOpen=false
      if(narrow.matches)sideOpen=false
      panelLayout()
    },
    closeBilingualPanel(){
      bilingualOpen=false
      panelLayout()
    },
    isBilingualOpen:()=>bilingualOpen,
    onDismissOverlays:dismiss,
  })
  summaryCtrl=initSummary({
    key,
    token,
    doc,
    onOutline(items){
      // Preserve navigation on PDFs without native bookmarks.
      if(chapters.length || !Array.isArray(items) || !items.length)return
      $('outline').replaceChildren()
      drawOutline(items.map(item=>[item.level,item.title,item.page]))
      if(ready)updatePosition(viewer.currentPageNumber)
    },
    jumpToPageOffset(page,offset=0){
      if(!ready||!Number.isInteger(page)||page<1||page>doc.numPages)return
      pendingRestore=null
      chosenChapter=null
      scrollToPageOffset(page,offset)
      if(!isRestoring())scheduleSave(300)
    },
    alignPageOffset(page,offset=0){
      if(!ready||!Number.isInteger(page)||page<1||page>doc.numPages||userMoved)return
      const clamped=Math.min(1,Math.max(0,offset))
      if(clamped<=0)return
      const pv=viewer.getPageView(page-1)
      const alreadyRendered=Boolean(pv&&(pv.renderingState===3||(pv.div?.querySelector('canvas')&&pv.div.clientHeight>0)))
      if(!alreadyRendered)pendingRestore={page,offset:clamped}
      withRestoring(()=>{
        scrollToPageOffset(page,clamped)
        if(viewer.currentPageNumber!==page)scrollToPageOffset(page,0)
      },2)
    },
    openSummaryPanel(){
      summaryOpen=true
      infoOpen=false
      notesOpen=false
      bilingualOpen=false
      if(narrow.matches)sideOpen=false
      panelLayout()
    },
    closeSummaryPanel(){
      summaryOpen=false
      panelLayout()
    },
    isSummaryOpen:()=>summaryOpen,
    onDismissOverlays:dismiss,
  })
  links.setDocument(doc)
  viewer.setDocument(doc)
}
start().catch(error=>{
  console.error(error)
  $('title').textContent='无法加载论文'
  fail(error.name==='PasswordException'?'此 PDF 受密码保护，请在原始 PDF 中输入密码。':'请检查文件是否完整，或返回论文库重新打开。')
})
