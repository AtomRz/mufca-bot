import React, { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'

const faint = { color: 'var(--text-faint)' }
const th = { textAlign: 'left', fontWeight: 500, padding: '2px 10px 2px 0', color: 'var(--text-faint)', whiteSpace: 'nowrap' }
const td = { padding: '2px 10px 2px 0', verticalAlign: 'top', whiteSpace: 'nowrap' }
const signed = (v, d = 2) => (typeof v === 'number' ? `${v >= 0 ? '+' : ''}${v.toFixed(d)}` : '—')
const STATUS_ICON = { open: '🟢', closed: '🏁', skipped: '⏭️', error: '⚠️' }

function PairRow({ p, onSaved }) {
  const { t } = useI18n()
  const [margin, setMargin] = useState(String(p.margin_usdt))
  const [err, setErr] = useState('')
  useEffect(() => { setMargin(String(p.margin_usdt)) }, [p.margin_usdt])
  const commit = async () => {
    const v = Number(margin)
    if (margin.trim() === '' || !Number.isFinite(v) || v < 0 || v > 100000 || (v > 0 && v < 1)) {
      setErr(t('Margin must be 0 (off) or between 1 and 100000 USDT'))
      setMargin(String(p.margin_usdt))
      return
    }
    if (v === p.margin_usdt) { setErr(''); return }
    try { await api.setTestnetPair({ ticker: p.ticker, margin_usdt: v }); setErr(''); onSaved() } catch (e) { setErr(String(e.message || e)); setMargin(String(p.margin_usdt)) }
  }
  return (
    <tr>
      <td style={td}>{p.ticker}</td>
      <td style={td}>
        <input
          type="number" min={0} max={100000} step={1} value={margin}
          onChange={(e) => setMargin(e.target.value)} onBlur={commit}
          onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur() }}
          style={{ width: 90, padding: '1px 4px', fontSize: 12 }}
        /> USDT
        {p.margin_usdt === 0 && <span style={{ ...faint, marginLeft: 8 }}>{t('not traded')}</span>}
        {err && <span style={{ color: 'var(--short)', marginLeft: 8 }}>{err}</span>}
      </td>
    </tr>
  )
}

const DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']

function ScheduleBlock({ schedule, onSaved }) {
  const { t } = useI18n()
  const [err, setErr] = useState('')
  const save = async (changes) => {
    try { await api.setTestnetSchedule(changes); setErr(''); onSaved() } catch (e) { setErr(String(e.message || e)) }
  }
  const toggleDay = (i) => save({ days: schedule.days.map((v, k) => (k === i ? !v : v)) })
  return (
    <div style={{ marginBottom: 12, fontSize: 12 }}>
      <p style={{ ...faint, marginBottom: 4 }}>
        {t('Days on which NEW testnet trades may open (UTC day of the signal). A signal on an unticked day is recorded as skipped; open trades are still managed.')}
      </p>
      <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginBottom: 6 }}>
        {DAY_NAMES.map((d, i) => (
          <label key={d} style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
            <input type="checkbox" checked={schedule.days[i]} onChange={() => toggleDay(i)} /> {t(d)}
          </label>
        ))}
      </div>
      <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
        <input type="checkbox" checked={schedule.skip_holidays} onChange={() => save({ skip_holidays: !schedule.skip_holidays })} />
        {t('Do not trade on NYSE holidays')}
      </label>
      {schedule.blocked_now && <p style={{ color: 'var(--accent)', marginTop: 4 }}>⏸ {t('New trades are paused right now')}: {schedule.blocked_now}</p>}
      {err && <p style={{ color: 'var(--short)', marginTop: 4 }}>{err}</p>}
    </div>
  )
}

export default function TestnetPanel({ lastEvent }) {
  const { t } = useI18n()
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [test, setTest] = useState(null)
  const [testing, setTesting] = useState(false)

  const load = useCallback(() => {
    api.getTestnet().then((d) => { setData(d); setError('') }).catch((e) => setError(String(e.message || e)))
  }, [])

  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (lastEvent && (lastEvent.type === 'testnet_trade' || lastEvent.type === 'scan_tick')) load()
  }, [lastEvent, load])

  const runTest = async () => {
    setTesting(true)
    setTest(null)
    try { setTest(await api.testTestnet()) } catch (e) { setTest({ ok: false, error: String(e.message || e) }) } finally { setTesting(false) }
  }

  const s = data?.summary
  return (
    <div className="panel">
      <h3 className="panel-title">{t('Testnet trading')}</h3>
      <p style={{ fontSize: 12, ...faint, marginBottom: 12 }}>
        {t('The bot mirrors every A-/U-track trade on the Gate.io TESTNET (demo money) while the header switch is ON: market entry with the margin set for the pair and the leverage the signal recommends, exchange-side stop, half of the position at TP1, the rest at TP2, the stop moves after TP1. Testnet fills differ from the real market (spread, depth, slippage), so judge the signals by the History tab and use this to check the execution chain.')}
      </p>
      {error && <p style={{ fontSize: 12, color: 'var(--short)' }}>{error}</p>}
      {data && (
        <p style={{ fontSize: 12, marginBottom: 10 }}>
          {data.enabled ? '🟢 ' + t('ON') : '⚪ ' + t('OFF')}
          {!data.has_keys && <span style={{ color: 'var(--short)' }}> · {t('keys are not set in the container environment')}</span>}
        </p>
      )}
      {data?.pairs?.length > 0 && (
        <div style={{ marginBottom: 12 }}>
          <p style={{ fontSize: 12, ...faint, marginBottom: 4 }}>
            {t('Margin per trade for each pair. 0 = the pair is not traded. Trades open only while the header switch is ON.')}
          </p>
          <table style={{ borderCollapse: 'collapse', fontSize: 12 }}>
            <thead><tr><th style={th}>{t('pair')}</th><th style={th}>{t('margin per trade')}</th></tr></thead>
            <tbody>{data.pairs.map((p) => <PairRow key={p.ticker} p={p} onSaved={load} />)}</tbody>
          </table>
        </div>
      )}
      {data?.schedule && <ScheduleBlock schedule={data.schedule} onSaved={load} />}
      {data?.open_check?.length > 0 && (
        <div style={{ fontSize: 12, marginBottom: 10 }}>
          {data.open_check.map((o) => (
            <div key={o.key}>
              🟢 {o.ticker} {o.tf} {String(o.track).toUpperCase()} {o.side} · {o.held == null ? '?' : o.held} {t('contracts')} · {t('stop')} {o.sl}{' '}
              {o.stop_on_exchange === true && <span style={{ color: 'var(--long)' }}>✅ {t('on the exchange')}</span>}
              {o.stop_on_exchange === false && <span style={{ color: 'var(--short)' }}>❌ {t('NOT on the exchange')}</span>}
              {o.stop_on_exchange == null && <span style={faint}>❓ {t('could not check')}</span>}
            </div>
          ))}
        </div>
      )}
      {s && (
        <p style={{ fontSize: 12, marginBottom: 10 }}>
          {t('Closed {n} · open {o} · win rate {w} · PnL {p} USDT · fees {f} USDT', {
            n: s.closed, o: s.open, w: s.win_rate == null ? '—' : `${Math.round(s.win_rate * 100)}%`, p: signed(s.pnl_usdt), f: s.fees_usdt.toFixed(2),
          })}
        </p>
      )}
      <div style={{ marginBottom: 12 }}>
        <button onClick={runTest} disabled={testing}>{testing ? t('Checking…') : t('Test connection')}</button>
        {test && (
          <span style={{ fontSize: 12, marginLeft: 10, color: test.ok ? 'var(--long)' : 'var(--short)' }}>
            {test.ok
              ? t('OK · balance {free} / {total} USDT', { free: test.balance_usdt?.free ?? '?', total: test.balance_usdt?.total ?? '?' })
              : test.error}
          </span>
        )}
      </div>
      {data && data.records.length === 0 && <p style={{ fontSize: 12, ...faint }}>{t('No testnet trades yet.')}</p>}
      {data && data.records.length > 0 && (
        <div className="table-wrap">
          <table style={{ borderCollapse: 'collapse', fontSize: 12 }}>
            <thead>
              <tr>
                <th style={th}></th><th style={th}>{t('opened')}</th><th style={th}>{t('pair')}</th><th style={th}>{t('track')}</th><th style={th}>{t('side')}</th>
                <th style={th}>{t('lev')}</th><th style={th}>{t('contracts')}</th><th style={th}>{t('entry')}</th><th style={th}>{t('result')}</th><th style={th}>{t('PnL USDT')}</th><th style={th}>{t('note')}</th>
              </tr>
            </thead>
            <tbody>
              {data.records.map((r) => (
                <tr key={r.key}>
                  <td style={td}>{STATUS_ICON[r.status] || ''}</td>
                  <td style={td}>{r.created_ms ? new Date(r.created_ms).toLocaleString() : ''}</td>
                  <td style={td}>{r.ticker} {r.tf}</td>
                  <td style={td}>{String(r.track).toUpperCase()}</td>
                  <td style={td}>{r.side}</td>
                  <td style={td}>{r.lev ? `${r.lev}x` : ''}</td>
                  <td style={td}>{r.contracts ?? ''}</td>
                  <td style={td}>{r.entry_fill ?? r.entry_plan}</td>
                  <td style={td}>{r.result || r.status}</td>
                  <td style={{ ...td, color: r.pnl_usdt > 0 ? 'var(--long)' : r.pnl_usdt < 0 ? 'var(--short)' : undefined }}>{signed(r.pnl_usdt)}</td>
                  <td style={{ ...td, ...faint, whiteSpace: 'normal', maxWidth: 320 }}>{r.note || ''}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
