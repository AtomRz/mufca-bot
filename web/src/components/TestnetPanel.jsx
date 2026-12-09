import React, { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'

const faint = { color: 'var(--text-faint)' }
const th = { textAlign: 'left', fontWeight: 500, padding: '2px 10px 2px 0', color: 'var(--text-faint)', whiteSpace: 'nowrap' }
const td = { padding: '2px 10px 2px 0', verticalAlign: 'top', whiteSpace: 'nowrap' }
const signed = (v, d = 2) => (typeof v === 'number' ? `${v >= 0 ? '+' : ''}${v.toFixed(d)}` : '—')
const STATUS_ICON = { open: '🟢', closed: '🏁', skipped: '⏭️', error: '⚠️' }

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
        {t('The bot mirrors every A-/U-track trade on the Gate.io TESTNET (demo money) while the header switch is ON: market entry with the margin you set and the leverage the signal recommends, exchange-side stop, half of the position at TP1, the rest at TP2, the stop moves after TP1. Testnet fills differ from the real market (spread, depth, slippage), so judge the signals by the History tab and use this to check the execution chain.')}
      </p>
      {error && <p style={{ fontSize: 12, color: 'var(--short)' }}>{error}</p>}
      {data && (
        <p style={{ fontSize: 12, marginBottom: 10 }}>
          {data.enabled ? '🟢 ' + t('ON') : '⚪ ' + t('OFF')} · {t('margin {m} USDT per trade', { m: data.margin_usdt })}
          {!data.has_keys && <span style={{ color: 'var(--short)' }}> · {t('keys are not set in the container environment')}</span>}
        </p>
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
