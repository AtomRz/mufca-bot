import React, { useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'
import { SimScopeFields, SimStatus, BarCoverageWarning, useSimJob, barsError } from './InsightsPanel'

const faint = { color: 'var(--text-faint)' }
const th = { textAlign: 'left', fontWeight: 500, padding: '2px 10px 2px 0', color: 'var(--text-faint)', whiteSpace: 'nowrap' }
const td = { padding: '2px 10px 2px 0', verticalAlign: 'top', whiteSpace: 'nowrap' }
const signed = (v, d = 2) => `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`
const VERDICT = { helps: '✅', hurts: '❌', mixed: '🟨', too_few: '⬜' }
const DELAY_CHOICES = ['', '1m', '5m', '15m']

function DelayBlock({ delay, d }) {
  const { t } = useI18n()
  const drops = Object.entries(d.dropped || {}).filter(([, n]) => n > 0)
  return (
    <div style={{ fontSize: 12, marginBottom: 16 }}>
      <div style={{ fontWeight: 600 }}>{t('Wait {delay}', { delay })}</div>
      <div style={faint}>
        {t('{n} replayed trades ({e} independent events), baseline net {total}, avg {avg}', {
          n: d.n_trades, e: d.n_events, total: signed(d.baseline.total), avg: signed(d.baseline.avg, 3),
        })}
      </div>
      {d.check.replayed > 0 && d.check.same_exit < d.check.replayed && (
        <div style={{ color: 'var(--short)' }}>
          {t('⚠️ replay reproduces the stored exit on {m}/{n} trades', { m: d.check.same_exit, n: d.check.replayed })}
        </div>
      )}
      {drops.length > 0 && (
        <div style={faint}>{t('not replayable')}: {drops.map(([k, n]) => `${k} ${n}`).join(', ')}</div>
      )}
      {d.n_trades > 0 && (
        <div className="table-wrap">
          <table style={{ borderCollapse: 'collapse', marginTop: 4 }}>
            <thead>
              <tr>
                <th style={th}>{t('variant')}</th><th style={th}>{t('skipped')}</th><th style={th}>{t('effect')}</th>
                <th style={th}>{t('filter')}</th><th style={th}>{t('later entry')}</th><th style={th}>{t('90% interval')}</th>
                <th style={th}>{t('early / late')}</th><th style={th}></th>
              </tr>
            </thead>
            <tbody>
              {d.variants.map((v) => (
                <tr key={v.name}>
                  <td style={td}>{v.name}</td>
                  <td style={td}>{v.skipped}</td>
                  <td style={td}>{signed(v.effect)}</td>
                  <td style={td}>{signed(v.filter_gain)}</td>
                  <td style={td}>{signed(v.entry_shift)}</td>
                  <td style={td}>[{v.ci90[0].toFixed(1)}, {v.ci90[1].toFixed(1)}]</td>
                  <td style={td}>{signed(v.d_early)} / {signed(v.d_late)}</td>
                  <td style={td}>{VERDICT[v.verdict]}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {d.consistent.length > 0 && (
        <div>✅ {t('helps on every pair with 5+ trades')}: {d.consistent.join(', ')}</div>
      )}
    </div>
  )
}

export default function ConfSimPanel({ config }) {
  const { t } = useI18n()
  const [ticker, setTicker] = useState('')
  const [tf, setTf] = useState('')
  const [numBars, setNumBars] = useState(9900)
  const [delay, setDelay] = useState('')
  const sim = useSimJob('confsim')
  const result = sim.job?.status === 'done' ? sim.job.result : null
  const ranBars = sim.job?.params?.num_bars ?? numBars

  const start = () => {
    const bad = barsError(numBars)
    if (bad) { sim.setError(bad); return }
    sim.start(() => api.runConfSim({ ticker, tf, numBars, delays: delay }))
  }

  const blocks = Object.entries(result?.data || {})

  return (
    <div className="panel">
      <h3 className="panel-title">{t('Entry confirmation on the live bar')}</h3>
      <p style={{ fontSize: 12, ...faint, marginBottom: 12 }}>
        {t('The bot enters at the close of the signal bar. This replays the taken trades on the stored 1m / 5m / 15m candles: once entering at that close, once after a wait at the price of that moment, with the same SL and TP, under rules such as "skip if price already drifted against the entry by 0.25 of the stop distance" or "enter only if price is in favour". Trades are pooled over pairs, and the A- and U-track signals of one bar count as one event. effect = variant net PnL minus baseline over the same trades (filter = what the skipped trades would have earned, later entry = what the new entry price costs). ✅ needs a gain in BOTH halves and a 90% interval above zero, ❌ the opposite, 🟨 mixed, ⬜ fewer than 30 events: no verdict. Only trades inside the stored candle window can be replayed (1m about a month, 5m about six weeks, 15m about four months), so re-run it every few weeks. Measurement only: nothing is applied.')}
      </p>
      <SimScopeFields
        pairs={config.pairs} timeframes={config.timeframes} ticker={ticker} setTicker={setTicker} tf={tf} setTf={setTf}
        numBars={numBars} setNumBars={setNumBars}
        extra={
          <>
            <div>
              <label style={{ display: 'block', fontSize: 11, ...faint, marginBottom: 4 }}>{t('Wait')}</label>
              <select value={delay} onChange={(e) => setDelay(e.target.value)}>
                {DELAY_CHOICES.map((d) => <option key={d} value={d}>{d || t('All waits')}</option>)}
              </select>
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
            {t('Net of {fee}% fee per trade · {n} taken trades · {tests} rules tried (about 1 in 10 looks good by chance) · nothing applied', {
              fee: result.fee_pct, n: result.n_taken, tests: result.n_tests,
            })}
          </p>
          {(result.skipped || []).map((sk, i) => (
            <p key={`${sk.ticker}-${sk.tf}-${i}`} style={{ fontSize: 12, color: 'var(--short)', marginBottom: 6 }}>
              {t('❌ {ticker} {tf}: skipped — {reason}', { ticker: sk.ticker, tf: sk.tf, reason: sk.reason })}
            </p>
          ))}
          {blocks.length === 0
            ? <p style={{ fontSize: 12, ...faint }}>{t('No pair/timeframe produced a result.')}</p>
            : blocks.map(([dl, d]) => <DelayBlock key={dl} delay={dl} d={d} />)}
          <p style={{ fontSize: 11, ...faint }}>
            {t('Positive numbers here come from a few dozen trades: wait for ⬜ to turn into ✅ before building anything. Also in Discord: !confsim.')}
          </p>
        </>
      )}
    </div>
  )
}
