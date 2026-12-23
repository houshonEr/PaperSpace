// Shared between the library grid and the PDF reader's flex layout.
const clamp = (n, min, max) => Math.min(max, Math.max(min, n))

export function initSplitters(host, leftPanel, rightPanels, library = false) {
  const leftMin = library ? 160 : 178
  const rightMin = panel => library ? 290 : panel.id === 'info' ? 230 : 300
  const prefix = library ? 'library-width-' : 'reader-width-'
  const preferred = new Map()
  for (const panel of [leftPanel, ...rightPanels]) {
    const n = Number(localStorage.getItem(prefix + panel.id))
    if (n > 0) preferred.set(panel, n)
  }
  let drag = null

  function splitter(side, name, sign) {
    const el = document.createElement('div')
    el.className = 'ps-splitter'
    el.dataset.side = side
    el.tabIndex = 0
    el.setAttribute('role', 'separator')
    el.setAttribute('aria-orientation', 'vertical')
    el.setAttribute('aria-label', name)
    el.title = '拖动调整宽度，双击恢复默认'
    host.append(el)
    const state = {el, sign}
    function save() {
      preferred.set(state.panel, state.width)
      localStorage.setItem(prefix + state.panel.id, state.width)
    }
    function adjust(width) {
      preferred.set(state.panel, clamp(Math.round(width), state.min, state.max))
      layout(state)
    }
    el.onpointerdown = event => {
      if (event.button !== 0 || drag) return
      event.preventDefault()
      el.setPointerCapture(event.pointerId)
      drag = {id:event.pointerId, state, x:event.clientX, width:state.width}
      el.classList.add('dragging')
      document.body.classList.add('ps-resizing')
    }
    el.onpointermove = event => {
      if (drag?.id === event.pointerId && drag.state === state) {
        adjust(drag.width + sign * (event.clientX - drag.x))
      }
    }
    el.onlostpointercapture = event => {
      if (drag?.id !== event.pointerId || drag.state !== state) return
      save()
      drag = null
      el.classList.remove('dragging')
      document.body.classList.remove('ps-resizing')
    }
    function reset() {
      preferred.delete(state.panel)
      localStorage.removeItem(prefix + state.panel.id)
      layout()
    }
    el.ondblclick = reset
    el.onkeydown = e => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight' && e.key !== 'Enter') return
      e.preventDefault()
      e.stopPropagation()
      if (e.key === 'Enter') return reset()
      adjust(state.width + sign * (e.key === 'ArrowRight' ? 1 : -1) * (e.shiftKey ? 40 : 10))
      save()
    }
    return state
  }
  const left = splitter('left', '调整左栏宽度', 1)
  const right = splitter('right', '调整右栏宽度', -1)

  function position(state, panel, width, min, max, overlay) {
    const {el} = state
    el.hidden = !panel
    if (!panel) return
    Object.assign(state, {panel, width, min, max})
    el.style[el.dataset.side] = width + 'px'
    el.classList.toggle('floating', overlay)
    el.setAttribute('aria-controls', panel.id)
    el.setAttribute('aria-valuenow', width)
    el.setAttribute('aria-valuemin', min)
    el.setAttribute('aria-valuemax', max)
    el.setAttribute('aria-valuetext', width + ' 像素')
  }

  function layout(changing) {
    const total = host.clientWidth
    const l = !leftPanel.hidden && (!library || total > 720) ? leftPanel : null
    const r = library ? (total > 960 ? rightPanels[0] : null) : rightPanels.find(p => !p.hidden)
    const lFloat = !library && total <= 840
    const rFloat = !library && total <= 1100
    // Read natural widths from CSS, so default sizes still follow media queries.
    if (library) host.style.gridTemplateColumns = ''
    else if (!changing) {
      if (l) l.style.width = ''
      if (r) r.style.width = ''
    }
    const room = Math.max(0, total - (library ? 418 : 400))
    const minL = l ? Math.min(leftMin, total - 22) : 0
    const minR = r ? Math.min(rightMin(r), total - 22) : 0
    const maxL = lFloat ? total - 22 : room
    const maxR = rFloat ? total - 22 : room
    const shared = !!(l && r && !lFloat && !rFloat)
    let lw = l ? clamp(preferred.get(l) || l.offsetWidth, minL, maxL) : 0
    let rw = r ? clamp(preferred.get(r) || r.offsetWidth, minR, maxR) : 0
    if (shared) {
      if (changing === right) lw = left.width
      if (changing === left) rw = right.width
      lw = Math.min(lw, room - minR)
      rw = Math.min(rw, room - lw)
    }
    if (library) {
      if (l) host.style.gridTemplateColumns = lw + 'px minmax(0, 1fr)' + (r ? ' ' + rw + 'px' : '')
    } else {
      if (l) l.style.width = lw + 'px'
      if (r) r.style.width = rw + 'px'
    }
    position(left, l, lw, minL, shared ? room - rw : maxL, lFloat)
    position(right, r, rw, minR, shared ? room - lw : maxR, rFloat)
  }
  new ResizeObserver(() => layout()).observe(host)
  layout()
  return () => layout()
}

const grid = document.querySelector('.shell')
if (grid) initSplitters(grid, document.getElementById('librarySidebar'), [document.getElementById('detail')], true)
