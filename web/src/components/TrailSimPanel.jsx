import React, { useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'
import { SimScopeFields, SimStatus, BarCoverageWarning, useSimJob, barsError } from './InsightsPanel'

const faint = { color: 'var(--text-faint)' }
const th = { textAlign: 'left', fontWeight: 500, padding: '2px 10px 2px 0', color: 'var(--text-faint)', whiteSpace: 'nowrap' }
const td = { padding: '2px 10px 2px 0', verticalAlign: 'top', whiteSpace: 'nowrap' }
const signed = (v, d = 2) => `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`
const VERDICT = { helps: '✅', hurts: '❌', mixed: '🟨' }

function VariantRows({ rows }) {
  return rows.map((v) => (
    <tr key={v.name}>
      <td style={td}>{v.name}</td>
      <td style={td}>{v.n}</td>
      <td style={td}>{signed(v.gain)}{v.z !== null && <span style={faint}> z={v.z.toFixed(1)}</span>}</td>
      <td style={td}>{v.better} / {v.worse}</td>
      <td style={td}>{v.top5_share !== null ? `${Math.round(v.top5_share * 100)}%` : '—'}</td>
      <td style={td}>{signed(v.d_early)} / {signed(v.d_late)}</td>
      <td style={td}>{VERDICT[v.verdict]}</td>
    </tr>
  ))
}

function GridBlock({ grid }) {
  const { t } = useI18n()
  const fracs = grid.fracs
  return (
    <div style={{ marginTop: 8 }}>
      <div style={faint}>{t('Exit grid: gain vs current exits, taken trades (rows = TP2 as × TP1, columns = stop after TP1 as a fraction of TP1)')}</div>
      <div className="table-wrap">
        <table style={{ borderCollapse: 'collapse', marginTop: 4 }}>
          <thead>
            <tr>
              <th style={th}>TP2</th>
              {fracs.map((f) => <th key={f} style={th}>{f}{f === grid.live_frac ? ` (${t('current')})` : ''}</th>)}
            </tr>
          </thead>
          <tbody>
            {grid.tp2_values.map((k2) => (
              <tr key={String(k2)}>
                <td style={td}>{k2 === null ? t('current') : `${k2}×`}</td>
                {fracs.map((f) => {
                  const c = grid.taken.find((x) => x.tp2 === k2 && x.frac === f)
                  if (!c || c.is_current) return <td key={f} style={td}>—</td>
                  return (
                    <td key={f} style={td} title={`early ${signed(c.d_early)} / late ${signed(c.d_late)} · without top-5 ${signed(c.gain_without_top5)}`}>
                      {signed(c.gain, 1)} {VERDICT[c.verdict]}
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function PairBlock({ ticker, tf, r }) {
  const { t } = useI18n()
  const b = r.baseline
  return (
    <div style={{ fontSize: 12, marginBottom: 16 }}>
      <div style={{ fontWeight: 600 }}>{ticker} {tf}</div>
      <div style={faint}>
        {t('current exits: {n} taken trades, net {total}, avg {avg}', { n: b.n, total: signed(b.total), avg: signed(b.avg, 3) })}
      </div>
      {r.check.mismatch > 0 && (
        <div style={{ color: 'var(--short)' }}>
          {t('⚠️ replay differs from the backtest on {m}/{n} trades', { m: r.check.mismatch, n: r.check.replayed })}
        </div>
      )}
      <div className="table-wrap">
        <table style={{ borderCollapse: 'collapse', marginTop: 4 }}>
          <thead>
            <tr>
              <th style={th}>{t('variant')}</th><th style={th}>{t('trades')}</th><th style={th}>{t('gain vs current')}</th>
              <th style={th}>{t('better / worse')}</th><th style={th}>{t('top-5 share')}</th>
              <th style={th}>{t('early / late')}</th><th style={th}></th>
            </tr>
          </thead>
          <tbody>
            <VariantRows rows={r.taken} />
          </tbody>
        </table>
      </div>
      {r.grid && <GridBlock grid={r.grid} />}
      <div style={{ ...faint, marginTop: 4 }}>
        {t('All raw triggers (robustness)')}: {r.all.map((v) => `${v.name.replace(', no TP2', '')} ${signed(v.gain, 1)} ${VERDICT[v.verdict]}`).join(' · ')}
      </div>
    </div>
  )
}

export default function TrailSimPanel({ config }) {
  const { t } = useI18n()
  const [ticker, setTicker] = useState('')
  const [tf, setTf] = useState('')
  const [numBars, setNumBars] = useState(9900)
  const [slip, setSlip] = useState('0.03')
  const sim = useSimJob('trailsim')
  const result = sim.job?.status === 'done' ? sim.job.result : null
  const ranBars = sim.job?.params?.num_bars ?? numBars

  const start = () => {
    const bad = barsError(numBars)
    if (bad) { sim.setError(bad); return }
    sim.start(() => api.runTrailSim({ ticker, tf, numBars, slip }))
  }

  const rows = []
  Object.entries(result?.results || {}).forEach(([tk, perTf]) => {
    Object.entries(perTf).forEach(([f, r]) => rows.push({ ticker: tk, tf: f, r }))
  })

  return (
    <div className="panel">
      <h3 className="panel-title">{t('Trailing stop and exit grid')}</h3>
      <p style={{ fontSize: 12, ...faint, marginBottom: 12 }}>
        {t('After TP1 the bot banks half, moves the stop and waits for the fixed TP2. This replays the taken trades with a trailing stop on the second half instead (best excursion minus m × ATR, with or without TP2, 20 or 40 bars) and compares the net PnL (fee per trade, slippage on trailing fills) with the recorded exits in the older 60% and the newest 40% of the history. ✅ = more money than the current exits in BOTH windows, ❌ = less in both, 🟨 = mixed. top-5 share = the part of the gain made by the five best trades: a gain made of a few runners is not a rule. Below each table is an exit grid: a farther fixed TP2 and a higher stop after TP1 without trailing (a cell is ✅ only with a gain in both windows that survives removing the five best trades). Measurement only: nothing is applied.')}
      </p>
      <SimScopeFields
        pairs={config.pairs} timeframes={config.timeframes} ticker={ticker} setTicker={setTicker} tf={tf} setTf={setTf}
        numBars={numBars} setNumBars={setNumBars}
        extra={
          <>
            <div>
              <label style={{ display: 'block', fontSize: 11, ...faint, marginBottom: 4 }}>{t('Slippage, % per trailing fill')}</label>
              <input type="number" min="0" max="1" step="0.01" value={slip} onChange={(e) => setSlip(e.target.value)} style={{ width: 90 }} />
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
            {t('Net of {fee}% fee per trade and {slip}% slippage on trailing fills · early window = oldest {pct}% of the bars · nothing applied', { fee: result.fee_pct, slip: result.slip_pct, pct: Math.round(result.train_fraction * 100) })}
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
              {(result.grid_consistent || []).length > 0 ? (
                <>
                  <div>{t('🔗 Exit grid: helps (both windows, positive without the 5 best trades) on every pair of the same timeframe')}</div>
                  {result.grid_consistent.map((c) => (
                    <div key={`${c.tf}-${c.tp2}-${c.frac}`}>✅ {c.tf}: {c.tp2 === null ? t('current') : `${c.tp2}×`} TP2, {t('stop after TP1')} {c.frac} <span style={faint}>({c.pairs.join(', ')})</span></div>
                  ))}
                </>
              ) : (
                <div>{t('No exit-grid cell passes the strict rule on every pair of a timeframe.')}</div>
              )}
              {(result.consistent || []).length > 0 ? (
                <>
                  <div>{t('🔗 Beats the current exits on every pair of the same timeframe')}</div>
                  {result.consistent.map((c) => (
                    <div key={`${c.tf}-${c.variant}`}>✅ {c.tf}: {c.variant} <span style={faint}>({c.pairs.join(', ')})</span></div>
                  ))}
                </>
              ) : (
                <div>{t('No variant beats the current exits in both windows on every pair of a timeframe.')}</div>
              )}
            </div>
          )}
          <p style={{ fontSize: 11, ...faint }}>
            {t('A trail has to be amended on the exchange after every bar and holds trades longer: re-run on live trades before building it. Also in Discord: !trailsim.')}
          </p>
        </>
      )}
    </div>
  )
}
