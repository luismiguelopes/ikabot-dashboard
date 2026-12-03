// Attacks waiting in the queue, with a countdown and a cancel button.
import { useT, useLang } from '../../i18n'
import { fmt, fmtDuration, fmtArrival } from '../../utils'
import { Card, CardHeader } from '../ui/Card'
import { btnClass } from './shared'
import { beingDispatched, type PendingAttack } from './dispatchModel'

export function PendingQueue({ pending, now, onCancel }: {
  pending: PendingAttack[]; now: number; onCancel: (item: PendingAttack) => void
}) {
  const t = useT()
  const lang = useLang()
  if (pending.length === 0) return null
  return (
    <Card>
      <CardHeader icon="fa-clock" title={`${t('dispatch_pending')} (${pending.length})`} />
      <div className="divide-y divide-slate-100">
        {pending.map(item => {
          const secsLeft  = Math.max(0, item.dispatchAfter - now)
          const dispatched = item.dispatchAfter <= now
          const busy = beingDispatched(item, now)
          const transporters = item.transporters ?? 0
          return (
            <div key={item.id} className="px-5 py-3 flex items-center gap-4">
              <div className="flex-1 min-w-0">
                <div className="text-sm font-semibold text-slate-700">
                  <span className="text-indigo-600">{item.originCityName}</span>
                  <span className="mx-1.5 text-slate-400">→</span>
                  <span className="text-red-600">{item.targetCityName}</span>
                  <span className="text-slate-400 text-xs ml-1">({item.targetPlayerName})</span>
                </div>
                <div className="text-xs text-slate-400 mt-0.5 flex items-center gap-2">
                  <span>
                    <i className={`fa-solid ${item.missionType === 'fleet' ? 'fa-anchor' : 'fa-person-military-rifle'} mr-1`} />
                    {t(item.missionType === 'fleet' ? 'dispatch_naval' : 'dispatch_pillage')}
                  </span>
                  <span>·</span>
                  <span>{Object.entries(item.units).map(([, v]) => fmt(v)).join(' + ')} unidades</span>
                  {item.missionType !== 'fleet' && transporters > 0 && (
                    <>
                      <span>·</span>
                      <span><i className="fa-solid fa-ship mr-1" />{fmt(transporters)} {t('dispatch_transporters')}</span>
                    </>
                  )}
                </div>
              </div>
              <div className="text-right flex-shrink-0">
                {dispatched ? (
                  <div className="text-xs text-emerald-600 font-semibold">
                    <i className="fa-solid fa-check mr-1" />{t('dispatch_dispatching')}
                  </div>
                ) : (
                  <>
                    <div className="text-sm font-mono font-semibold text-slate-700">{fmtDuration(secsLeft)}</div>
                    <div className="text-xs text-slate-400">{fmtArrival(item.dispatchAfter, lang)}</div>
                  </>
                )}
              </div>
              <button
                onClick={() => onCancel(item)}
                disabled={busy}
                className={`${btnClass('danger')} disabled:opacity-40 disabled:cursor-not-allowed`}
                title={busy ? t('dispatch_cancel_busy') : t('cancel')}
              >
                <i className="fa-solid fa-xmark" />
              </button>
            </div>
          )
        })}
      </div>
    </Card>
  )
}
