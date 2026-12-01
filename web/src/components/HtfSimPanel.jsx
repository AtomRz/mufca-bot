import React, { useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'
import { SimScopeFields, SimStatus, BarCoverageWarning, useSimJob, barsError } from './InsightsPanel'

const faint = { color: 'var(--text-faint)' }
const th = { textAlign: 'left', fontWeight: 500, padding: '2px 10px 2px 0', color: 'var(--text-faint)', whiteSpace: 'nowrap' }
const td = { padding: '2px 10px 2px 0', verticalAlign: 'top', whiteSpace: 'nowrap' }
const signed = (v, d = 2) => `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`
const VERDICT = { helps: '✅', hurts: '❌', mixed: '🟨' }

function PairBlock({ ticker, tf, r }) {
  const { t } = useI18n()
  return (
    <div style={{ fontSize: 12, marginBottom: 16 }}>
      <div style={{ fontWeight: 600 }}>{ticker} {tf}</div>
      <div style={faint}>
        {t('current HTF {htf}; HTF filter in the live set: {state}', { htf: r.base.toUpperCase(), state: r.htf_filter_on_live ? t('on') : t('OFF (forced on for this comparison)') })}
      </div>
      <div className="table-wrap">
        <table style={{ borderCollapse: 'collapse', marginTop: 4 }}>
          <thead>
            <tr>
              <th style={th}>{t('variant')}</th><th style={th}>{t('trades')}</th><th style={th}>{t('win')}</th>
              <th style={th}>{t('avg net')}</th><th style={th}>{t('net total')}</th>
              <th style={th}>{t('early net')}</th><th style={th}>{t('late net')}</th>
              <th style={th}>{t('vs current')}</th><th style={th}>{t('early / late')}</th><th style={th}></th>
            </tr>
          </thead>
          <tbody>
            {r.variants.map((v) => {
              const d = v.delta
              return (
                <tr key={v.name} style={v.is_base ? { fontWeight: 600 } : undefined}>
                  <td style={td}>{v.name === 'off' ? t('HTF filter off') : (v.name.endsWith(' dir') ? `HTF ${v.name.slice(0, -4)} ${t('by FRAMA direction')}` : `HTF ${v.name} ${t('by line')}${v.is_base ? ` (${t('current')})` : ''}`)}</td>
                  <td style={td}>{v.total.n}</td>
                  <td style={td}>{Math.round(v.total.win_rate * 100)}%</td>
                  <td style={td}>{signed(v.total.avg, 3)}</td>
                  <td style={td}>{signed(v.total.total)}</td>
                  <td style={td}>{signed(v.early.total)} <span style={faint}>n={v.early.n}</span></td>
                  <td style={td}>{signed(v.late.total)} <span style={faint}>n={v.late.n}</span></td>
                  <td style={td}>{d ? <>{signed(d.gain)}{d.z !== null && <span style={faint}> z={d.z.toFixed(1)}</span>} <span style={faint}>({d.extra_trades >= 0 ? '+' : ''}{d.extra_trades})</span></> : '—'}</td>
                  <td style={td}>{d ? `${signed(d.early)} / ${signed(d.late)}` : '—'}</td>
                  <td style={td}>{d ? VERDICT[d.verdict] : ''}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

export default function HtfSimPanel({ config }) {
  const { t } = useI18n()
  const [ticker, setTicker] = useState('')
  const [tf, setTf] = useState('1h')
  const [numBars, setNumBars] = useState(6000)
  const [htf, setHtf] = useState('4h')
  const sim = useSimJob('htfsim')
  const result = sim.job?.status === 'done' ? sim.job.result : null
  const ranBars = sim.job?.params?.num_bars ?? numBars

  const start = () => {
    const bad = barsError(numBars)
    if (bad) { sim.setError(bad); return }
    sim.start(() => api.runHtfSim({ ticker, tf, numBars, htf }))
  }

  const rows = []
  Object.entries(result?.results || {}).forEach(([tk, perTf]) => {
    Object.entries(perTf).forEach(([f, r]) => rows.push({ ticker: tk, tf: f, r }))
  })

  return (
    <div className="panel">
      <h3 className="panel-title">{t('HTF timeframe')}</h3>
      <p style={{ fontSize: 12, ...faint, marginBottom: 12 }}>
        {t('One higher timeframe (Settings → HTF) serves every trading timeframe. This replays the pair\'s current filter set (HTF filter forced on) with other HTF candidates and with the HTF filter off, and compares the net PnL (fee per trade deducted) with the current HTF in the older 60% and the newest 40% of the history. ✅ = more money than the current HTF in BOTH windows, ❌ = less in both, 🟨 = mixed. z = the gain in units of the noise of the trades the two variants do not share. A candidate must be longer than the trading timeframe. Measurement only: nothing is applied.')}
      </p>
      <SimScopeFields
        pairs={config.pairs} timeframes={config.timeframes} ticker={ticker} setTicker={setTicker} tf={tf} setTf={setTf}
        numBars={numBars} setNumBars={setNumBars}
        extra={
          <>
            <div>
              <label style={{ display: 'block', fontSize: 11, ...faint, marginBottom: 4 }}>{t('Candidate HTFs')}</label>
              <input type="text" value={htf} placeholder="4h,6h" onChange={(e) => setHtf(e.target.value)} style={{ width: 110 }} />
            </div>
            <button onClick={start} disabled={sim.running}>{sim.running ? t('Running…') : t('Run comparison')}</button>
          </>
        }
      />
      <SimStatus sim={sim} />
      {result && !sim.running && (
        <>
          <BarCoverageWarning coverage={result.bar_coverage} requested={ranBars} />
          <p style={{ fontSize: 12, marginBottom: 8 }}>
            {t('Net of {fee}% fee per trade · early window = oldest {pct}% of the bars · nothing applied', { fee: result.fee_pct, pct: Math.round(result.train_fraction * 100) })}
          </p>
          {(result.skipped || []).map((sk, i) => (
            <p key={`${sk.ticker}-${sk.tf}-${i}`} style={{ fontSize: 12, color: 'var(--short)', marginBottom: 6 }}>
              {t('❌ {ticker} {tf}: skipped — {reason}', { ticker: sk.ticker, tf: sk.tf, reason: sk.reason })}
            </p>
          ))}
          {rows.length === 0
            ? <p style={{ fontSize: 12, ...faint }}>{t('No pair/timeframe produced a result.')}</p>
            : rows.map(({ ticker: tk, tf: f, r }) => <PairBlock key={`${tk}-${f}`} ticker={tk} tf={f} r={r} />)}
          {rows.length > 0 && (
            <div style={{ fontSize: 12, marginBottom: 10 }}>
              {(result.consistent || []).length > 0 ? (
                <>
                  <div>{t('🔗 Helps on every pair of the same timeframe')}</div>
                  {result.consistent.map((c) => (
                    <div key={`${c.tf}-${c.htf}`}>✅ {c.tf}: {c.htf === 'off' ? t('switching the HTF filter off') : `HTF ${c.htf}`} <span style={faint}>({c.pairs.join(', ')})</span></div>
                  ))}
                </>
              ) : (
                <div>{t('No variant beats the current HTF in both windows on every pair of a timeframe.')}</div>
              )}
            </div>
          )}
          <p style={{ fontSize: 11, ...faint }}>
            {t('A different HTF per timeframe would need a per-timeframe setting first. Also in Discord: !htfsim.')}
          </p>
        </>
      )}
    </div>
  )
}
