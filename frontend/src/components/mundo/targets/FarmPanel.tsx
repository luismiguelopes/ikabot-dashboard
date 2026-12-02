import { useT } from '../../../i18n'
import type { FarmTarget } from '../../../types/farm'
import { FarmNumInput } from './FarmNumInput'

// Farm status & controls of one farmed target, inside its expanded row.
export function FarmPanel({ f, onAction }: {
  f: FarmTarget
  onAction: (body: Record<string, unknown>, remove?: boolean) => void
}) {
  const t = useT()
  const fc = f.state === 'ATTACKING' ? 'text-red-600'
    : f.state === 'SPYING' ? 'text-blue-600' : 'text-amber-700'
  return (
    <div className={`bg-white rounded-lg border px-4 py-3 flex items-center gap-3 flex-wrap ${f.mode === 'loop' ? 'border-rose-200' : 'border-indigo-200'}`}>
      <span className={`text-xs font-semibold flex items-center gap-1.5 ${f.mode === 'loop' ? 'text-rose-700' : 'text-indigo-700'}`}>
        <i className={`fa-solid ${f.mode === 'loop' ? 'fa-repeat' : 'fa-seedling'}`} /> {f.mode === 'loop' ? t('loop_title') : t('farm_title')}
      </span>
      <span className={`text-xs font-medium ${fc}`}>{t(`farm_state_${f.state}`)}</span>
      <span className="text-[11px] text-slate-400">
        {f.mode === 'loop'
          ? t('farm_raids') + ': ' + f.total_raids
          : t('farm_interval', { n: String(f.interval_hours) }) + ' · ' + t('farm_raids') + ': ' + f.total_raids}
      </span>
      <div className="flex items-center gap-2 flex-wrap text-[11px] text-slate-400">
        <span className="flex items-center gap-1" title={t('farm_minloot_hint')}>
          {t('farm_minloot')}
          <FarmNumInput min={0} max={99999999} value={f.min_loot ?? 50000} className="w-20 border border-slate-200 rounded px-1 py-0.5 text-right"
            onCommit={v => onAction({ minLoot: v })} />
        </span>
        <button
          onClick={() => onAction({ mode: f.mode === 'loop' ? 'farm' : 'loop' })}
          title={t('farm_mode_hint')}
          className="px-1.5 py-0.5 rounded border border-slate-200 hover:bg-slate-50 text-slate-500"
        >
          <i className={`fa-solid ${f.mode === 'loop' ? 'fa-repeat' : 'fa-seedling'} mr-1`} />
          {f.mode === 'loop' ? t('farm_mode_loop') : t('farm_mode_farm')}
        </button>
        <span className="flex items-center gap-1" title={t('farm_maxships_hint')}>
          {t('farm_maxships')}
          <FarmNumInput min={0} max={9999} value={f.max_enemy_ships ?? 0} className="w-14 border border-slate-200 rounded px-1 py-0.5 text-right"
            onCommit={v => onAction({ maxEnemyShips: v })} />
        </span>
        {f.is_fleet_target === 1 && (
          <>
            <span className="flex items-center gap-1" title={t('farm_fleetlead_hint')}>
              {t('farm_fleetlead')}
              <FarmNumInput min={1} max={120} value={f.fleet_lead_min ?? 5} className="w-12 border border-slate-200 rounded px-1 py-0.5 text-right"
                onCommit={v => onAction({ fleetLeadMin: v })} />min
            </span>
            <span className="flex items-center gap-1" title={t('farm_disperse_hint')}>
              {t('farm_disperse')}
              <FarmNumInput min={1} max={1440} value={f.disperse_min ?? 240} className="w-14 border border-slate-200 rounded px-1 py-0.5 text-right"
                onCommit={v => onAction({ disperseMin: v })} />min
            </span>
          </>
        )}
      </div>
      <div className="ml-auto flex items-center gap-3">
        <button onClick={() => onAction({ runNow: true })}
                disabled={f.state === 'ATTACKING'}
                className="text-xs text-indigo-500 hover:text-indigo-700 font-medium disabled:opacity-40 disabled:cursor-not-allowed" title={f.state === 'ATTACKING' ? t('farm_runnow_busy') : t('farm_runnow')}>
          <i className="fa-solid fa-bolt mr-1" />{t('farm_runnow')}
        </button>
        <button onClick={() => onAction({ enabled: !f.enabled })}
                className="text-xs text-slate-500 hover:text-slate-700"
                title={f.enabled ? t('pause_pause') : t('pause_resume')}>
          <i className={`fa-solid ${f.enabled ? 'fa-pause' : 'fa-play'}`} />
        </button>
        <button onClick={() => onAction({}, true)}
                className="text-xs text-red-400 hover:text-red-600" title={t('farm_remove')}>
          <i className="fa-solid fa-trash" />
        </button>
      </div>
    </div>
  )
}
