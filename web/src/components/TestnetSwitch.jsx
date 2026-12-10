import React, { useEffect, useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'

/**
 * Header control for the Gate.io TESTNET mirror (demo trading, see app/testnet_trader.py):
 * a switch + the margin put into each testnet trade. The leverage is always the one the
 * signal recommends. OFF = no new testnet trades (open ones are still managed until they
 * close). Real money is never involved: the server builds a sandbox-only client.
 */
export default function TestnetSwitch({ config, onChanged, onOpenTab }) {
  const { t } = useI18n()
  const enabled = !!config?.testnet_trading_enabled
  const hasKeys = !!config?.testnet_has_keys
  const serverMargin = config?.testnet_margin_usdt
  const [margin, setMargin] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    if (serverMargin != null) setMargin(String(serverMargin))
  }, [serverMargin])

  if (!config) return null

  const send = async (changes) => {
    setBusy(true)
    setError('')
    try {
      await api.setTestnetTrading(changes)
      onChanged?.()
    } catch (e) {
      setError(String(e.message || e))
      if (serverMargin != null) setMargin(String(serverMargin))
    } finally {
      setBusy(false)
    }
  }

  const commitMargin = () => {
    const v = Number(margin)
    if (!Number.isFinite(v) || v < 1 || v > 100000) {
      setError(t('Margin must be between 1 and 100000 USDT'))
      if (serverMargin != null) setMargin(String(serverMargin))
      return
    }
    if (v !== serverMargin) send({ margin_usdt: v })
  }

  const title = error
    || (!hasKeys
      ? t('Testnet keys are not set: add GATE_TESTNET_KEY and GATE_TESTNET_SECRET to the container environment')
      : t('Gate TESTNET (demo money): mirrors every A-/U-track trade with the default margin on the right (each pair can have its own switch and margin on the Testnet tab) and the leverage the signal recommends. OFF stops new testnet trades only; open ones are still managed.'))

  return (
    <span className="mode-badge" style={{ display: 'inline-flex', alignItems: 'center', gap: 6, borderColor: error ? 'var(--short)' : undefined }} title={title}>
      <button
        type="button"
        onClick={() => onOpenTab?.()}
        style={{ background: 'none', border: 'none', padding: 0, color: 'inherit', cursor: 'pointer', font: 'inherit' }}
      >
        {t('Testnet')}
      </button>
      <input
        type="checkbox"
        role="switch"
        aria-label={t('Testnet trading')}
        checked={enabled}
        disabled={busy || (!enabled && !hasKeys)}
        onChange={(e) => send({ enabled: e.target.checked })}
      />
      <input
        type="number"
        aria-label={t('Margin per trade, USDT')}
        value={margin}
        min={1}
        max={100000}
        step={1}
        disabled={busy}
        onChange={(e) => setMargin(e.target.value)}
        onBlur={commitMargin}
        onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur() }}
        style={{ width: 64, padding: '1px 4px', fontSize: 11 }}
      />
      <span style={{ color: 'var(--text-faint)' }}>USDT</span>
    </span>
  )
}
