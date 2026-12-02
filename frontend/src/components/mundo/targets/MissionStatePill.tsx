import { useT } from '../../../i18n'
import type { SpyMission } from '../types'

export function MissionStatePill({ priority, mission }: {
  priority: number
  mission: SpyMission | undefined
}) {
  const t = useT()

  if (priority === 6) return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-emerald-100 text-emerald-700">
      <i className="fa-solid fa-check text-[9px]" /> {t('pipeline_ready')}
    </span>
  )
  if (priority === 5) return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-orange-100 text-orange-700">
      <i className="fa-solid fa-ship text-[9px]" /> {t('pipeline_has_ships')}
    </span>
  )
  if (priority === 4) return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-yellow-100 text-yellow-700">
      <i className="fa-solid fa-coins text-[9px]" /> {t('pipeline_low_resources')}
    </span>
  )
  if (priority === 3) return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-slate-100 text-slate-600">
      <i className="fa-solid fa-warehouse text-[9px]" /> {t('pipeline_warehouse_known')}
    </span>
  )
  if (priority === 2 && mission) {
    const subLabel = mission.state === 'TRAVELING' ? t('spy_traveling')
      : mission.state === 'WAITING_AT_CITY' ? t('spy_waiting')
      : mission.state === 'WAITING_FOR_GARRISON' ? t('spy_waiting_garrison')
      : mission.state === 'EXECUTING_GARRISON' ? t('spy_executing_garrison')
      : t('spy_executing')
    return (
      <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-indigo-100 text-indigo-700">
        <span className="w-1.5 h-1.5 rounded-full bg-indigo-400 animate-pulse inline-block" /> {subLabel}
      </span>
    )
  }
  if (priority === 0) return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-red-100 text-red-600">
      <i className="fa-solid fa-xmark text-[9px]" /> {t('pipeline_failed')}
    </span>
  )
  // priority === 1: no mission data
  return <span className="text-slate-300 text-xs">—</span>
}
