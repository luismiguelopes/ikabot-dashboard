import { useState, useEffect } from 'react'

// Number field for a farm setting: edits a local draft and saves once on blur/Enter. Bound
// straight to the server value with a POST per keystroke, every keypress was reverted until the
// next 30s poll, so the fields could not actually be typed into.
export function FarmNumInput({ value, min, max, className, onCommit }: {
  value: number, min: number, max: number, className: string, onCommit: (v: number) => void
}) {
  const [draft, setDraft] = useState(String(value))
  useEffect(() => { setDraft(String(value)) }, [value])
  const commit = () => {
    const n = Math.min(max, Math.max(min, Math.round(Number(draft))))
    if (!Number.isFinite(n)) { setDraft(String(value)); return }
    setDraft(String(n))
    if (n !== value) onCommit(n)
  }
  return (
    <input type="number" min={min} max={max} value={draft} className={className}
      onChange={e => setDraft(e.target.value)} onBlur={commit}
      onKeyDown={e => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur() }} />
  )
}
