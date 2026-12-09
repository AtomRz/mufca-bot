import React, { useEffect, useMemo, useRef, useState } from 'react'
import { useI18n } from '../i18n'

/**
 * 🆕 Notification bell in the top bar. The feed lives on the server (GET /api/notifications,
 * table `notifications` in mufca.db), so every device sees the same list; new events arrive
 * over the WebSocket as {type:'notification'}. "Read" is per device (localStorage): the badge
 * counts events newer than the last one this device has seen.
 *
 * Text is built here from the structured fields, so it follows the UI language.
 */
const ICONS = { signal: '📈', tp1_hit: '🎯', trade_closed: '🏁', market_shock: '⚡', onchain_anomaly: '🚨', ai_reject: '🤖', ai_verdict: '🤖', collector_stalled: '🕯️', candle_gaps: '🕳️', backup_failed: '💾', testnet_trade: '🧪' }

export function describe(n, t) {
  const d = n.data || {}
  const pair = [String(n.ticker || '').split('/')[0], n.tf].filter(Boolean).join(' ')
  const side = n.side === 'long' ? t('LONG') : n.side === 'short' ? t('SHORT') : ''
  switch (n.kind) {
    case 'signal':
      return { title: t('Signal: {pair} {side}', { pair, side }), sub: [d.price != null && `${t('Entry')} ${d.price}`, d.tp != null && `TP ${d.tp}`, d.sl != null && `SL ${d.sl}`].filter(Boolean).join(' · '), tone: n.side }
    case 'tp1_hit':
      return { title: t('TP1 hit: {pair} {side}', { pair, side }), sub: d.new_sl != null ? `${t('New SL')} ${d.new_sl}` : '', tone: 'long' }
    case 'trade_closed': {
      const pnl = typeof d.pnl_pct === 'number' ? `${d.pnl_pct > 0 ? '+' : ''}${d.pnl_pct.toFixed(2)}%` : ''
      return { title: t('Closed: {pair} {side} {pnl}', { pair, side, pnl }).replace(/\s+/g, ' ').trim(), sub: String(d.result || '').toUpperCase(), tone: d.pnl_pct > 0 ? 'long' : 'short' }
    }
    case 'testnet_trade': {
      const pnl = typeof d.pnl_usdt === 'number' ? ` ${d.pnl_usdt > 0 ? '+' : ''}${d.pnl_usdt.toFixed(2)} USDT` : ''
      const title = d.event === 'opened' ? t('Testnet opened: {pair} {side}', { pair, side })
        : d.event === 'tp1' ? t('Testnet TP1: {pair} {side}', { pair, side })
        : d.event === 'closed' ? t('Testnet closed: {pair} {side}', { pair, side }) + pnl
        : d.event === 'skipped' ? t('Testnet skipped: {pair} {side}', { pair, side })
        : t('Testnet error: {pair} {side}', { pair, side })
      return { title, sub: String(d.result || d.note || '').slice(0, 120), tone: d.event === 'error' ? 'short' : d.pnl_usdt > 0 ? 'long' : d.pnl_usdt < 0 ? 'short' : n.side }
    }
    case 'market_shock':
      return { title: t('Market shock: {pair}', { pair }), sub: typeof d.move_pct === 'number' ? `${d.move_pct > 0 ? '+' : ''}${d.move_pct.toFixed(2)}%` : '', tone: 'warn' }
    case 'onchain_anomaly':
      return { title: t('On-chain anomaly: {x}', { x: d.exchange || '' }).replace(/\s+/g, ' ').trim(), sub: typeof d.change_pct === 'number' ? `${d.change_pct > 0 ? '+' : ''}${d.change_pct.toFixed(1)}% ETH` : '', tone: 'warn' }
    case 'ai_reject':
      return { title: t('AI rejected: {pair} {side}', { pair, side }), sub: typeof d.confidence === 'number' ? `${d.confidence}%${d.news_risk ? ` · ${t('news risk')}: ${d.news_risk}` : ''}` : '', tone: 'warn' }
    case 'ai_verdict': {
      const label = d.verdict === 'approve' ? t('AI approved: {pair} {side}', { pair, side }) : t('AI neutral: {pair} {side}', { pair, side })
      return { title: label, sub: typeof d.confidence === 'number' ? `${d.confidence}%${d.news_risk && d.news_risk !== 'unknown' ? ` · ${t('news risk')}: ${d.news_risk}` : ''}` : '', tone: d.verdict === 'approve' ? n.side : '' }
    }
    case 'collector_stalled':
      return { title: t('Candle collector is not collecting'), sub: t('{failed}/{total} series failed, 3 cycles in a row', { failed: d.failed ?? '?', total: d.total ?? '?' }), tone: 'warn' }
    case 'candle_gaps':
      return { title: t('Gaps in the candle database'), sub: t('+{n} new, {total} in total', { n: d.new_gaps ?? '?', total: d.total_gaps ?? '?' }), tone: 'warn' }
    case 'backup_failed':
      return { title: t('History backup failed'), sub: String(d.error || ''), tone: 'short' }
    default:
      return { title: n.kind, sub: '', tone: '' }
  }
}

function ago(ts, locale, t) {
  const s = Math.max(0, (Date.now() - new Date(ts).getTime()) / 1000)
  if (!isFinite(s)) return ''
  if (s < 45) return t('just now')
  const rtf = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' })
  if (s < 3600) return rtf.format(-Math.round(s / 60), 'minute')
  if (s < 86400) return rtf.format(-Math.round(s / 3600), 'hour')
  return rtf.format(-Math.round(s / 86400), 'day')
}

export default function NotificationsBell({ items, lastSeenId, onSeen, onOpen }) {
  const { t, locale } = useI18n()
  const [open, setOpen] = useState(false)
  const [snapshotSeen, setSnapshotSeen] = useState(0)
  const ref = useRef(null)
  const unread = useMemo(() => items.filter((n) => n.id > lastSeenId).length, [items, lastSeenId])

  useEffect(() => {
    if (!open) return undefined
    const close = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [open])

  const toggle = () => {
    if (!open) {
      setSnapshotSeen(lastSeenId)          // keep unread items highlighted while the panel is open
      if (items.length) onSeen(items[0].id)
    }
    setOpen(!open)
  }

  return (
    <div className="notif-wrap" ref={ref}>
      <button className="btn notif-btn" onClick={toggle} title={t('Notifications')} aria-label={t('Notifications')}>
        🔔{unread > 0 && <span className="notif-badge">{unread > 99 ? '99+' : unread}</span>}
      </button>
      {open && (
        <div className="notif-panel">
          <div className="notif-head">{t('Notifications')}</div>
          {items.length === 0 && <div className="notif-empty">{t('No events yet')}</div>}
          {items.map((n) => {
            const v = describe(n, t)
            return (
              <button key={n.id} className={`notif-item${n.id > snapshotSeen ? ' unread' : ''} tone-${v.tone}`}
                onClick={() => { setOpen(false); onOpen(n) }}>
                <span className="notif-icon">{ICONS[n.kind] || '•'}</span>
                <span className="notif-body">
                  <span className="notif-title">{v.title}</span>
                  {v.sub && <span className="notif-sub">{v.sub}</span>}
                </span>
                <span className="notif-time">{ago(n.ts, locale, t)}</span>
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}

export function Toasts({ toasts, onClose, onOpen }) {
  const { t } = useI18n()
  return (
    <div className="toast-stack">
      {toasts.map((n) => {
        const v = describe(n, t)
        return (
          <div key={n.id} className={`toast tone-${v.tone}`} onClick={() => { onClose(n.id); onOpen(n) }}>
            <span className="notif-icon">{ICONS[n.kind] || '•'}</span>
            <span className="notif-body"><span className="notif-title">{v.title}</span>{v.sub && <span className="notif-sub">{v.sub}</span>}</span>
          </div>
        )
      })}
    </div>
  )
}
