import React, { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'

const small = { fontSize: 12, color: 'var(--text-faint)' }
const day = (ms, locale) => new Date(ms).toLocaleDateString(locale, { year: 'numeric', month: 'short', day: 'numeric' })

/** 🆕 Candle database (candles.db): what is stored, plus the Gate archive import. */
export default function CandleDbSection() {
  const { t, locale } = useI18n()
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try { setData(await api.getCandles()); setError(null) } catch (e) { setError(e.message) }
  }, [])
  const running = !!data?.job?.running
  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (!running) return undefined
    const id = setInterval(load, 4000)
    return () => clearInterval(id)
  }, [running, load])

  const start = async () => {
    setBusy(true)
    try { await api.startCandleImport(); await load() } catch (e) { setError(e.message) } finally { setBusy(false) }
  }
  const stop = async () => { try { await api.stopCandleImport(); await load() } catch (e) { setError(e.message) } }

  const job = data?.job
  const imports = data?.imports || []
  const issue = imports.filter((r) => r.status === 'failed' || r.status === 'unverified')

  return (
    <div className="panel" style={{ marginBottom: 16 }}>
      <h3>{t('Candle database')}{data ? ` · ${data.size_mb} MB` : ''}</h3>
      <p style={small}>
        {t('Gate serves only the last 10 000 candles per timeframe, so the bot keeps its own copy (candles.db). Import fills it with Gate\'s monthly archives — years of history. Every series is first checked against the API bars (prices and volume) and refused if it does not match; existing bars are never overwritten.')}
      </p>
      {error && <p style={{ fontSize: 13, color: 'var(--short)' }}>{error}</p>}
      <div style={{ margin: '8px 0 12px' }}>
        {running
          ? <button onClick={stop}>{t('Stop import')}</button>
          : <button onClick={start} disabled={busy}>{t('Import Gate archives')}</button>}
        {running && (
          <span style={{ ...small, marginLeft: 10 }}>
            {t('{done}/{total} series · now {current} · +{rows} bars', { done: job.done, total: job.total, current: job.current || '…', rows: job.new_rows.toLocaleString(locale) })}
          </span>
        )}
      </div>
      {data && data.coverage.length === 0 && <p style={small}>{t('The database is empty — the collector fills it shortly after start-up.')}</p>}
      {data && data.coverage.length > 0 && (
        <div className="table-wrap">
          <table>
            <thead><tr><th>{t('Pair')}</th><th>{t('TF')}</th><th>{t('Bars')}</th><th>{t('From')}</th><th>{t('To')}</th><th>{t('Gaps')}</th></tr></thead>
            <tbody>
              {data.coverage.map((r) => (
                <tr key={`${r.market}${r.ticker}${r.tf}`}>
                  <td>{r.ticker}</td><td>{r.tf}</td><td>{r.bars.toLocaleString(locale)}</td>
                  <td>{day(r.first_ts, locale)}</td><td>{day(r.last_ts, locale)}</td>
                  <td style={{ color: r.gaps ? 'var(--short)' : undefined }}>{r.gaps || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {issue.length > 0 && (
        <p style={{ ...small, marginTop: 8, whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
          {issue.map((r) => `${r.ticker} ${r.tf}: ${r.months} ${t(r.status === 'failed' ? 'failed' : 'unverified')}${r.note ? ` — ${r.note}` : ''}`).join('\n')}
        </p>
      )}
    </div>
  )
}
