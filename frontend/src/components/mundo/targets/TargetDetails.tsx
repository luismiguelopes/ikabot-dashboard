import { useT } from '../../../i18n'
import { fmt } from '../../../utils'
import type { FarmTarget } from '../../../types/farm'
import { FarmPanel } from './FarmPanel'
import { RES_KEYS, RES_LABELS, type EnrichedPlayer } from './targetModel'

export interface TargetDetailsProps {
  p: EnrichedPlayer
  farm: FarmTarget | undefined
  farmed: boolean
  onFarmAction: (body: Record<string, unknown>, remove?: boolean) => void
  onAddFarm: (mode: 'farm' | 'loop') => void
  onAttack: () => void
}

// The expanded row under a target: last spy report, real loot, farm panel and actions.
export function TargetDetails({ p, farm, farmed, onFarmAction, onAddFarm, onAttack }: TargetDetailsProps) {
  const t = useT()
  return (
    <tr className="bg-indigo-50/40 border-b border-indigo-200">
      <td colSpan={9} className="px-5 py-4">
        <div className="flex flex-col gap-3 max-w-2xl">
          {p.mission?.state === 'DONE' && p.mission.result && p.mission.result.resources &&
            Object.keys(p.mission.result.resources).length > 0 && (<>
          {/* Warehouse */}
          <div className="bg-white rounded-lg border border-emerald-200 px-4 py-3">
            <p className="text-xs font-semibold text-emerald-700 mb-2 flex items-center gap-1.5">
              <i className="fa-solid fa-warehouse" />
              {t('spy_report_resources')} — {p.mission.result.targetCityName || p.cityName}
            </p>
            <p className="text-[10px] mb-2">
              <span className={p.mission.result.success ? 'text-emerald-600' : 'text-red-500'}>
                {p.mission.result.success ? t('spy_report_success') : t('spy_report_failed')}
              </span>
              {p.mission.result.reportedAt && (
                <span className="ml-2 text-slate-400">{new Date(p.mission.result.reportedAt * 1000).toLocaleString()}</span>
              )}
            </p>
            {p.mission.result.resources && Object.keys(p.mission.result.resources).length > 0 ? (
              <div className="grid grid-cols-5 gap-1">
                {RES_KEYS.map(k => (
                  <div key={k} className="text-center">
                    <div className="text-[10px] text-slate-500">{RES_LABELS[k]}</div>
                    <div className="text-xs font-semibold text-slate-700">
                      {(p.mission!.result!.resources![k] ?? 0).toLocaleString()}
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-xs text-slate-400 italic">{t('spy_no_resources')}</p>
            )}
          </div>

          {/* Verified full sweep: warehouse + garrison + movements all succeeded */}
          {p.mission.fullSweepAt && (
            <div
              title={t('sweep_verified_hint')}
              className="flex items-center gap-2 px-3 py-2 rounded-lg border border-emerald-200 bg-emerald-50 text-xs text-emerald-700"
            >
              <i className="fa-solid fa-circle-check" />
              <span className="font-semibold">{t('sweep_verified')}</span>
              <span className="text-emerald-600/80">
                {t('sweep_verified_age', { n: Math.max(0, Math.round((Date.now() / 1000 - p.mission.fullSweepAt) / 60)) })}
              </span>
            </div>
          )}

          {/* Garrison */}
          {p.mission.garrisonResult && !p.mission.garrisonOk && !p.mission.garrisonResult.error && (
            <p className="text-xs text-amber-600 italic px-1">
              <i className="fa-solid fa-triangle-exclamation mr-1" />{t('spy_garrison_failed')}
            </p>
          )}
          {p.mission.garrisonResult && p.mission.garrisonOk && (
            <div className="bg-white rounded-lg border border-amber-200 px-4 py-3">
              <p className="text-xs font-semibold text-amber-700 mb-2 flex items-center gap-1.5">
                <i className="fa-solid fa-shield-halved" />
                {t('spy_garrison_title')} — {p.mission.garrisonResult.targetCityName || p.cityName}
              </p>
              {p.mission.garrisonResult.reportedAt && (
                <p className="text-[10px] text-slate-400 mb-2">
                  {new Date(p.mission.garrisonResult.reportedAt * 1000).toLocaleString()}
                </p>
              )}
              {p.mission.garrisonResult.troops && Object.keys(p.mission.garrisonResult.troops).length > 0 ? (
                <div className="grid grid-cols-2 gap-x-4 gap-y-1">
                  {Object.entries(p.mission.garrisonResult.troops).map(([name, count]) => (
                    <div key={name} className="flex justify-between text-xs">
                      <span className="text-slate-600">{name}</span>
                      <span className="font-semibold text-slate-800">{(count as number).toLocaleString()}</span>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-xs text-slate-400 italic">{t('spy_garrison_no_troops')}</p>
              )}
            </div>
          )}
          {p.mission.garrisonResult?.error && (
            <p className="text-xs text-slate-400 italic px-1">{p.mission.garrisonResult.error}</p>
          )}

          </>)}

          {/* Real loot brought home from THIS city (F1.b) */}
          {(() => {
            const ls = p.realLoot
            if (!ls || ls.total <= 0) return null
            const vals = [ls.wood, ls.wine, ls.marble, ls.crystal, ls.sulfur]
            const icons = ['fa-tree', 'fa-wine-bottle', 'fa-mountain', 'fa-gem', 'fa-flask']
            const colors = ['text-green-500', 'text-red-400', 'text-slate-400', 'text-cyan-400', 'text-yellow-400']
            return (
              <div className="bg-white rounded-lg border border-amber-200 px-4 py-3">
                <p className="text-xs font-semibold text-amber-700 mb-2 flex items-center gap-1.5">
                  <i className="fa-solid fa-coins" /> {t('farm_loot_brought')}
                </p>
                <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600">
                  {vals.map((v, i) => v > 0 && (
                    <span key={i}><i className={`fa-solid ${icons[i]} ${colors[i]} mr-1`} />{fmt(v)}</span>
                  ))}
                </div>
                <p className="text-[10px] text-slate-400 mt-1.5">
                  {t('loot_total')}: <span className="font-semibold text-amber-600">{fmt(ls.total)}</span>
                  {' · '}{ls.raids} {t('loot_raids')}
                  {' · '}{t('loot_last')} {new Date(ls.last_ts * 1000).toLocaleString()}
                </p>
              </div>
            )
          })()}

          {/* Farm status & controls (if this target is farmed) */}
          {farm && <FarmPanel f={farm} onAction={onFarmAction} />}

          {/* Manual attack + add-to-farm (when spied and ready) */}
          <div className="flex justify-end items-center gap-2 pt-1">
            {/* Ships in port (priority 5) can be farmed too (P13.41): the farm blockades
                first. They used to be addable only from the Combat search. */}
            {p.priority === 5 && p.cityId && !farmed && (
              p.combatShips > 0 ? (
                <span className="mr-auto text-[11px] text-red-700 flex items-center gap-1">
                  <i className="fa-solid fa-triangle-exclamation" />{t('farm_add_combat_note', { n: p.combatShips })}
                </span>
              ) : (
                <span className="mr-auto text-[11px] text-amber-700 flex items-center gap-1">
                  <i className="fa-solid fa-anchor" />{t('farm_add_fleet_note')}
                </span>
              )
            )}
            {(p.priority === 6 || p.priority === 5) && p.cityId && (
              farmed ? (
                <span className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-emerald-600">
                  <i className="fa-solid fa-seedling" /> {t('farm_in')}
                </span>
              ) : (
                <>
                  <button
                    onClick={() => onAddFarm('farm')}
                    title={t('farm_add')}
                    className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-amber-500 hover:bg-amber-600 text-white rounded-lg transition-colors"
                  >
                    <i className="fa-solid fa-seedling" /> {t('farm_add')}
                  </button>
                  <button
                    onClick={() => onAddFarm('loop')}
                    title={t('loop_add_hint')}
                    className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-rose-600 hover:bg-rose-700 text-white rounded-lg transition-colors"
                  >
                    <i className="fa-solid fa-repeat" /> {t('loop_add')}
                  </button>
                </>
              )
            )}
            <button
              onClick={onAttack}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-red-600 hover:bg-red-700 text-white rounded-lg transition-colors"
            >
              <i className="fa-solid fa-crosshairs" /> {t('attack_prepare')}
            </button>
          </div>
        </div>
      </td>
    </tr>
  )
}
