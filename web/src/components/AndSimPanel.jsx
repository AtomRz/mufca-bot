import React, { useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'
import { SimScopeFields, SimStatus, BarCoverageWarning, useSimJob, barsError } from './InsightsPanel'

const faint = { color: 'var(--text-faint)' }
const th = { textAlign: 'left', fontWeight: 500, padding: '2px 10px 2px 0', color: 'var(--text-faint)', whiteSpace: 'nowrap' }
const td = { padding: '2px 10px 2px 0', verticalAlign: 'top', whiteSpace: 'nowrap' }
const signed = (v, d = 2) => `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`
const VERDICT = { helps: '✅', hurts: '❌', mixed: '🟨', too_few: '⬜' }
const mark = (v) => (v === null || v === undefined ? '—' : v ? '✅' : '❌')

function PairBlock({ ticker, tf, r, defs, scopes }) {
  const { t } = useI18n()
  const bu = r.baseline_u.total
  return (
    <div style={{ fontSize: 12, marginBottom: 18 }}>
      <div style={{ fontWeight: 600 }}>{ticker} {tf}</div>
      <div style={faint}>
        {t('baseline (current filter set): {n} trades, net {net}; U-track: {un} trades, net {unet}, win {win}%', {
          n: r.baseline.total.n, net: signed(r.baseline.total.total), un: bu.n, unet: signed(bu.total), win: Math.round(bu.win_rate * 100),
        })}
      </div>
      {Object.keys(defs).map((def) => (
        <div key={def} style={{ marginTop: 6 }}>
          <div style={faint}>{t('Andean confirms = {what}', { what: t(defs[def]) })}</div>
          <div className="table-wrap">
            <table style={{ borderCollapse: 'collapse', marginTop: 2 }}>
              <thead>
                <tr>
                  <th style={th}>{t('scope')}</th>
                  <th style={th}>{t('confirmed')}</th>
                  <th style={th}>{t('not confirmed')}</th>
                  <th style={th}>{t('block unconfirmed')}</th>
                  <th style={th}>{t('early / late')}</th>
                  <th style={th}></th>
                </tr>
              </thead>
              <tbody>
                {r.rules.filter((x) => x.definition === def && x.confirmed.total.n + x.unconfirmed.total.n > 0).map((x) => {
                  const c = x.confirmed.total
                  const u = x.unconfirmed.total
                  const d = x.delta
                  return (
                    <tr key={x.scope}>
                      <td style={td}>{t(scopes[x.scope])}</td>
                      <td style={td}>n={c.n} <span style={faint}>avg {signed(c.avg, 3)} · win {Math.round(c.win_rate * 100)}%</span></td>
                      <td style={td}>n={u.n} <span style={faint}>avg {signed(u.avg, 3)} · win {Math.round(u.win_rate * 100)}%</span></td>
                      <td style={td}>{signed(d.gain)}{d.z !== null && <span style={faint}> z={d.z.toFixed(1)}</span>} <span style={faint}>({d.extra_trades >= 0 ? '+' : ''}{d.extra_trades})</span></td>
                      <td style={td}>{signed(d.early)} / {signed(d.late)}</td>
                      <td style={td} title={d.verdict === 'too_few' ? t('too few blocked trades to judge') : undefined}>{VERDICT[d.verdict]}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      ))}
      {r.recent.length > 0 && (
        <div style={{ marginTop: 8 }}>
          <div style={faint}>{t('Latest U-track trades: signal bar open (UTC), Andean oscillator / signal line, does Andean confirm (vs line / vs zero)')}</div>
          <div className="table-wrap">
            <table style={{ borderCollapse: 'collapse', marginTop: 2 }}>
              <thead>
                <tr>
                  <th style={th}>{t('bar')}</th><th style={th}>{t('side')}</th><th style={th}>{t('regime')}</th>
                  <th style={th}>{t('net')}</th><th style={th}>{t('exit')}</th>
                  <th style={th}>{t('osc / signal')}</th><th style={th}>{t('vs line')}</th><th style={th}>{t('vs zero')}</th>
                </tr>
              </thead>
              <tbody>
                {r.recent.map((x, i) => (
                  <tr key={`${x.ts}-${i}`}>
                    <td style={td}>{x.ts}</td>
                    <td style={td}>{x.side}</td>
                    <td style={td}>{x.regime || '—'}</td>
                    <td style={td}>{signed(x.net)}</td>
                    <td style={td}>{x.exit_type || '—'}</td>
                    <td style={td}>{x.osc.toFixed(3)} / {x.sig.toFixed(3)}</td>
                    <td style={td}>{mark(x.rel)}</td>
                    <td style={td}>{mark(x.sign)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  )
}

export default function AndSimPanel({ config }) {
  const { t } = useI18n()
  const [ticker, setTicker] = useState('')
  const [tf, setTf] = useState('1h')
  const [numBars, setNumBars] = useState(6000)
  const sim = useSimJob('andsim')
  const result = sim.job?.status === 'done' ? sim.job.result : null
  const ranBars = sim.job?.params?.num_bars ?? numBars

  const start = () => {
    const bad = barsError(numBars)
    if (bad) { sim.setError(bad); return }
    sim.start(() => api.runAndSim({ ticker, tf, numBars }))
  }

  const rows = []
  Object.entries(result?.results || {}).forEach(([tk, perTf]) => {
    Object.entries(perTf).forEach(([f, r]) => rows.push({ ticker: tk, tf: f, r }))
  })

  return (
    <div className="panel">
      <h3 className="panel-title">{t('Andean confirmation of U-track')}</h3>
      <p style={{ fontSize: 12, ...faint, marginBottom: 12 }}>
        {t('The U-track fires on a UT Bot flip alone. This replays the pair\'s current filter set and, for 12 rules (two readings of "Andean confirms" × six scopes), removes the U entries Andean does not confirm and compares the net PnL (fee per trade deducted) with the baseline in the older 60% and the newest 40% of the history. ✅ = more money than the baseline in BOTH windows (and at least 10 trades blocked), ❌ = less in both, 🟨 = mixed, ⬜ = too few blocked trades to judge. z = the gain in units of the noise of the trades the two variants do not share. 12 rules are tested per pair, so one can look good by chance: only a rule that helps in both windows on every pair is worth acting on. Measurement only: nothing is applied.')}
      </p>
      <SimScopeFields
        pairs={config.pairs} timeframes={config.timeframes} ticker={ticker} setTicker={setTicker} tf={tf} setTf={setTf}
        numBars={numBars} setNumBars={setNumBars}
        extra={<button onClick={start} disabled={sim.running}>{sim.running ? t('Running…') : t('Run check')}</button>}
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
            : rows.map(({ ticker: tk, tf: f, r }) => (
              <PairBlock key={`${tk}-${f}`} ticker={tk} tf={f} r={r} defs={result.definitions} scopes={result.scopes} />
            ))}
          {rows.length > 0 && (
            <div style={{ fontSize: 12, marginBottom: 10 }}>
              {(result.consistent || []).length > 0 ? (
                <>
                  <div>{t('🔗 Helps on every pair of the same timeframe')}</div>
                  {result.consistent.map((c) => (
                    <div key={`${c.tf}-${c.definition}-${c.scope}`}>
                      ✅ {c.tf}: {t('block')} {t(result.scopes[c.scope])} {t('without Andean confirmation')} ({c.definition}) <span style={faint}>({c.pairs.join(', ')})</span>
                    </div>
                  ))}
                </>
              ) : (
                <div>{t('No rule helps in both windows on every pair of a timeframe.')}</div>
              )}
            </div>
          )}
          <p style={{ fontSize: 11, ...faint }}>
            {t('A rule that holds up would become one more Entry switch (blocked entries go to shadow tracking). Also in Discord: !andsim.')}
          </p>
        </>
      )}
    </div>
  )
}
