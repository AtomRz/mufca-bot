import React, { useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'
import { SimScopeFields, SimStatus, BarCoverageWarning, useSimJob } from './InsightsPanel'

const faint = { color: 'var(--text-faint)' }
const th = { textAlign: 'left', fontWeight: 500, padding: '2px 10px 2px 0', color: 'var(--text-faint)', whiteSpace: 'nowrap' }
const td = { padding: '2px 10px 2px 0', verticalAlign: 'top', whiteSpace: 'nowrap' }
const signed = (v, d = 2) => `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`
const VERDICT = { holds: '✅', fails: '❌', mixed: '🟨', thin: '⬜' }
const SCALP_TIMEFRAMES = ['5m', '15m', '1m']
const has = (v) => v !== null && v !== undefined
const exitLabel = (t, x) => {
  if (has(x.tp_r)) return t('range side / {r}R', { r: x.tp_r })
  if (!has(x.sl_atr)) return t('wick / {tp} ATR', { tp: x.tp_atr })
  return has(x.tp_atr) ? `${x.sl_atr} / ${x.tp_atr}` : `${x.sl_atr} / ${t('mean')}`
}
const MIN_BARS = 600 // matches the server's bound (num_bars: 600..20000)

function PairBlock({ ticker, tf, r }) {
  const { t } = useI18n()
  return (
    <div style={{ fontSize: 12, marginBottom: 16 }}>
      <div style={{ fontWeight: 600 }}>{ticker} {tf}</div>
      <div style={faint}>
        {t('{bars} bars · median ATR {atr}% of price · round-trip cost {cost}%', { bars: r.bars, atr: r.atr_pct.toFixed(3), cost: r.cost_pct.toFixed(3) })}
        {r.cost_to_atr !== null && r.cost_to_atr !== undefined && ` · ${t('cost = {x}× ATR', { x: r.cost_to_atr.toFixed(2) })}`}
      </div>
      <div className="table-wrap">
        <table style={{ borderCollapse: 'collapse', marginTop: 4 }}>
          <thead>
            <tr>
              <th style={th}>{t('entry idea')}</th><th style={th}>{t('stop / target (ATR)')}</th><th style={th}>{t('trades')}</th>
              <th style={th}>{t('win')}</th><th style={th}>{t('gross avg')}</th><th style={th}>{t('net avg')}</th>
              <th style={th}>{t('net total')}</th><th style={th}>{t('early net')}</th><th style={th}>{t('late net')}</th><th style={th}></th>
            </tr>
          </thead>
          <tbody>
            {r.rows.map((row) => (
              <tr key={`${row.variant}-${row.sl_atr}-${row.tp_atr}-${row.tp_r}`}>
                <td style={td}>{row.variant}</td>
                <td style={td}>{exitLabel(t, row)}</td>
                <td style={td}>{row.total.n}</td>
                <td style={td}>{Math.round(row.total.win_rate * 100)}%</td>
                <td style={td}>{signed(row.total.gross_avg, 3)}</td>
                <td style={td}>{signed(row.total.avg, 3)}</td>
                <td style={td}>{signed(row.total.total, 1)}</td>
                <td style={td}>{signed(row.early.total, 1)} <span style={faint}>n={row.early.n}</span></td>
                <td style={td}>{signed(row.late.total, 1)} <span style={faint}>n={row.late.n}</span></td>
                <td style={td}>{VERDICT[row.verdict]}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

export default function ScalpSimPanel({ config }) {
  const { t } = useI18n()
  const [ticker, setTicker] = useState('')
  const [tf, setTf] = useState('')
  const [numBars, setNumBars] = useState(9900)
  const [fee, setFee] = useState('')
  const [slip, setSlip] = useState('')
  const [family, setFamily] = useState('revert')
  const [maker, setMaker] = useState(false)
  const sim = useSimJob('scalpsim')
  const result = sim.job?.status === 'done' ? sim.job.result : null
  const ranBars = sim.job?.params?.num_bars ?? numBars

  const start = () => {
    if (!Number.isInteger(numBars) || numBars < MIN_BARS || numBars > 20000) {
      sim.setError(`Bars must be a whole number between ${MIN_BARS} and 20000`)
      return
    }
    const num = (v) => (v === '' || Number.isNaN(Number(v)) ? null : Number(v))
    sim.start(() => api.runScalpSim({ ticker, tf, numBars, fee: num(fee) ?? (maker ? 0.03 : null), slip: num(slip) ?? (maker ? 0 : null), family }))
  }

  const rows = []
  Object.entries(result?.results || {}).forEach(([tk, perTf]) => {
    Object.entries(perTf).forEach(([f, r]) => rows.push({ ticker: tk, tf: f, r }))
  })

  return (
    <div className="panel">
      <h3 className="panel-title">{t('Scalping check')}</h3>
      <p style={{ fontSize: 12, ...faint, marginBottom: 12 }}>
        {t('Does a 5m/15m scalping entry logic earn money AFTER fees and slippage? Mean reversion (default): fades of the VWAP ±2σ band, of a range extreme and of an RSI(5) extreme beyond the Bollinger band, only in a flat market, target = the mean, three stop sizes. Trend / pullback (measured earlier, nothing held): VWAP pullback, EMA20 pullback, range break × three stop/target presets in ATR multiples. Liquidity sweep: a take-out of the 30-bar high/low with a reclaim, or followed by a fair-value gap, stop behind the swept extreme, target 1.5 / 2 / 2.5 ATR. NYSE-open range breakout: first 15 minutes after the NYSE open (DST and holidays respected), one trade a day, stop at the other side of the range, target 1R / 1.5R / 2R. Order book, open interest and macro-event ideas cannot be tested here (no such history is stored). Entry at the open of the bar after the signal, one position at a time, a bar that contains both stop and target counts as a stop, time stop after 30 bars. Net PnL is compared in the older 60% and the newest 40% of the bars: ✅ = positive in BOTH windows with enough trades, ❌ = not positive in either, 🟨 = mixed, ⬜ = too few trades. Read the cost vs ATR line first: when the cost is a large part of a typical bar, little can survive. Many rows are tested, so a few look good by chance: forward-test before building anything. Measurement only: nothing is applied and no live signal is produced.')}
      </p>
      <SimScopeFields
        pairs={config.pairs} timeframes={SCALP_TIMEFRAMES} ticker={ticker} setTicker={setTicker} tf={tf} setTf={setTf}
        numBars={numBars} setNumBars={setNumBars}
        extra={
          <>
            <div>
              <label style={{ display: 'block', fontSize: 11, ...faint, marginBottom: 4 }}>{t('Entry ideas')}</label>
              <select value={family} onChange={(e) => setFamily(e.target.value)}>
                <option value="revert">{t('Mean reversion')}</option>
                <option value="trend">{t('Trend / pullback')}</option>
                <option value="sweep">{t('Liquidity sweep (+FVG)')}</option>
                <option value="session">{t('NYSE-open range breakout')}</option>
                <option value="all">{t('All of them')}</option>
              </select>
            </div>
            <div>
              <label style={{ display: 'block', fontSize: 11, ...faint, marginBottom: 4 }}>{t('Costs')}</label>
              <select value={maker ? 'maker' : 'taker'} onChange={(e) => setMaker(e.target.value === 'maker')} title={t('Maker = best case for limit orders: 0.03% round trip and no slippage. Assumes every limit order fills at the exact price, so it is an upper bound.')}>
                <option value="taker">{t('Market orders (default)')}</option>
                <option value="maker">{t('Limit orders, best case')}</option>
              </select>
            </div>
            <div>
              <label style={{ display: 'block', fontSize: 11, ...faint, marginBottom: 4 }}>{t('Fee, % round trip')}</label>
              <input type="number" value={fee} placeholder={maker ? '0.03' : '0.10'} min={0} max={2} step={0.01} onChange={(e) => setFee(e.target.value)} style={{ width: 80 }} />
            </div>
            <div>
              <label style={{ display: 'block', fontSize: 11, ...faint, marginBottom: 4 }}>{t('Slippage, % per side')}</label>
              <input type="number" value={slip} placeholder={maker ? '0' : '0.01'} min={0} max={1} step={0.01} onChange={(e) => setSlip(e.target.value)} style={{ width: 80 }} />
            </div>
            <button onClick={start} disabled={sim.running}>{sim.running ? t('Running…') : t('Run check')}</button>
          </>
        }
      />
      <SimStatus sim={sim} />
      {result && !sim.running && (
        <>
          <BarCoverageWarning coverage={result.bar_coverage} requested={ranBars} />
          <p style={{ fontSize: 12, marginBottom: 8 }}>
            {t('Fee {fee}% round trip + slippage {slip}% per side · early window = oldest {pct}% of the bars · nothing applied', { fee: result.fee_pct, slip: result.slip_pct, pct: Math.round(result.train_fraction * 100) })}
          </p>
          {result.fee_pct + 2 * result.slip_pct <= 0.07 && (
            <p style={{ fontSize: 12, color: 'var(--accent)', marginBottom: 8 }}>
              {t('Low-cost assumption: every entry and exit is modelled as a limit order filled at the exact price. Real limit orders miss fills (mostly the winners) and can sit behind others, so read this as an upper bound.')}
            </p>
          )}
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
                  <div>{t('🔗 Holds on every pair of the same timeframe')}</div>
                  {result.consistent.map((c) => (
                    <div key={`${c.tf}-${c.variant}-${c.sl_atr}-${c.tp_atr}-${c.tp_r}`}>✅ {c.tf}: {c.variant} {exitLabel(t, c)} <span style={faint}>({c.pairs.join(', ')})</span></div>
                  ))}
                </>
              ) : (
                <div>{t('No variant is profitable net of costs in both windows on every pair of a timeframe.')}</div>
              )}
            </div>
          )}
          <p style={{ fontSize: 11, ...faint }}>{t('Also in Discord: !scalpsim.')}</p>
        </>
      )}
    </div>
  )
}
