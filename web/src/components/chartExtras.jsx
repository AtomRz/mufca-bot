import React, { useCallback, useEffect, useRef, useState } from 'react'
import { LineStyle } from 'lightweight-charts'
import { api } from '../api'

// Pieces shared by the main chart and the TA chart: the hovered-candle O/H/L/C box and the user's
// horizontal lines (add / drag / type a price / colour / title / style / width). VISUAL ONLY:
// nothing here feeds the signal path. Lines are stored per pair (/api/chart-lines), so a line drawn
// on one chart shows up on the other.

export const MAX_USER_LINES = 20
export const LINE_STYLES = { solid: LineStyle.Solid, dashed: LineStyle.Dashed, dotted: LineStyle.Dotted }
export const newLineId = () => Math.random().toString(36).slice(2, 10)
export const roundPrice = (p) => Number(Number(p).toPrecision(8))

// price text box of a user line: type a number, Enter / leaving the box moves the line there
export function PriceInput({ value, onCommit }) {
  const [text, setText] = useState(String(roundPrice(value)))
  useEffect(() => { setText(String(roundPrice(value))) }, [value])
  const commit = () => {
    const v = Number(String(text).replace(',', '.'))
    if (Number.isFinite(v) && v > 0) {
      if (roundPrice(v) !== roundPrice(value)) onCommit(roundPrice(v))
    } else {
      setText(String(roundPrice(value)))
    }
  }
  return (
    <input
      className="line-price-input" type="text" inputMode="decimal" value={text}
      onChange={(e) => setText(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur() }}
    />
  )
}

// short free-text label of a user line (shown on the price axis); Enter / leaving the box saves it
export function LineTitleInput({ value, onCommit, placeholder }) {
  const [text, setText] = useState(value || '')
  useEffect(() => { setText(value || '') }, [value])
  const commit = () => { if (text.trim() !== (value || '')) onCommit(text.trim()) }
  return (
    <input
      className="line-title-input" type="text" maxLength={32} value={text} placeholder={placeholder}
      onChange={(e) => setText(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur() }}
    />
  )
}

// colour square of a user line: click it to pick a colour (saved shortly after the last change)
export function LineColorSwatch({ value, onCommit, label }) {
  const [color, setColor] = useState(value)
  const timer = useRef(null)
  useEffect(() => { setColor(value) }, [value])
  useEffect(() => () => clearTimeout(timer.current), [])
  const change = (v) => {
    setColor(v)
    clearTimeout(timer.current)
    timer.current = setTimeout(() => onCommit(v), 500)
  }
  return (
    <label className="line-color" style={{ background: color }} title={label}>
      <input
        type="color" value={color} aria-label={label}
        onChange={(e) => change(e.target.value)}
        onBlur={() => { clearTimeout(timer.current); if (color !== value) onCommit(color) }}
      />
    </label>
  )
}

const fmtPx = (p) => {
  const d = Math.abs(p) >= 100 ? 2 : Math.abs(p) >= 1 ? 4 : 6
  return p.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d })
}

// Hovered candle's open / high / low / close (+ the candle's % change) written straight into the DOM
// box `elRef`, so a mouse move never re-renders the panel. The box hides when the crosshair is off
// the candles (or on a gap with no bar). Returns the unsubscribe function.
export function attachOhlcBox(chart, series, elRef) {
  const onMove = (param) => {
    const el = elRef.current
    if (!el) return
    const bar = param && param.seriesData ? param.seriesData.get(series) : null
    if (!bar || bar.open === undefined) { el.style.display = 'none'; return }
    const up = bar.close >= bar.open
    const chg = bar.open ? ((bar.close - bar.open) / bar.open) * 100 : 0
    el.textContent = ''
    for (const [k, v] of [['O', bar.open], ['H', bar.high], ['L', bar.low], ['C', bar.close]]) {
      const sp = document.createElement('span')
      sp.className = 'ohlc-cell'
      const lab = document.createElement('b')
      lab.textContent = k
      sp.append(lab, fmtPx(v))
      el.appendChild(sp)
    }
    const ch = document.createElement('span')
    ch.className = 'ohlc-cell ' + (up ? 'ohlc-up' : 'ohlc-down')
    ch.textContent = (chg >= 0 ? '+' : '') + chg.toFixed(2) + '%'
    el.appendChild(ch)
    el.style.display = 'flex'
  }
  chart.subscribeCrosshairMove(onMove)
  return () => { try { chart.unsubscribeCrosshairMove(onMove) } catch (_) { /* chart already removed */ } }
}

// The user's lines of one pair on a chart whose candle series lives in seriesRef.current.candle.
// Returns { lines, error, add(price), patch(id, fields), remove(id) }; call it AFTER the effect that
// creates the chart. defaultColor is used for lines without their own colour.
export function useUserLines({ ticker, containerRef, chartRef, seriesRef, lastEvent, defaultColor }) {
  const [lines, setLines] = useState([]) // [{ id, price, color?, title?, style?, width? }]
  const [error, setError] = useState(null)
  const linesRef = useRef([])
  linesRef.current = lines
  const plRef = useRef({})        // id -> lightweight-charts price line
  const draggingRef = useRef(false)

  const fetchLines = useCallback(() => {
    if (!ticker) return
    api.getChartLines(ticker).then((r) => { if (!draggingRef.current) setLines(r.lines || []) }).catch(() => {})
  }, [ticker])
  useEffect(() => {
    setLines([]) // never show another pair's lines while the new ones load
    fetchLines()
  }, [fetchLines])
  // another dashboard / device / the other chart changed this pair's lines
  useEffect(() => {
    if (lastEvent?.type === 'chart_lines' && lastEvent.ticker === ticker) fetchLines()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastEvent])

  const persist = useCallback((next) => {
    setLines(next)
    setError(null)
    api.setChartLines(ticker, next).catch((e) => { setError(e.message); fetchLines() })
  }, [ticker, fetchLines])
  const persistRef = useRef(persist)
  persistRef.current = persist

  const add = (price) => {
    if (linesRef.current.length >= MAX_USER_LINES || !price) return
    persist([...linesRef.current, { id: newLineId(), price: roundPrice(price) }])
  }
  // patch one line's fields; reads the latest list so a delayed save never reverts a newer change
  const patch = (id, fields) => persistRef.current(linesRef.current.map((l) => (l.id === id ? { ...l, ...fields } : l)))
  const remove = (id) => persist(linesRef.current.filter((l) => l.id !== id))

  // keep the chart's price lines in step with the list
  useEffect(() => {
    const candle = seriesRef.current.candle
    if (!candle) return
    const pls = plRef.current
    for (const id of Object.keys(pls)) {
      if (!lines.some((l) => l.id === id)) {
        try { candle.removePriceLine(pls[id]) } catch (_) { /* already gone */ }
        delete pls[id]
      }
    }
    for (const l of lines) {
      const opts = {
        price: l.price, color: l.color || defaultColor, title: l.title || '',
        lineWidth: l.width || 1, lineStyle: LINE_STYLES[l.style] ?? LineStyle.Solid,
      }
      if (pls[l.id]) pls[l.id].applyOptions(opts)
      else pls[l.id] = candle.createPriceLine({ ...opts, axisLabelVisible: true })
    }
  }, [lines, defaultColor])

  // grab a line (mouse or finger) and move it up / down; it stays where it is released
  useEffect(() => {
    const el = containerRef.current
    if (!el) return undefined
    const HIT = 8 // px around the line that grabs it
    let drag = null
    const topOf = () => el.getBoundingClientRect().top
    const lineAt = (y) => {
      const candle = seriesRef.current.candle
      if (!candle) return null
      let best = null
      let bestD = HIT + 1
      for (const l of linesRef.current) {
        const py = candle.priceToCoordinate(l.price)
        if (py == null) continue
        const d = Math.abs(py - y)
        if (d < bestD) { best = l; bestD = d }
      }
      return best
    }
    const inPlot = (clientX) => {
      let axisW = 60
      try { axisW = chartRef.current.priceScale('right').width() || 60 } catch (_) { /* default */ }
      return clientX - el.getBoundingClientRect().left < el.clientWidth - axisW // not on the price axis
    }
    const begin = (clientX, clientY, ev, isTouch) => {
      if (!inPlot(clientX)) return
      const l = lineAt(clientY - topOf())
      if (!l) return
      drag = { id: l.id, price: l.price, moved: false }
      draggingRef.current = true
      chartRef.current?.applyOptions({ handleScroll: false, handleScale: false })
      ev.stopPropagation() // the chart itself must not start panning
      if (ev.cancelable) ev.preventDefault()
      if (isTouch) window.AndroidChartBridge?.setChartTouching?.(true) // keep pull-to-refresh off
    }
    const move = (clientY, ev) => {
      if (!drag) return
      const p = seriesRef.current.candle?.coordinateToPrice(clientY - topOf())
      if (p == null || !Number.isFinite(p) || p <= 0) return
      drag.price = roundPrice(p)
      drag.moved = true
      plRef.current[drag.id]?.applyOptions({ price: drag.price })
      if (ev.cancelable) ev.preventDefault()
    }
    const end = () => {
      if (!drag) return
      const d = drag
      drag = null
      draggingRef.current = false
      try { chartRef.current?.applyOptions({ handleScroll: true, handleScale: true }) } catch (_) { /* chart gone */ }
      if (d.moved) persistRef.current(linesRef.current.map((l) => (l.id === d.id ? { ...l, price: d.price } : l)))
    }
    const onMouseDown = (e) => { if (e.button === 0) begin(e.clientX, e.clientY, e, false) }
    const onMouseMove = (e) => {
      if (drag) { move(e.clientY, e); return }
      el.classList.toggle('line-hover', inPlot(e.clientX) && !!lineAt(e.clientY - topOf()))
    }
    const onTouchStart = (e) => { if (e.touches.length === 1) begin(e.touches[0].clientX, e.touches[0].clientY, e, true) }
    const onTouchMove = (e) => { if (drag && e.touches.length) move(e.touches[0].clientY, e) }
    el.addEventListener('mousedown', onMouseDown, true)
    el.addEventListener('touchstart', onTouchStart, { capture: true, passive: false })
    el.addEventListener('mousemove', onMouseMove)
    window.addEventListener('mousemove', onMouseMove)
    window.addEventListener('mouseup', end)
    window.addEventListener('touchmove', onTouchMove, { passive: false })
    window.addEventListener('touchend', end)
    window.addEventListener('touchcancel', end)
    return () => {
      el.removeEventListener('mousedown', onMouseDown, true)
      el.removeEventListener('touchstart', onTouchStart, { capture: true })
      el.removeEventListener('mousemove', onMouseMove)
      window.removeEventListener('mousemove', onMouseMove)
      window.removeEventListener('mouseup', end)
      window.removeEventListener('touchmove', onTouchMove)
      window.removeEventListener('touchend', end)
      window.removeEventListener('touchcancel', end)
    }
  }, [])

  return { lines, error, add, patch, remove }
}

// "+ Line" button (goes inside a `.seg` in the toolbar)
export function AddLineButton({ ul, price, t }) {
  return (
    <button
      onClick={() => ul.add(price)}
      disabled={!price || ul.lines.length >= MAX_USER_LINES}
      title={t('Add a horizontal line at the current price. Drag it up or down, or type a price below.')}
    >
      {t('+ Line')}
    </button>
  )
}

// one editable chip per line (colour, price, title, style, width, delete)
export function UserLineChips({ ul, defaultColor, t }) {
  if (!ul.lines.length) return null
  return (
    <div className="user-lines">
      {ul.lines.map((l) => (
        <span key={l.id} className="user-line-chip">
          <LineColorSwatch value={l.color || defaultColor} onCommit={(v) => ul.patch(l.id, { color: v })} label={t('Line colour')} />
          <PriceInput value={l.price} onCommit={(v) => ul.patch(l.id, { price: v })} />
          <LineTitleInput value={l.title} onCommit={(v) => ul.patch(l.id, { title: v })} placeholder={t('Title')} />
          <select className="line-select" value={l.style || 'solid'} onChange={(e) => ul.patch(l.id, { style: e.target.value })} aria-label={t('Line style')} title={t('Line style')}>
            <option value="solid">───</option>
            <option value="dashed">╌╌╌</option>
            <option value="dotted">┈┈┈</option>
          </select>
          <select className="line-select" value={l.width || 1} onChange={(e) => ul.patch(l.id, { width: Number(e.target.value) })} aria-label={t('Line width')} title={t('Line width')}>
            {[1, 2, 3, 4].map((w) => <option key={w} value={w}>{w} px</option>)}
          </select>
          <button className="chip-x" onClick={() => ul.remove(l.id)} aria-label={t('Delete line')} title={t('Delete line')}>×</button>
        </span>
      ))}
    </div>
  )
}
