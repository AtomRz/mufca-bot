import React, { useEffect, useState, useCallback, useRef } from 'react'
import { api, connectLive, getAuthToken, clearAuthToken } from './api'
import StatusPanel from './components/StatusPanel'
import ChartPanel from './components/ChartPanel'
import TaPanel from './components/TaPanel'
import HistoryPanel from './components/HistoryPanel'
import InsightsPanel from './components/InsightsPanel'
import BackupPanel from './components/BackupPanel'
import LabPanel from './components/LabPanel'
import AiPanel from './components/AiPanel'
import SettingsPanel from './components/SettingsPanel'
import LoginScreen from './components/LoginScreen'
import SignalLamps from './components/SignalLamps'
import ShadowLamp from './components/ShadowLamp'
import ShockLamp from './components/ShockLamp'
import NyseLamp from './components/NyseLamp'
import TestnetSwitch from './components/TestnetSwitch'
import TestnetPanel from './components/TestnetPanel'
import NotificationsBell, { Toasts } from './components/NotificationsBell'
import { useI18n, LanguageSwitcher } from './i18n'
import { ThemeSwitcher } from './theme'

const TABS = [
  { id: 'status', label: 'Status' },
  { id: 'chart', label: 'Chart' },
  { id: 'ta', label: 'TA' },
  { id: 'history', label: 'History' },
  { id: 'insights', label: 'Insights' },
  { id: 'lab', label: 'Lab' },
  { id: 'ai', label: 'AI' },
  { id: 'testnet', label: 'Testnet' },
  { id: 'backup', label: 'Backup' },
]

// HTF bias from /api/pulse (what the HTF filter uses: last closed HTF bar above / below its FRAMA line): 1 up, -1 down, 0 unknown
const HTF_COLOR = { 1: 'var(--long)', '-1': 'var(--short)', 0: 'var(--text-dim)' }
const HTF_LABEL = { 1: 'Bullish', '-1': 'Bearish', 0: 'Neutral' }

export default function App() {
  const { t } = useI18n()
  const [authenticated, setAuthenticated] = useState(!!getAuthToken())
  const [tab, setTab] = useState('status')
  const [connStatus, setConnStatus] = useState('connecting')
  const [config, setConfig] = useState(null)
  const [lastEvent, setLastEvent] = useState(null)
  const [pulseKey, setPulseKey] = useState(0)
  const [pulse, setPulse] = useState(null)
  const [shadow, setShadow] = useState(null)
  const [shock, setShock] = useState(null)
  const [versionInfo, setVersionInfo] = useState(null)
  const [chartTicker, setChartTicker] = useState(null)
  const [chartTf, setChartTf] = useState('1h')
  const [chartLoading, setChartLoading] = useState(false)
  const contentRef = useRef(null)

  // 🆕 notification feed (server-side list, newest first); "seen" is remembered per device
  const [notifs, setNotifs] = useState([])
  const [toasts, setToasts] = useState([])
  const [lastSeenId, setLastSeenId] = useState(() => {
    try { return parseInt(localStorage.getItem('mufca.notifSeen') || '0', 10) || 0 } catch { return 0 }
  })
  const markSeen = useCallback((id) => {
    setLastSeenId((cur) => {
      if (id <= cur) return cur
      try { localStorage.setItem('mufca.notifSeen', String(id)) } catch { /* private mode */ }
      return id
    })
  }, [])
  const mergeNotifs = useCallback((incoming) => {
    setNotifs((cur) => {
      const byId = new Map(cur.map((n) => [n.id, n]))
      incoming.forEach((n) => byId.set(n.id, n))
      return [...byId.values()].sort((a, b) => b.id - a.id).slice(0, 50)
    })
  }, [])
  const loadNotifs = useCallback(async () => {
    try {
      const items = (await api.getNotifications(50)).items || []
      // a device that has never used the bell starts with a clean badge instead of 50 "unread"
      let fresh = false
      try { fresh = localStorage.getItem('mufca.notifSeen') === null } catch { /* ignore */ }
      if (fresh && items.length) markSeen(items[0].id)
      mergeNotifs(items)
    } catch { /* retried on reconnect */ }
  }, [mergeNotifs, markSeen])
  const loadNotifsRef = useRef(loadNotifs)
  loadNotifsRef.current = loadNotifs
  const pushNotifRef = useRef(null)
  pushNotifRef.current = (n) => {
    mergeNotifs([n])
    setToasts((cur) => [...cur.filter((x) => x.id !== n.id), n].slice(-3))
    setTimeout(() => setToasts((cur) => cur.filter((x) => x.id !== n.id)), 6000)
  }
  const openNotif = useCallback((n) => {
    if (n.ticker) setChartTicker(n.ticker)
    if (n.tf) setChartTf(n.tf)
    setTab(n.ticker ? 'chart' : ['collector_stalled', 'candle_gaps', 'backup_failed'].includes(n.kind) ? 'backup' : 'status')
  }, [])
  useEffect(() => {
    const unread = notifs.filter((n) => n.id > lastSeenId).length
    document.title = unread > 0 ? `(${unread}) ${document.title.replace(/^\(\d+\) /, '')}` : document.title.replace(/^\(\d+\) /, '')
  }, [notifs, lastSeenId])

  const loadConfig = useCallback(() => {
    api.getConfig().then(setConfig).catch(() => {})
  }, [])

  // 🆕 SHDW lamp: global (not tied to the Chart-tab pair) and cheap on the
  // server (/api/shadow reads two small JSON-backed dicts), so unlike pulse it
  // can follow every scan_tick, throttled to once per 20 s.
  const lastShadowAt = useRef(0)
  const loadShadow = useCallback(() => {
    lastShadowAt.current = Date.now()
    api.getShadow().then(setShadow).catch(() => {})
  }, [])

  // 🆕 SHOCK lamp: global like SHDW, in-memory on the server (/api/shock), so it
  // follows scan_tick (throttled to 20 s) and refreshes immediately when a
  // market_shock / onchain_anomaly event arrives over the WebSocket — those
  // events are sent even when Discord/push alerts are muted in Settings.
  const lastShockAt = useRef(0)
  const loadShock = useCallback(() => {
    lastShockAt.current = Date.now()
    api.getShock().then(setShock).catch(() => {})
  }, [])

  // 🆕 CHOP/Trend/Leverage in the top bar now follow the pair/tf selected on
  // the Chart tab, instead of a hardcoded "always the first pair on 1h"
  // 🆕 FIX: responses used to be applied in arrival order, so a slow reply for
  // the previously selected pair/tf could land AFTER the reply for the new one
  // and overwrite it (top bar showing lamps of the wrong pair). Only the most
  // recent request may set the state.
  const pulseSeq = useRef(0)
  const lastPulseAt = useRef(0)
  const loadPulse = useCallback(() => {
    if (!chartTicker) return
    const seq = ++pulseSeq.current
    lastPulseAt.current = Date.now()
    api.getPulse(chartTicker, chartTf)
      .then((p) => { if (seq === pulseSeq.current) setPulse(p) })
      .catch(() => {})
  }, [chartTicker, chartTf])

  // 🆕 FIX: if the selected pair was removed (web/Discord), keep following it no
  // longer — the pulse request 404'd silently and the top bar kept showing the
  // removed pair's stale lamps. Fall back to the first remaining pair.
  useEffect(() => {
    const pairs = config?.pairs
    if (!pairs) return
    if (!chartTicker || !pairs.includes(chartTicker)) {
      setChartTicker(pairs[0] ?? null)
      if (!pairs.length) setPulse(null)
    }
  }, [config, chartTicker])

  useEffect(() => {
    if (!authenticated) return
    loadConfig()
    loadShadow()
    loadShock()
  }, [authenticated, loadConfig, loadShadow, loadShock])

  useEffect(() => {
    if (!authenticated) return
    loadPulse()
  }, [authenticated, loadPulse])

  // app version + "newer image available" (the backend caches the GitHub check
  // for an hour, so polling every 30 min is cheap)
  useEffect(() => {
    if (!authenticated) return
    const load = () => api.getVersion().then(setVersionInfo).catch(() => {})
    load()
    const id = setInterval(load, 30 * 60 * 1000)
    return () => clearInterval(id)
  }, [authenticated])

  // 🆕 loadConfig/loadPulse get a new identity on every rerender/pair change —
  // keep fresh versions in a ref so the WS effect below doesn't recreate the
  // connection on every pair click in Chart, and only depends on authenticated
  const loadConfigRef = useRef(loadConfig)
  const loadPulseRef = useRef(loadPulse)
  const loadShadowRef = useRef(loadShadow)
  const loadShockRef = useRef(loadShock)
  loadConfigRef.current = loadConfig
  loadPulseRef.current = loadPulse
  loadShadowRef.current = loadShadow
  loadShockRef.current = loadShock

  useEffect(() => {
    if (!authenticated) return
    let connectedOnce = false
    const disconnect = connectLive(
      (event) => {
        setLastEvent(event)
        setPulseKey((k) => k + 1)
        if (event.type === 'config_changed') { loadConfigRef.current(); loadPulseRef.current(); loadShadowRef.current(); loadShockRef.current() }
        if (event.type === 'market_shock' || event.type === 'onchain_anomaly') loadShockRef.current()
        if (event.type === 'notification' && event.notification) pushNotifRef.current(event.notification)
        if (event.type === 'scan_tick' && !document.hidden && Date.now() - lastShadowAt.current >= 20000) {
          loadShadowRef.current()
        }
        if (event.type === 'scan_tick' && !document.hidden && Date.now() - lastShockAt.current >= 20000) {
          loadShockRef.current()
        }
        // 🆕 scan_tick arrives every scan (15-180 s) and /api/pulse is heavy
        // (900 bars + HTF + indicators server-side): don't refresh it from a
        // hidden tab, and at most every 30 s otherwise.
        if (event.type === 'scan_tick' && !document.hidden && Date.now() - lastPulseAt.current >= 30000) {
          loadPulseRef.current()
        }
      },
      (status) => {
        setConnStatus(status)
        // 🆕 after a RE-connect, events were missed while offline: resync config
        // and pulse (an initial config load that failed also gets retried this way)
        if (status === 'connected') {
          if (connectedOnce) { loadConfigRef.current(); loadPulseRef.current(); loadShadowRef.current(); loadShockRef.current() }
          loadNotifsRef.current()
          connectedOnce = true
        }
      },
    )
    return disconnect
  }, [authenticated])

  // 🆕 Global hook for the Android app (WebView wrapper): on tapping a push
  // notification, MainActivity.kt calls window.mufcaOpenSignal(ticker, tf, tab)
  // via evaluateJavascript, to open the right signal right away instead of
  // just expanding the dashboard on the default tab. In a regular browser
  // this function simply never gets called — a no-op, safe for the web version.
  useEffect(() => {
    window.mufcaOpenSignal = (ticker, tf, tabId) => {
      if (tabId) setTab(tabId)
      if (ticker) setChartTicker(ticker)
      if (tf) setChartTf(tf)
    }
    return () => { delete window.mufcaOpenSignal }
  }, [])

  // 🆕 FIX (Android client): SwipeRefreshLayout decides whether to allow
  // pull-to-refresh based on the WebView's own scrollY — but our actual
  // scrolling happens INSIDE .content (overflow-y: auto), not at the page
  // level, so the native scrollY always stays 0, even when a list (e.g.
  // History) is scrolled down. The result: swiping up inside the list,
  // bringing it back to the top, was read by the native side as "the user
  // is pulling down from scrollY=0" and triggered a refresh. Unlike the
  // chart (there, any touch unambiguously belongs to the canvas — it has no
  // native scroll of its own at all), here we DO need to account for the
  // real scrollTop position: block pull-to-refresh only while .content is
  // actually scrolled down, and release it as soon as we're back at the
  // very top — there the "pull down" gesture is legitimate again.
  useEffect(() => {
    const el = contentRef.current
    if (!el) return
    const notify = (active) => window.AndroidChartBridge?.setChartTouching?.(active)
    const onScroll = () => notify(el.scrollTop > 0)
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      el.removeEventListener('scroll', onScroll)
      notify(false)
    }
  }, [])

  if (!authenticated) {
    return <LoginScreen onSuccess={() => setAuthenticated(true)} />
  }

  return (
    <div className="app">
      <header className="topbar">
        <div className="logo">
          <span
            key={pulseKey}
            className={`pulse ${connStatus === 'connected' ? 'live' : ''}`}
            title={connStatus === 'connected' ? t('Connected') : t('Disconnected')}
          />
          MUFCA
        </div>
        {versionInfo && (
          <span
            className="mode-badge"
            title={versionInfo.commit ? `${versionInfo.version} · ${versionInfo.commit}` : versionInfo.version}
          >
            v{versionInfo.version}
          </span>
        )}
        {versionInfo?.update_available && (
          <span
            className="mode-badge"
            style={{ color: 'var(--accent)', borderColor: 'var(--accent-dim)' }}
            title={t('A new version is ready: update the container to get it')}
          >
            {t('⬆ v{v} available', { v: versionInfo.latest })}
          </span>
        )}
        {config && <span className="mode-badge">{config.mode}</span>}
        {config && (
          <span
            className="mode-badge"
            style={pulse && HTF_COLOR[pulse.htf_bias] ? { color: HTF_COLOR[pulse.htf_bias] } : undefined}
            title={pulse ? t('HTF filter ({ticker} {tf}): green = last closed bar above its FRAMA line (longs pass), red = below (shorts pass)', { ticker: pulse.ticker, tf: pulse.htf || config.htf_bias }) : undefined}
          >
            HTF {pulse?.htf || config.htf_bias}{pulse ? ` · ${t(HTF_LABEL[pulse.htf_bias] || 'Neutral')}` : ''}
          </span>
        )}
        {pulse && (
          <span className="mode-badge" title={t('Estimate from the current adaptive SL, regime and on-chain delta (same formula as a real entry, without the volume step). The Discord signal shows the final leverage.')}>
            {t('≈{lev}x lev', { lev: pulse.suggested_leverage })}
          </span>
        )}
        {pulse && <SignalLamps lamps={pulse.lamps} />}
        <NyseLamp />
        <TestnetSwitch config={config} onChanged={loadConfig} onOpenTab={() => setTab('testnet')} />
        <ShockLamp shock={shock} onClick={() => setTab('status')} />
        <ShadowLamp shadow={shadow} onClick={() => setTab('insights')} />
        <div className="spacer" />
        <NotificationsBell items={notifs} lastSeenId={lastSeenId} onSeen={markSeen} onOpen={openNotif} />
        <span className="conn-label">
          {connStatus === 'connected' ? t('live') : t(connStatus)}
        </span>
        <LanguageSwitcher />
        <ThemeSwitcher />
        <button
          className="btn"
          style={{ padding: '4px 10px', fontSize: 11 }}
          onClick={() => { clearAuthToken(); window.location.reload() }}
        >
          {t('Log out')}
        </button>
      </header>
      <Toasts toasts={toasts} onClose={(id) => setToasts((c) => c.filter((x) => x.id !== id))} onOpen={openNotif} />

      <nav className="tabs">
        {TABS.map((item) => (
          <button
            key={item.id}
            className={`tab ${tab === item.id ? 'active' : ''}`}
            onClick={() => setTab(item.id)}
          >
            {t(item.label)}
          </button>
        ))}
        <div className="spacer" />
        {chartLoading && (
          <span className="conn-label" style={{ color: 'var(--accent)', alignSelf: 'center', padding: '0 8px', whiteSpace: 'nowrap' }}>
            {t('loading…')}
          </span>
        )}
        <button
          className={`tab ${tab === 'settings' ? 'active' : ''}`}
          style={{ display: 'flex', alignItems: 'center', padding: '0 16px' }}
          onClick={() => setTab('settings')}
          title={t('Settings')}
          aria-label={t('Settings')}
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <circle cx="12" cy="12" r="3" />
            <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
          </svg>
        </button>
      </nav>

      <main className="content" ref={contentRef}>
        {tab === 'status' && <StatusPanel lastEvent={lastEvent} pairs={config?.pairs} />}
        {tab === 'chart' && (
          <ChartPanel
            pairs={config?.pairs}
            timeframes={config?.timeframes}
            lastEvent={lastEvent}
            colors={config?.colors}
            ticker={chartTicker}
            tf={chartTf}
            onTickerChange={setChartTicker}
            onTfChange={setChartTf}
            onLoadingChange={setChartLoading}
          />
        )}
        {tab === 'ta' && (
          <TaPanel pairs={config?.pairs} lastEvent={lastEvent} colors={config?.colors} nwe={config?.nwe} onLoadingChange={setChartLoading} />
        )}
        {tab === 'history' && <HistoryPanel lastEvent={lastEvent} />}
        {tab === 'insights' && <InsightsPanel lastEvent={lastEvent} pairs={config?.pairs} timeframes={config?.timeframes} />}
        {tab === 'lab' && <LabPanel config={config} onChanged={loadConfig} />}
        {tab === 'testnet' && <TestnetPanel lastEvent={lastEvent} />}
        {tab === 'ai' && <AiPanel lastEvent={lastEvent} config={config} onConfigChanged={loadConfig} />}
        {tab === 'backup' && <BackupPanel lastEvent={lastEvent} pairs={config?.pairs} timeframes={config?.timeframes} config={config} onConfigChanged={loadConfig} />}
        {tab === 'settings' && (
          <SettingsPanel config={config} onChanged={loadConfig} />
        )}
      </main>
    </div>
  )
}
