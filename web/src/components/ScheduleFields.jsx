import React, { useState } from 'react'
import { useI18n } from '../i18n'

const DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']

// Weekday ticks (Mon..Sun, UTC) + a "skip NYSE holidays" tick. Shared by the testnet mirror and the signal scan.
// schedule = { days: bool[7], skip_holidays, blocked_now }; save(changes) posts the change and reloads.
export default function ScheduleFields({ schedule, save, hint, holidayLabel, pausedLabel }) {
  const { t } = useI18n()
  const [err, setErr] = useState('')
  const apply = async (changes) => {
    try { await save(changes); setErr('') } catch (e) { setErr(String(e.message || e)) }
  }
  return (
    <div style={{ marginBottom: 12, fontSize: 12 }}>
      <p style={{ color: 'var(--text-faint)', marginBottom: 4 }}>{hint}</p>
      <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginBottom: 6 }}>
        {DAY_NAMES.map((d, i) => (
          <label key={d} style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
            <input type="checkbox" checked={schedule.days[i]}
              onChange={() => apply({ days: schedule.days.map((v, k) => (k === i ? !v : v)) })} /> {t(d)}
          </label>
        ))}
      </div>
      <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
        <input type="checkbox" checked={schedule.skip_holidays} onChange={() => apply({ skip_holidays: !schedule.skip_holidays })} />
        {holidayLabel}
      </label>
      {schedule.blocked_now && <p style={{ color: 'var(--accent)', marginTop: 4 }}>⏸ {pausedLabel}: {schedule.blocked_now}</p>}
      {err && <p style={{ color: 'var(--short)', marginTop: 4 }}>{err}</p>}
    </div>
  )
}
