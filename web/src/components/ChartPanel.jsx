import React, { useEffect, useRef, useState, useCallback, useMemo } from 'react'
import { createChart, ColorType, LineStyle } from 'lightweight-charts'
import { useTheme } from '../theme'
import { api } from '../api'
import { useI18n } from '../i18n'


const BARS_OPTIONS = [100, 200, 300, 500, 1000, 2000]

function readPref(key, allowed, fallback) {
  try {
    const v = localStorage.getItem(key)
    return v !== null && allowed.map(String).includes(v) ? v : fallback
  } catch { return fallback }
}
function writePref(key, value) {
  try { localStorage.setItem(key, String(value)) } catch { /* private mode: not remembered */ }
}

const TIMEFRAMES = ['1h', '4h']

// timeframe string ('15m', '4h', '1d', ...) -> seconds; null if unknown
function tfSeconds(tf) {
  const m = /^(\d+)([mhdw])$/.exec(String(tf || ''))
  if (!m) return null
  return Number(m[1]) * { m: 60, h: 3600, d: 86400, w: 604800 }[m[2]]
}
// seconds -> 'MM:SS' or 'H:MM:SS'
function fmtCountdown(sec) {
  const h = Math.floor(sec / 3600)
  const mm = String(Math.floor((sec % 3600) / 60)).padStart(2, '0')
  const ss = String(sec % 60).padStart(2, '0')
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`
}

export const DEFAULT_COLORS = {
  frama: '#e8a33d',
  bb: '#7c8797',
  support: '#45d0a5',
  resistance: '#f2637a',
  poc: '#e6c619',
  mfi_line: '#8b93ff',
  mfi_overbought: '#f2637a',
  mfi_oversold: '#45d0a5',
  candle_up: '#45d0a5',
  candle_down: '#f2637a',
  tp_line: '#45d0a5',
  sl_line: '#f2637a',
  signal_long: '#45d0a5',
  signal_short: '#f2637a',
  demand_zone: '#45d0a5',
  supply_zone: '#f2637a',
  // 🆕 market-structure overlay (smc.py) — visual only, same colours as the Discord picture
  smc_bos: '#8ab4f8',
  smc_choch: '#f0f6fc',
  smc_fvg_bull: '#4aa3ff',
  smc_fvg_bear: '#b07cff',
  // 🆕 Nadaraya-Watson envelope on the TA tab (configurable in Settings)
  nwe_upper: '#45d0a5',
  nwe_lower: '#f2637a',
  nwe_mid: '#8b93a1',
  // 🆕 Supertrend on the TA tab (configurable in Settings)
  supertrend_up: '#45d0a5',
  supertrend_down: '#f2637a',
  // 🆕 user-drawn horizontal lines (configurable in Settings)
  user_line: '#4aa3ff',
}

// Colours that can't come from CSS variables (lightweight-charts options and the overlay
// canvas) and must differ between the dark and light themes. Series colours the user
// configures in Settings (candles, FRAMA, zones, ...) are theme-independent.
export const CHART_THEME = {
  dark: {
    text: '#7c8797',
    grid: '#1b222b',
    border: '#232c3a',
    vpBar: 'rgba(110,118,129,0.28)',        // volume-profile bars outside the value area
    label: 'rgba(19,25,34,0.82)',           // backing box of zone labels
    smcLabel: 'rgba(19,25,34,0.75)',        // backing box of BOS / CHoCH labels
    entry: '#dde3ec',                       // entry price line
    choch: null,                            // keep the configured CHoCH colour
  },
  light: {
    text: '#566173',
    grid: '#e8ecf2',
    border: '#d3d9e3',
    vpBar: 'rgba(110,118,129,0.32)',
    label: 'rgba(255,255,255,0.88)',
    smcLabel: 'rgba(255,255,255,0.82)',
    entry: '#1b2330',
    choch: '#1b2330',                       // the near-white default CHoCH colour is invisible on white
  },
}
const DEFAULT_CHOCH = '#f0f6fc'

export function hexToRgba(hex, alpha) {
  const m = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(hex || '')
  if (!m) return hex
  const [r, g, b] = [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)]
  return `rgba(${r},${g},${b},${alpha})`
}

function toLineData(times, values) {
  const out = []
  for (let i = 0; i < times.length; i++) {
    if (values[i] !== null && values[i] !== undefined) {
      out.push({ time: times[i], value: values[i] })
    }
  }
  return out
}

const MAX_USER_LINES = 20
const LINE_STYLES = { solid: LineStyle.Solid, dashed: LineStyle.Dashed, dotted: LineStyle.Dotted }
const newLineId = () => Math.random().toString(36).slice(2, 10)
const roundPrice = (p) => Number(Number(p).toPrecision(8))

// price text box of a user line: type a number, Enter / leaving the box moves the line there
function PriceInput({ value, onCommit }) {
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
function LineTitleInput({ value, onCommit, placeholder }) {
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
function LineColorSwatch({ value, onCommit, label }) {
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

export default function ChartPanel({ pairs, timeframes, lastEvent, colors, ticker, tf, onTickerChange, onTfChange, onLoadingChange }) {
  const { t } = useI18n()
  const { theme } = useTheme()
  const CT = CHART_THEME[theme] || CHART_THEME.dark
  const themeRef = useRef(theme)
  themeRef.current = theme
  // always-current translator for long-lived chart callbacks (canvas draw, price-line titles)
  const tRef = useRef(t)
  tRef.current = t
  const containerRef = useRef(null)
  const chartRef = useRef(null)
  const seriesRef = useRef({})
  const canvasRef = useRef(null) // 🆕 overlay canvas for the volume-profile histogram
  const ohlcRef = useRef(null)   // hovered-candle O/H/L/C box (updated straight in the DOM, no re-render per mouse move)
  const vpDataRef = useRef(null) // 🆕 latest { poc, vah, val, bins } for on-demand redraw
  const zonesDataRef = useRef(null) // 🆕 latest { demand, supply } for on-demand label redraw
  const smcLabelsRef = useRef(null) // 🆕 latest { breaks: [...], fvgs: [...] } label anchors for the SMC overlay
  const lastSelectionKeyRef = useRef(null) // 🆕 only changes on ticker/tf/track change
  // 🆕 remembered per device (localStorage), so leaving the tab / reloading keeps the choice
  const [track, setTrack] = useState(() => readPref('mufca.chartTrack', ['a', 'u'], 'a'))
  const [barsLimit, setBarsLimit] = useState(() => Number(readPref('mufca.chartBars', BARS_OPTIONS, 100)))
  useEffect(() => { writePref('mufca.chartTrack', track) }, [track])
  useEffect(() => { writePref('mufca.chartBars', barsLimit) }, [barsLimit])
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const requestIdRef = useRef(0) // 🆕 to ignore stale responses (race condition fix)

  const C = useMemo(() => ({ ...DEFAULT_COLORS, ...(colors || {}) }), [colors])
  // CHoCH keeps the user's colour; only the untouched near-white default is swapped in the light theme
  const smcChoch = CT.choch && String(C.smc_choch).toLowerCase() === DEFAULT_CHOCH ? CT.choch : C.smc_choch

  // ---- user horizontal lines: add / drag vertically / type a price -----------------------------
  const [userLines, setUserLines] = useState([]) // [{ id, price }] of the current pair
  const userLinesRef = useRef([])
  userLinesRef.current = userLines
  const userLinePlRef = useRef({})   // id -> lightweight-charts price line
  const draggingRef = useRef(false)

  const fetchUserLines = useCallback(() => {
    if (!ticker) return
    api.getChartLines(ticker).then((r) => { if (!draggingRef.current) setUserLines(r.lines || []) }).catch(() => {})
  }, [ticker])
  useEffect(() => {
    setUserLines([]) // never show another pair's lines while the new ones load
    fetchUserLines()
  }, [fetchUserLines])
  // another dashboard / device changed this pair's lines
  useEffect(() => {
    if (lastEvent?.type === 'chart_lines' && lastEvent.ticker === ticker) fetchUserLines()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastEvent])

  const persistLines = useCallback((next) => {
    setUserLines(next)
    api.setChartLines(ticker, next).catch((e) => { setError(e.message); fetchUserLines() })
  }, [ticker, fetchUserLines])
  const persistRef = useRef(persistLines)
  persistRef.current = persistLines

  const addUserLine = () => {
    if (userLines.length >= MAX_USER_LINES) return
    const last = data?.candles?.length ? data.candles[data.candles.length - 1].close : null
    if (!last) return
    persistLines([...userLines, { id: newLineId(), price: roundPrice(last) }])
  }
  // patch one line's fields ({ price } / { color } / { title }); reads the latest list so a delayed save never reverts a newer change
  const patchUserLine = (id, patch) => persistRef.current(userLinesRef.current.map((l) => (l.id === id ? { ...l, ...patch } : l)))
  const removeUserLine = (id) => persistLines(userLines.filter((l) => l.id !== id))

  // keep the chart's price lines in step with the list
  useEffect(() => {
    const candle = seriesRef.current.candle
    if (!candle) return
    const pls = userLinePlRef.current
    for (const id of Object.keys(pls)) {
      if (!userLines.some((l) => l.id === id)) {
        try { candle.removePriceLine(pls[id]) } catch (_) {}
        delete pls[id]
      }
    }
    for (const l of userLines) {
      const opts = {
        price: l.price, color: l.color || C.user_line, title: l.title || '',
        lineWidth: l.width || 1, lineStyle: LINE_STYLES[l.style] ?? LineStyle.Solid,
      }
      if (pls[l.id]) pls[l.id].applyOptions(opts)
      else pls[l.id] = candle.createPriceLine({ ...opts, axisLabelVisible: true })
    }
  }, [userLines, C.user_line])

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
      for (const l of userLinesRef.current) {
        const py = candle.priceToCoordinate(l.price)
        if (py == null) continue
        const d = Math.abs(py - y)
        if (d < bestD) { best = l; bestD = d }
      }
      return best
    }
    const inPlot = (clientX) => {
      let axisW = 60
      try { axisW = chartRef.current.priceScale('right').width() || 60 } catch (_) {}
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
      userLinePlRef.current[drag.id]?.applyOptions({ price: drag.price })
      if (ev.cancelable) ev.preventDefault()
    }
    const end = () => {
      if (!drag) return
      const d = drag
      drag = null
      draggingRef.current = false
      try { chartRef.current?.applyOptions({ handleScroll: true, handleScale: true }) } catch (_) {}
      if (d.moved) persistRef.current(userLinesRef.current.map((l) => (l.id === d.id ? { ...l, price: d.price } : l)))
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

  const load = useCallback(() => {
    if (!ticker) return
    // 🆕 FIX: when quickly switching pairs (BTC→ETH→SOL), several requests
    // go out almost simultaneously; due to network jitter, the EARLIER
    // request (e.g. BTC) could respond LATER than a more recent one (SOL) —
    // BTC's .then() would overwrite the already-shown, correct SOL data with
    // stale SOL data. Tag each request with a number and only apply the
    // most recent one.
    const myRequestId = ++requestIdRef.current
    // 🆕 FIX: the loading indicator now lives in the top bar (next to LIVE),
    // not as a separate block right here — it used to be inserted/removed
    // in the document flow above the chart and shifted the chart itself up
    // and down on every update.
    onLoadingChange?.(true)
    api
      .getChart(ticker, tf, track, barsLimit)
      .then((d) => {
        if (myRequestId !== requestIdRef.current) return // stale, ignore
        setData(d)
        setError(null)
      })
      .catch((e) => {
        if (myRequestId !== requestIdRef.current) return
        setError(e.message)
      })
      .finally(() => {
        if (myRequestId === requestIdRef.current) onLoadingChange?.(false)
      })
  }, [ticker, tf, track, barsLimit, onLoadingChange])

  useEffect(() => {
    load()
    return () => onLoadingChange?.(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [load])

  // 🆕 FIX: this effect used to list `load` in its dependencies. `load` gets a
  // new identity whenever the pair/tf/track/bars selection changes, so changing
  // the selection re-ran this effect against the SAME old lastEvent and fired a
  // second identical /api/chart request next to the one the effect above had
  // just made (the heavy one: 900 bars + indicators + zones). Keep the latest
  // `load` in a ref and let only a NEW event trigger this effect.
  const loadRef = useRef(load)
  useEffect(() => { loadRef.current = load }, [load])

  // scanner tick / new signal for this same pair/tf — pull fresh data
  useEffect(() => {
    if (!lastEvent || !ticker) return
    // 🆕 nothing to redraw while the tab/app is in the background; the
    // visibilitychange handler below catches up when it comes back
    if (document.hidden) return
    if (lastEvent.type === 'scan_tick') loadRef.current()
    if (lastEvent.type === 'signal' && lastEvent.ticker === ticker && lastEvent.tf === tf) loadRef.current()
    // colors/indicators/volume-profile settings changed — reread data (MFI thresholds, VP bins etc. may have changed)
    if (lastEvent.type === 'config_changed') loadRef.current()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lastEvent])

  useEffect(() => {
    const onVisible = () => { if (document.visibilityState === 'visible') loadRef.current() }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [])

  // 🆕 Draws the volume-profile histogram AND demand/supply zone labels on
  // a canvas overlaid on top of the chart (lightweight-charts v4 has no
  // plugin/primitive API for custom shapes or floating text along either
  // axis, unlike v5 — this is the standard workaround: a transparent
  // <canvas> positioned over the chart container, redrawn whenever the
  // chart could have moved). VP bars are anchored to the right edge,
  // semi-transparent, so they read as a backdrop behind the candles.
  // Zone labels mirror chart.py's _zone_label()/_zone_alpha() so the same
  // zone reads the same way on the Discord PNG and here — centered in the
  // zone both vertically (zone.mid) and horizontally (between the zone's
  // start and the chart's right edge, since a zone's band extends to
  // "now").
  const drawVolumeProfile = useCallback(() => {
    const canvas = canvasRef.current
    const container = containerRef.current
    const s = seriesRef.current
    const vp = vpDataRef.current
    const zones = zonesDataRef.current
    if (!canvas || !container) return
    const ctx = canvas.getContext('2d')
    const dpr = window.devicePixelRatio || 1
    const width = container.clientWidth
    const height = container.clientHeight
    if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
      canvas.width = Math.round(width * dpr)
      canvas.height = Math.round(height * dpr)
      canvas.style.width = `${width}px`
      canvas.style.height = `${height}px`
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, width, height)

    if (vp?.bins?.length && s.candle) {
      const maxVol = Math.max(...vp.bins.map((b) => b.volume))
      if (maxVol > 0) {
        const profileWidth = width * 0.14
        // Settings → Volume Profile → Histogram side: bars grow from the left
        // edge (rightwards) or from the right edge (leftwards)
        const fromLeft = vp.side === 'left'
        const edge = fromLeft ? 2 : width - 2
        const barHeight = Math.max(2, height / (vp.bins.length * 3))
        for (const b of vp.bins) {
          const y = s.candle.priceToCoordinate(b.price)
          if (y === null || y < 0 || y > height) continue
          const inVA = vp.val != null && vp.vah != null && b.price >= vp.val && b.price <= vp.vah
          const barWidth = (b.volume / maxVol) * profileWidth
          ctx.fillStyle = inVA ? hexToRgba(C.poc, 0.55) : CT.vpBar
          ctx.fillRect(fromLeft ? edge : edge - barWidth, y - barHeight / 2, barWidth, barHeight)
        }
      }
    }

    if (s.candle && chartRef.current && (zones?.demand?.length || zones?.supply?.length)) {
      const timeScale = chartRef.current.timeScale()
      ctx.font = '600 10px system-ui, sans-serif'
      ctx.textAlign = 'center'
      ctx.textBaseline = 'middle'
      const drawZoneLabel = (zone, side) => {
        const y = s.candle.priceToCoordinate(zone.mid)
        if (y === null || y < 0 || y > height) return
        const startX = zone.start_time != null ? timeScale.timeToCoordinate(zone.start_time) : null
        const clampedStart = startX == null ? 0 : Math.max(0, Math.min(startX, width))
        const x = (clampedStart + width) / 2
        const color = side === 'demand' ? C.demand_zone : C.supply_zone
        const tt = tRef.current
        const label = `${tt(side.toUpperCase())} ${Math.round(zone.score)} ${tt(String(zone.state).toUpperCase())} T${zone.touches}`
        const textWidth = ctx.measureText(label).width
        const padX = 4, padY = 2
        ctx.fillStyle = CT.label
        ctx.strokeStyle = color
        ctx.lineWidth = 1
        const boxX = x - textWidth / 2 - padX
        const boxY = y - 7 - padY
        const boxW = textWidth + padX * 2
        const boxH = 14 + padY * 2
        ctx.fillRect(boxX, boxY, boxW, boxH)
        ctx.strokeRect(boxX, boxY, boxW, boxH)
        ctx.fillStyle = color
        ctx.fillText(label, x, y)
      }
      zones?.demand?.forEach((z) => drawZoneLabel(z, 'demand'))
      zones?.supply?.forEach((z) => drawZoneLabel(z, 'supply'))
    }

    // 🆕 SMC overlay labels (BOS / CHoCH centred on their line, FVG at the gap's left end)
    const smcLabels = smcLabelsRef.current
    if (s.candle && chartRef.current && (smcLabels?.breaks?.length || smcLabels?.fvgs?.length)) {
      const timeScale = chartRef.current.timeScale()
      ctx.font = '600 9px system-ui, sans-serif'
      ctx.textBaseline = 'middle'
      smcLabels.breaks.forEach((b) => {
        const y = s.candle.priceToCoordinate(b.level)
        const x1 = timeScale.timeToCoordinate(b.t1)
        const x2 = timeScale.timeToCoordinate(b.t2)
        if (y === null || x1 === null || x2 === null || y < 0 || y > height) return
        const x = (Math.max(0, x1) + Math.min(width, x2)) / 2
        const textWidth = ctx.measureText(b.text).width
        ctx.textAlign = 'center'
        ctx.fillStyle = CT.smcLabel
        ctx.fillRect(x - textWidth / 2 - 3, (b.up ? y - 15 : y + 3), textWidth + 6, 12)
        ctx.fillStyle = b.color
        ctx.fillText(b.text, x, b.up ? y - 9 : y + 9)
      })
      ctx.textAlign = 'left'
      smcLabels.fvgs.forEach((g) => {
        const y = s.candle.priceToCoordinate(g.mid)
        const x = timeScale.timeToCoordinate(g.time)
        if (y === null || x === null || y < 0 || y > height) return
        ctx.fillStyle = g.color
        ctx.fillText('FVG', Math.max(0, x) + 4, y)
      })
    }
  }, [C, CT])

  // Always-fresh ref so mount-once chart subscriptions (below) call the
  // latest closure without needing to resubscribe on every color/data change —
  // same pattern already used for loadConfig/loadPulse in App.jsx.
  const drawVolumeProfileRef = useRef(() => {})
  useEffect(() => {
    drawVolumeProfileRef.current = drawVolumeProfile
  }, [drawVolumeProfile])

  // init the chart once
  useEffect(() => {
    if (!containerRef.current || chartRef.current) return
    const chart = createChart(containerRef.current, {
      layout: {
        background: { type: ColorType.Solid, color: 'transparent' },
        textColor: CHART_THEME[themeRef.current].text,
        fontFamily: "'IBM Plex Mono', monospace",
        fontSize: 11,
      },
      grid: {
        vertLines: { color: CHART_THEME[themeRef.current].grid },
        horzLines: { color: CHART_THEME[themeRef.current].grid },
      },
      rightPriceScale: { borderColor: CHART_THEME[themeRef.current].border },
      timeScale: { borderColor: CHART_THEME[themeRef.current].border, timeVisible: true, rightOffset: 6 },
      crosshair: { mode: 0 },
      height: 640,
    })
    chartRef.current = chart

    const candle = chart.addCandlestickSeries({
      upColor: C.candle_up,
      downColor: C.candle_down,
      borderVisible: false,
      wickUpColor: C.candle_up,
      wickDownColor: C.candle_down,
      priceScaleId: 'right',
    })
    candle.priceScale().applyOptions({ scaleMargins: { top: 0.04, bottom: 0.36 } })

    const framaMid = chart.addLineSeries({
      color: C.frama,
      lineWidth: 2,
      priceScaleId: 'right',
      priceLineVisible: false,
      lastValueVisible: false,
    })
    const framaUpper = chart.addLineSeries({
      color: hexToRgba(C.frama, 0.45),
      lineWidth: 1,
      lineStyle: LineStyle.Dashed,
      priceScaleId: 'right',
      priceLineVisible: false,
      lastValueVisible: false,
    })
    const framaLower = chart.addLineSeries({
      color: hexToRgba(C.frama, 0.45),
      lineWidth: 1,
      lineStyle: LineStyle.Dashed,
      priceScaleId: 'right',
      priceLineVisible: false,
      lastValueVisible: false,
    })
    const bbUpper = chart.addLineSeries({
      color: hexToRgba(C.bb, 0.5),
      lineWidth: 1,
      priceScaleId: 'right',
      priceLineVisible: false,
      lastValueVisible: false,
    })
    const bbLower = chart.addLineSeries({
      color: hexToRgba(C.bb, 0.5),
      lineWidth: 1,
      priceScaleId: 'right',
      priceLineVisible: false,
      lastValueVisible: false,
    })

    const volume = chart.addHistogramSeries({
      priceScaleId: 'volume',
      priceFormat: { type: 'volume' },
      color: CHART_THEME[themeRef.current].border,
      priceLineVisible: false,
      lastValueVisible: false,
      // 🆕 FIX: without this, the volume scale auto-scales to the actual
      // min/max of the visible bars — if the current window has noticeably
      // more green volume than red (or vice versa), zero drifts up/down
      // within the panel instead of staying centered. Force a symmetric
      // range [-maxAbs, +maxAbs] so zero is always pinned to the center,
      // regardless of any buy/sell skew in the visible area.
      autoscaleInfoProvider: (original) => {
        const res = original()
        if (res?.priceRange) {
          const maxAbs = Math.max(Math.abs(res.priceRange.minValue), Math.abs(res.priceRange.maxValue))
          return { ...res, priceRange: { minValue: -maxAbs, maxValue: maxAbs } }
        }
        return res
      },
    })
    // 🆕 volume and mfi share the same scale zone (merged pane) — volume in
    // the background, the MFI line on top, instead of two separate strips
    // stacked under each other
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.66, bottom: 0 } })

    const mfi = chart.addLineSeries({
      color: C.mfi_line,
      lineWidth: 1.5,
      priceScaleId: 'mfi',
      priceLineVisible: false,
      lastValueVisible: false,
    })
    mfi.priceScale().applyOptions({ scaleMargins: { top: 0.66, bottom: 0 }, visible: true })

    seriesRef.current = { candle, framaMid, framaUpper, framaLower, bbUpper, bbLower, volume, mfi, srLines: [], srZones: [], tradeLines: [], mfiLines: [], vpZone: null, vpLine: null, dsZones: [], smcLines: [], smcZones: [] }

    const handleResize = () => {
      if (containerRef.current) chart.applyOptions({ width: containerRef.current.clientWidth })
      drawVolumeProfileRef.current()
    }
    window.addEventListener('resize', handleResize)
    handleResize()

    // 🆕 The price axis can move for reasons that don't fire a resize event
    // (panning/zooming the time axis reflows candle heights via autoscale,
    // dragging the price axis itself) — subscribe to the chart's own
    // range-change and crosshair-move events (the latter also fires while
    // dragging the price scale) to keep the profile bars aligned.
    const vpRedraw = () => drawVolumeProfileRef.current()
    chart.timeScale().subscribeVisibleLogicalRangeChange(vpRedraw)
    chart.subscribeCrosshairMove(vpRedraw)

    // Hovered candle's open / high / low / close. Written straight into the DOM box so a
    // mouse move never re-renders this big component; the box hides when the crosshair
    // leaves the candles (or sits on a gap with no bar).
    const fmtPx = (p) => {
      const a = Math.abs(p)
      return p.toLocaleString('en-US', { minimumFractionDigits: a >= 100 ? 2 : a >= 1 ? 4 : 6, maximumFractionDigits: a >= 100 ? 2 : a >= 1 ? 4 : 6 })
    }
    const onOhlcMove = (param) => {
      const el = ohlcRef.current
      if (!el) return
      const bar = param && param.seriesData ? param.seriesData.get(candle) : null
      if (!bar || bar.open === undefined) { el.style.display = 'none'; return }
      const up = bar.close >= bar.open
      const chg = bar.open ? ((bar.close - bar.open) / bar.open) * 100 : 0
      const cells = [['O', bar.open], ['H', bar.high], ['L', bar.low], ['C', bar.close]]
      el.textContent = ''
      for (const [k, v] of cells) {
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
    chart.subscribeCrosshairMove(onOhlcMove)

    // 🆕 FIX (Android client): in the Android app, the WebView is wrapped in
    // SwipeRefreshLayout — a vertical swipe on the chart competed with
    // pull-to-refresh for the same gesture (sometimes panning the chart,
    // sometimes accidentally refreshing the page). We notify the native
    // side (see MainActivity.kt, ChartTouchBridge) when a finger is
    // actually on the chart, so it can disable SwipeRefreshLayout for that
    // duration. window.AndroidChartBridge only exists inside the Android
    // WebView — in a regular browser these calls are no-ops.
    const notifyChartTouch = (active) => {
      window.AndroidChartBridge?.setChartTouching?.(active)
    }
    const el = containerRef.current
    const onTouchStart = () => notifyChartTouch(true)
    const onTouchEnd = () => notifyChartTouch(false)
    el.addEventListener('touchstart', onTouchStart, { passive: true })
    el.addEventListener('touchend', onTouchEnd, { passive: true })
    el.addEventListener('touchcancel', onTouchEnd, { passive: true })

    return () => {
      window.removeEventListener('resize', handleResize)
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(vpRedraw)
      chart.unsubscribeCrosshairMove(vpRedraw)
      chart.unsubscribeCrosshairMove(onOhlcMove)
      el.removeEventListener('touchstart', onTouchStart)
      el.removeEventListener('touchend', onTouchEnd)
      el.removeEventListener('touchcancel', onTouchEnd)
      notifyChartTouch(false) // in case of unmounting right in the middle of a gesture
      chart.remove()
      chartRef.current = null
      seriesRef.current = {}
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // colors changed in Settings — recolor already-created series without recreating the chart
  useEffect(() => {
    const s = seriesRef.current
    if (!s.candle) return
    s.candle.applyOptions({
      upColor: C.candle_up, downColor: C.candle_down,
      wickUpColor: C.candle_up, wickDownColor: C.candle_down,
    })
    s.framaMid.applyOptions({ color: C.frama })
    s.framaUpper.applyOptions({ color: hexToRgba(C.frama, 0.45) })
    s.framaLower.applyOptions({ color: hexToRgba(C.frama, 0.45) })
    s.bbUpper.applyOptions({ color: hexToRgba(C.bb, 0.5) })
    s.bbLower.applyOptions({ color: hexToRgba(C.bb, 0.5) })
    s.mfi.applyOptions({ color: C.mfi_line })
    drawVolumeProfile()
  }, [C, drawVolumeProfile])

  // theme changed — restyle the chart chrome in place (the canvas overlay redraws via the
  // [C, CT] effect above; entry line and SMC colours follow because the data effect re-runs)
  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    chart.applyOptions({
      layout: { textColor: CT.text },
      grid: { vertLines: { color: CT.grid }, horzLines: { color: CT.grid } },
      rightPriceScale: { borderColor: CT.border },
      timeScale: { borderColor: CT.border },
    })
    seriesRef.current.volume?.applyOptions({ color: CT.border })
  }, [CT])

  // language changed — retitle price lines / marker and redraw canvas labels (chart is not recreated)
  useEffect(() => {
    seriesRef.current.relabel?.()
    drawVolumeProfileRef.current()
  }, [t])

  // populate data when it updates
  useEffect(() => {
    if (!data || !chartRef.current) return
    const s = seriesRef.current
    const times = data.candles.map((c) => c.time)

    // 🆕 remember the current visible range BEFORE updating data — otherwise
    // every scan_tick/new signal jumps the chart to fitContent(), throwing
    // off whatever scroll/zoom position the user had set
    const selectionKey = `${ticker}-${tf}-${track}-${barsLimit}`
    const isNewSelection = lastSelectionKeyRef.current !== selectionKey
    const savedRange = isNewSelection ? null : chartRef.current.timeScale().getVisibleLogicalRange()

    // 🆕 FIX: if the user manually dragged/zoomed a price axis (the right
    // price scale, volume, or MFI), lightweight-charts switches that scale
    // into manual mode (autoScale: false) and stops adjusting the range to
    // new data. On a ticker/tf change, setData() plugs in another
    // instrument's prices, but the scale stays stuck on the previous pair's
    // range — e.g. BTC (~$65k) → DOGE (~$0.08), and the candles end up way
    // outside the visible area. fitContent() below only fixes the time
    // axis, not the price one — so we need to explicitly restore autoScale
    // on a new pair.
    if (isNewSelection) {
      s.candle.priceScale().applyOptions({ autoScale: true })
      s.volume.priceScale().applyOptions({ autoScale: true })
      s.mfi.priceScale().applyOptions({ autoScale: true })
    }

    s.candle.setData(data.candles)
    s.framaMid.setData(toLineData(times, data.frama))
    s.framaUpper.setData(toLineData(times, data.frama_upper))
    s.framaLower.setData(toLineData(times, data.frama_lower))
    s.bbUpper.setData(toLineData(times, data.bb_upper))
    s.bbLower.setData(toLineData(times, data.bb_lower))
    s.volume.setData(
      data.candles.map((c) => ({
        time: c.time,
        value: c.close >= c.open ? c.volume : -c.volume,
        color: c.close >= c.open ? hexToRgba(C.candle_up, 0.65) : hexToRgba(C.candle_down, 0.65),
      })),
    )
    s.mfi.setData(toLineData(times, data.mfi))

    s.mfiLines?.forEach((line) => {
      try { s.mfi.removePriceLine(line) } catch (_) {}
    })
    s.mfiLines = []
    // price-line titles that contain translatable words; re-applied when the language changes
    const titled = []
    const addTitled = (series, opts, title) => {
      const line = series.createPriceLine({ ...opts, title: title(tRef.current) })
      titled.push({ line, title })
      return line
    }
    if (data.mfi_overbought != null) {
      s.mfiLines.push(
        addTitled(s.mfi, {
          price: data.mfi_overbought, color: hexToRgba(C.mfi_overbought, 0.6), lineWidth: 1,
          lineStyle: LineStyle.Dashed, axisLabelVisible: true,
        }, () => 'OB'),
      )
    }
    if (data.mfi_oversold != null) {
      s.mfiLines.push(
        addTitled(s.mfi, {
          price: data.mfi_oversold, color: hexToRgba(C.mfi_oversold, 0.6), lineWidth: 1,
          lineStyle: LineStyle.Dashed, axisLabelVisible: true,
        }, () => 'OS'),
      )
    }

    // 🆕 S/R are semi-transparent zones (like supply/demand on TradingView),
    // not thin dashed lines. A Baseline series fills the area between value
    // and baseValue with topFillColor — meaning between level±halfWidth we
    // get an even horizontal band across the full chart width.
    ;[...s.srLines, ...s.srZones, ...s.tradeLines, ...(s.vpZone ? [s.vpZone] : [])].forEach((line) => {
      try { s.candle.removePriceLine(line) } catch (_) {}
      try { chartRef.current.removeSeries(line) } catch (_) {}
    })
    s.dsZones?.forEach((zone) => {
      try { chartRef.current.removeSeries(zone) } catch (_) {}
    })
    ;[...(s.smcLines || []), ...(s.smcZones || [])].forEach((series) => {
      try { chartRef.current.removeSeries(series) } catch (_) {}
    })
    s.smcLines = []
    s.smcZones = []
    if (s.vpLine) {
      try { s.candle.removePriceLine(s.vpLine) } catch (_) {}
      s.vpLine = null
    }
    s.srLines = []
    s.srZones = []
    s.tradeLines = []
    s.dsZones = []
    s.vpZone = null

    const bandZone = (bottom, top, color, startTime = null) => {
      const zone = chartRef.current.addBaselineSeries({
        baseValue: { type: 'price', price: bottom },
        topLineColor: 'transparent',
        topFillColor1: color,
        topFillColor2: color,
        bottomLineColor: 'transparent',
        bottomFillColor1: 'transparent',
        bottomFillColor2: 'transparent',
        lineWidth: 1,
        priceScaleId: 'right',
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        // 🆕 zones/levels are context, not data: a far-away supply zone or S/R
        // band used to stretch the price scale and squash the candles into a
        // thin strip. null = "exclude this series from autoscale".
        autoscaleInfoProvider: () => null,
      })
      // startTime lets a zone begin partway through the chart instead of
      // spanning its full width (unlike S/R and Volume Profile, which are
      // "here's a level" and drawn edge-to-edge) — demand/supply zones are
      // "this price range mattered starting from when it formed", so the
      // band should only appear from that point onward, matching how
      // chart.py's Discord PNG draws them.
      const zoneTimes = startTime == null ? times : times.filter((t) => t >= startTime)
      zone.setData(zoneTimes.map((t) => ({ time: t, value: top })))
      return zone
    }

    data.support?.forEach((level) => s.srZones.push(bandZone(level - level * 0.0012, level + level * 0.0012, hexToRgba(C.support, 0.16))))
    data.resistance?.forEach((level) => s.srZones.push(bandZone(level - level * 0.0012, level + level * 0.0012, hexToRgba(C.resistance, 0.16))))

    // 🆕 Demand/Supply zones (market_structure.detect_demand_supply_zones())
    // — same alpha-by-score/state scaling as chart.py's _zone_alpha(), so a
    // fresher/higher-scored zone reads visibly stronger than a weakened one
    // on both the Discord PNG and here.
    const zoneAlpha = (score, state) => {
      const base = 0.07 + Math.min(Math.max(score, 0), 100) / 100 * 0.10
      if (state === 'fresh') return Math.min(0.20, base + 0.03)
      if (state === 'tested') return Math.min(0.17, base + 0.01)
      return Math.min(0.14, base)
    }
    const dsz = data.demand_supply_zones
    zonesDataRef.current = dsz
    dsz?.demand?.forEach((z) => {
      s.dsZones.push(bandZone(z.low, z.high, hexToRgba(C.demand_zone, zoneAlpha(z.score, z.state)), z.start_time))
    })
    dsz?.supply?.forEach((z) => {
      s.dsZones.push(bandZone(z.low, z.high, hexToRgba(C.supply_zone, zoneAlpha(z.score, z.state)), z.start_time))
    })

    // 🆕 Market-structure overlay (smc.py, visual only — the !smcsim study found no tradable
    // edge in these events). data.smc_overlay is null when the feature is off. Open fair
    // value gaps are bands running to the right edge (same bandZone as the zones above);
    // BOS/CHoCH are short horizontal lines from the swing that formed the level to the bar
    // that closed beyond it. The label anchors are kept for the canvas overlay, clamped to
    // the candles actually shown.
    const smc = data.smc_overlay
    const smcLabels = { breaks: [], fvgs: [] }
    smc?.fvgs?.forEach((g) => {
      const color = g.direction > 0 ? C.smc_fvg_bull : C.smc_fvg_bear
      s.smcZones.push(bandZone(g.low, g.high, hexToRgba(color, 0.16), g.start_time))
      const firstShown = times.find((t) => t >= g.start_time)
      if (firstShown != null) smcLabels.fvgs.push({ time: firstShown, mid: (g.low + g.high) / 2, color })
    })
    smc?.breaks?.forEach((b) => {
      const seg = times.filter((t) => t >= b.start_time && t <= b.end_time)
      if (seg.length < 2) return // the break lies outside the shown candles
      const isChoch = b.kind === 'choch'
      const color = isChoch ? smcChoch : C.smc_bos
      const line = chartRef.current.addLineSeries({
        color,
        lineWidth: 1,
        lineStyle: isChoch ? LineStyle.Dotted : LineStyle.Dashed,
        priceScaleId: 'right',
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        autoscaleInfoProvider: () => null, // context, not data: must not stretch the price scale
      })
      line.setData(seg.map((t) => ({ time: t, value: b.level })))
      s.smcLines.push(line)
      smcLabels.breaks.push({
        t1: seg[0], t2: seg[seg.length - 1], level: b.level, color,
        text: isChoch ? 'CHoCH' : 'BOS', up: b.direction > 0,
      })
    })
    smcLabelsRef.current = smcLabels

    // 🆕 Volume Profile: Value Area band + POC line. Deliberately drawn with
    // its own distinct color (C.poc), not reusing the support/resistance
    // colors — POC/Value Area is a different kind of level (where volume
    // concentrated) from pivot S/R (local price extremes), and should read
    // as visually separate, not as "more S/R". See chart.py's build_chart()
    // for the matching logic in the Discord PNG chart.
    const vp = data.volume_profile
    vpDataRef.current = vp
    if (vp?.poc != null) {
      if (vp.val != null && vp.vah != null) {
        s.vpZone = bandZone(vp.val, vp.vah, hexToRgba(C.poc, 0.08))
      }
      s.vpLine = s.candle.createPriceLine({
        price: vp.poc, color: C.poc, lineWidth: 2, lineStyle: LineStyle.Solid, title: 'POC',
      })
    }

    let markerSpec = null
    if (data.active_trade) {
      const t = data.active_trade
      if (t.entry) s.tradeLines.push(addTitled(s.candle, { price: t.entry, color: CT.entry, lineWidth: 1, lineStyle: LineStyle.Solid }, (tt) => tt('Entry')))
      if (t.tp1 && t.tp1 !== t.tp) {
        s.tradeLines.push(addTitled(s.candle, {
          price: t.tp1, color: hexToRgba(C.tp_line, 0.7), lineWidth: 1,
          lineStyle: LineStyle.Dashed,
        }, () => (t.tp1_hit ? 'TP1 ✓' : 'TP1')))
      }
      if (t.tp) s.tradeLines.push(addTitled(s.candle, { price: t.tp, color: C.tp_line, lineWidth: 2, lineStyle: LineStyle.Solid }, () => 'TP2'))
      if (t.sl) {
        s.tradeLines.push(addTitled(s.candle, {
          price: t.sl, color: C.sl_line, lineWidth: 2, lineStyle: LineStyle.Solid,
        }, () => (t.tp1_hit ? 'SL (BE)' : 'SL')))
      }

      // 🆕 signal marker on the entry bar — signal_bar_time used to always be
      // null because of a field-name bug in chart_data.py (entry_time_ms vs bar_opened_time)
      if (t.signal_bar_time) {
        const isLong = t.side === 'long'
        markerSpec = {
          time: t.signal_bar_time,
          position: isLong ? 'belowBar' : 'aboveBar',
          color: isLong ? C.signal_long : C.signal_short,
          shape: isLong ? 'arrowUp' : 'arrowDown',
          text: isLong ? 'Long' : 'Short',
        }
      }
    }
    const applyMarkers = () => {
      s.candle.setMarkers(markerSpec ? [{ ...markerSpec, text: tRef.current(markerSpec.text) }] : [])
    }
    applyMarkers()
    // language switch: retitle price lines and marker without rebuilding anything
    s.relabel = () => {
      titled.forEach(({ line, title }) => {
        try { line.applyOptions({ title: title(tRef.current) }) } catch (_) {}
      })
      applyMarkers()
    }

    // 🆕 restore the position instead of resetting to fitContent on every update
    if (isNewSelection || !savedRange) {
      chartRef.current.timeScale().fitContent()
    } else {
      chartRef.current.timeScale().setVisibleLogicalRange(savedRange)
    }
    lastSelectionKeyRef.current = selectionKey
    drawVolumeProfile()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, theme])

  // Candle-close countdown, shown as the title of the last-price label on the
  // price axis. Being part of the label (not a separate overlay), it is laid
  // out by the chart together with the POC / Entry / TP / SL labels, so they
  // never overlap. Candles are aligned to the UTC epoch (same as Gate), so the
  // time left comes from the clock alone.
  useEffect(() => {
    const secs = tfSeconds(tf)
    if (!secs) return undefined
    const tick = () => {
      const candle = seriesRef.current.candle
      if (!candle) return
      const left = secs - (Math.floor(Date.now() / 1000) % secs)
      try { candle.applyOptions({ title: fmtCountdown(left) }) } catch (_) {}
    }
    tick()
    const id = setInterval(tick, 1000)
    return () => {
      clearInterval(id)
      try { seriesRef.current.candle?.applyOptions({ title: '' }) } catch (_) {}
    }
  }, [tf, data])

  return (
    <div>
      <div className="chart-toolbar">
        <select className="seg-select" value={ticker || ''} onChange={(e) => onTickerChange?.(e.target.value)} aria-label={t('Pair')}>
          {(pairs || []).map((p) => (
            <option key={p} value={p}>{p}</option>
          ))}
        </select>
        <select className="seg-select" value={tf} onChange={(e) => onTfChange?.(e.target.value)} aria-label={t('Timeframe')}>
          {(timeframes && timeframes.length ? timeframes : TIMEFRAMES).map((x) => (
            <option key={x} value={x}>{x}</option>
          ))}
        </select>
        <select className="seg-select" value={track} onChange={(e) => setTrack(e.target.value)} aria-label={t('Track')}>
          {['a', 'u'].map((x) => (
            <option key={x} value={x}>{x === 'a' ? 'Andean' : 'UT Bot'}</option>
          ))}
        </select>
        <select className="seg-select" value={barsLimit} onChange={(e) => setBarsLimit(Number(e.target.value))} aria-label={t('Bars')}>
          {BARS_OPTIONS.map((n) => (
            <option key={n} value={n}>{t('{n} bars', { n })}</option>
          ))}
        </select>
        <div className="seg">
          <button
            onClick={addUserLine}
            disabled={!data?.candles?.length || userLines.length >= MAX_USER_LINES}
            title={t('Add a horizontal line at the current price. Drag it up or down, or type a price below.')}
          >
            {t('+ Line')}
          </button>
        </div>
      </div>

      {userLines.length > 0 && (
        <div className="user-lines">
          {userLines.map((l) => (
            <span key={l.id} className="user-line-chip">
              <LineColorSwatch value={l.color || C.user_line} onCommit={(v) => patchUserLine(l.id, { color: v })} label={t('Line colour')} />
              <PriceInput value={l.price} onCommit={(v) => patchUserLine(l.id, { price: v })} />
              <LineTitleInput value={l.title} onCommit={(v) => patchUserLine(l.id, { title: v })} placeholder={t('Title')} />
              <select className="line-select" value={l.style || 'solid'} onChange={(e) => patchUserLine(l.id, { style: e.target.value })} aria-label={t('Line style')} title={t('Line style')}>
                <option value="solid">───</option>
                <option value="dashed">╌╌╌</option>
                <option value="dotted">┈┈┈</option>
              </select>
              <select className="line-select" value={l.width || 1} onChange={(e) => patchUserLine(l.id, { width: Number(e.target.value) })} aria-label={t('Line width')} title={t('Line width')}>
                {[1, 2, 3, 4].map((w) => <option key={w} value={w}>{w} px</option>)}
              </select>
              <button className="chip-x" onClick={() => removeUserLine(l.id)} aria-label={t('Delete line')} title={t('Delete line')}>×</button>
            </span>
          ))}
        </div>
      )}

      {error && <div className="error-banner">{error}</div>}

      <div className="chart-wrap panel" style={{ padding: 8, position: 'relative' }}>
        <div ref={containerRef} style={{ width: '100%' }} />
        <canvas
          ref={canvasRef}
          style={{ position: 'absolute', top: 8, left: 8, pointerEvents: 'none' }}
        />
        <div ref={ohlcRef} className="ohlc-box" style={{ display: 'none' }} />
      </div>

      <div className="chart-legend">
        <span><span className="legend-dot" style={{ background: C.frama }} />FRAMA</span>
        <span><span className="legend-dot" style={{ background: C.bb }} />{t('Bollinger')}</span>
        <span><span className="legend-dot" style={{ background: C.support }} />{t('Support')}</span>
        <span><span className="legend-dot" style={{ background: C.resistance }} />{t('Resistance')}</span>
        <span><span className="legend-dot" style={{ background: C.demand_zone }} />{t('Demand Zone')}</span>
        <span><span className="legend-dot" style={{ background: C.supply_zone }} />{t('Supply Zone')}</span>
        {data?.smc_overlay && (
          <>
            <span><span className="legend-dot" style={{ background: C.smc_bos }} />BOS</span>
            <span><span className="legend-dot" style={{ background: smcChoch }} />CHoCH</span>
            <span><span className="legend-dot" style={{ background: hexToRgba(C.smc_fvg_bull, 0.6) }} />{t('FVG (bull)')}</span>
            <span><span className="legend-dot" style={{ background: hexToRgba(C.smc_fvg_bear, 0.6) }} />{t('FVG (bear)')}</span>
          </>
        )}
        <span><span className="legend-dot" style={{ background: C.poc }} />{t('POC / Value Area')}</span>
        <span><span className="legend-dot" style={{ background: C.tp_line }} />TP</span>
        <span><span className="legend-dot" style={{ background: C.sl_line }} />SL</span>
        <span><span className="legend-dot" style={{ background: hexToRgba(C.candle_up, 0.5) }} />{t('Delta Volume')}</span>
        <span><span className="legend-dot" style={{ background: C.mfi_line }} />MFI</span>
        <span><span className="legend-dot" style={{ background: C.mfi_overbought }} />{t('MFI overbought')}</span>
        <span><span className="legend-dot" style={{ background: C.mfi_oversold }} />{t('MFI oversold')}</span>
      </div>
    </div>
  )
}
