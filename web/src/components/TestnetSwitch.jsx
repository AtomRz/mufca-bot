import React, { useState } from 'react'
import { api } from '../api'
import { useI18n } from '../i18n'

/**
 * Header switch for the Gate.io TESTNET mirror (demo trading, see app/testnet_trader.py). The margin
 * per trade is set per pair on the Testnet tab (0 = that pair is not traded); the leverage is always
 * the one the signal recommends. OFF = no new testnet trades (open ones are still managed until they
 * close). Real money is never involved: the server builds a sandbox-only client.
 */
export default function TestnetSwitch({ config, onChanged, onOpenTab }) {
  const { t } = useI18n()
  const enabled = !!config?.testnet_trading_enabled
  const hasKeys = !!config?.testnet_has_keys
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  if (!config) return null

  const toggle = async (value) => {
    setBusy(true)
    setError('')
    try {
      await api.setTestnetTrading({ enabled: value })
      onChanged?.()
    } catch (e) {
      setError(String(e.message || e))
    } finally {
      setBusy(false)
    }
  }

  const title = error
    || (!hasKeys
      ? t('Testnet keys are not set: add GATE_TESTNET_KEY and GATE_TESTNET_SECRET to the container environment')
      : t('Gate TESTNET (demo money): mirrors every A-/U-track trade with the margin set per pair on the Testnet tab (0 = not traded) and the leverage the signal recommends. OFF stops new testnet trades only; open ones are still managed.'))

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
        onChange={(e) => toggle(e.target.checked)}
      />
    </span>
  )
}
