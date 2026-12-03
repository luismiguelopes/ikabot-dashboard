// When the dispatch leaves (now / after a delay / at a time / to arrive at a time) and the
// travel + arrival preview.
import { useT, useLang } from '../../i18n'
import { fmtDuration, fmtArrival } from '../../utils'
import type { ScheduleType } from './dispatchModel'

interface Props {
  scheduleType:   ScheduleType
  onScheduleType: (st: ScheduleType) => void
  delayMinutes:   number
  onDelayMinutes: (n: number) => void
  atTime:         string
  onAtTime:       (v: string) => void
}

const SCHEDULE_LABELS: Record<ScheduleType, string> = {
  now: 'dispatch_sched_now', delay: 'dispatch_sched_delay', at: 'dispatch_sched_at', arrive: 'dispatch_sched_arrive',
}

export function ScheduleField(p: Props) {
  const t = useT()
  return (
    <div>
      <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
        {t('dispatch_schedule')}
      </label>
      <div className="flex gap-2 mb-2">
        {(['now', 'delay', 'at', 'arrive'] as const).map(st => (
          <button
            key={st}
            onClick={() => p.onScheduleType(st)}
            className={`flex-1 py-1.5 rounded-lg text-xs font-medium border transition-colors ${
              p.scheduleType === st
                ? 'bg-indigo-600 text-white border-indigo-600'
                : 'bg-white text-slate-600 border-slate-200 hover:border-indigo-300'
            }`}
          >
            {t(SCHEDULE_LABELS[st])}
          </button>
        ))}
      </div>
      {p.scheduleType === 'delay' && (
        <div className="flex items-center gap-2">
          <input
            type="number"
            min={1}
            max={480}
            value={p.delayMinutes}
            onChange={e => p.onDelayMinutes(Math.max(1, Number(e.target.value)))}
            className="w-24 border border-slate-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400"
          />
          <span className="text-sm text-slate-500">{t('dispatch_minutes')}</span>
        </div>
      )}
      {(p.scheduleType === 'at' || p.scheduleType === 'arrive') && (
        <input
          type="time"
          value={p.atTime}
          onChange={e => p.onAtTime(e.target.value)}
          className="border border-slate-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400"
        />
      )}
    </div>
  )
}

// ETA preview (F2) — travel model mirrors the bot's _calc_travel_secs
export function EtaPreview({ travel, scheduleType, dispatchAt }: {
  travel: number; scheduleType: ScheduleType; dispatchAt: number
}) {
  const t = useT()
  const lang = useLang()
  return (
    <div className="rounded-lg bg-slate-50 border border-slate-200 px-3 py-2 text-xs text-slate-600 flex items-center gap-x-4 gap-y-1 flex-wrap">
      <span>
        <i className="fa-solid fa-route mr-1 text-slate-400" />
        {t('dispatch_travel')}: ~{fmtDuration(travel)}
      </span>
      {scheduleType === 'arrive' && (
        <span>
          <i className="fa-solid fa-paper-plane mr-1 text-slate-400" />
          {t('dispatch_launch_at')} {fmtArrival(dispatchAt, lang)}
        </span>
      )}
      <span>
        <i className="fa-solid fa-flag-checkered mr-1 text-slate-400" />
        {t('dispatch_arrival')}: ~{fmtArrival(dispatchAt + travel, lang)}
      </span>
    </div>
  )
}
