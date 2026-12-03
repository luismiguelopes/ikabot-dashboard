// Left card of the dispatch panel: origin city, mission type, units and transport ships.
import { useT } from '../../i18n'
import { fmt } from '../../utils'
import { Card, CardHeader } from '../ui/Card'
import type { OwnCity } from '../../types'
import { selectClass } from './shared'
import type { MilitaryData, MilitaryUnit } from './shared'
import type { DispatchTarget } from './dispatchModel'

const labelClass = 'block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1'
const numInputClass = 'w-24 border border-slate-200 rounded-lg px-2 py-1 text-sm text-right focus:outline-none focus:ring-2 focus:ring-indigo-400'

interface Props {
  ownCities:      OwnCity[]
  military:       MilitaryData | null
  originCityName: string
  onOriginChange: (name: string) => void
  missionType:    'army' | 'fleet'
  onMissionType:  (mt: 'army' | 'fleet') => void
  availableUnits: [string, MilitaryUnit][]
  unitQty:        Record<string, number>
  onUnitQty:      (uid: string, n: number) => void
  transporters:   number
  onTransporters: (n: number) => void
  availableShips: number | null
  totalShips:     number | null
  shipCapacity:   number | null
  raidCap:        number | null
  target:         DispatchTarget | null
  targetLoot:     number
}

export function AssetsCard(p: Props) {
  const t = useT()
  return (
    <Card>
      <CardHeader icon="fa-shield-halved" title={t('dispatch_assets')} />
      <div className="p-4 space-y-4">

        {/* Origin city */}
        <div>
          <label className={labelClass}>{t('dispatch_origin')}</label>
          <select
            className={selectClass()}
            value={p.originCityName}
            onChange={e => p.onOriginChange(e.target.value)}
          >
            {p.ownCities.map(c => (
              <option key={c.cityId} value={c.name}>{c.name}</option>
            ))}
          </select>
        </div>

        {/* Mission type */}
        <div>
          <label className={labelClass}>{t('dispatch_mission')}</label>
          <div className="flex gap-2">
            {(['army', 'fleet'] as const).map(mt => (
              <button
                key={mt}
                onClick={() => p.onMissionType(mt)}
                className={`flex-1 py-2 rounded-lg text-sm font-medium border transition-colors ${
                  p.missionType === mt
                    ? 'bg-indigo-600 text-white border-indigo-600'
                    : 'bg-white text-slate-600 border-slate-200 hover:border-indigo-300'
                }`}
              >
                <i className={`fa-solid ${mt === 'army' ? 'fa-person-military-rifle' : 'fa-anchor'} mr-1.5`} />
                {t(mt === 'army' ? 'dispatch_pillage' : 'dispatch_naval')}
              </button>
            ))}
          </div>
        </div>

        {/* Units */}
        <div>
          <label className={labelClass}>{t('dispatch_units')}</label>
          {p.availableUnits.length === 0 ? (
            <p className="text-slate-400 text-sm italic">
              {p.military ? t('dispatch_no_units') : t('loading')}
            </p>
          ) : (
            <div className="space-y-2">
              {p.availableUnits.map(([uid, unit]) => (
                <div key={uid} className="flex items-center gap-3">
                  <span className="flex-1 text-sm text-slate-700">{unit.name}</span>
                  <span className="text-xs text-slate-400 w-16 text-right">
                    {t('attack_available')}: {fmt(unit.amount)}
                  </span>
                  <input
                    type="number"
                    min={0}
                    max={unit.amount}
                    value={p.unitQty[uid] ?? 0}
                    onChange={e => p.onUnitQty(uid, Math.min(unit.amount, Math.max(0, Number(e.target.value))))}
                    className={numInputClass}
                  />
                  <button
                    className="text-xs text-indigo-500 hover:text-indigo-700 font-medium"
                    onClick={() => p.onUnitQty(uid, unit.amount)}
                  >
                    Max
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Transport ships — only for pillage */}
        {p.missionType === 'army' && <TransportersField {...p} />}
      </div>
    </Card>
  )
}

function TransportersField(p: Props) {
  const t = useT()
  const { availableShips, totalShips, transporters } = p
  return (
    <div>
      <label className={labelClass}>
        {t('dispatch_transporters')}
        {availableShips !== null && (
          <span className="ml-2 normal-case font-normal text-slate-400">
            ({t('attack_available')}: {fmt(availableShips)}
            {totalShips !== null && ` / ${fmt(totalShips)} ${t('dispatch_ships_total')}`})
          </span>
        )}
      </label>
      <div className="flex items-center gap-3">
        {/* Scheduling cap is the FLEET TOTAL, not currently-free ships: busy
            ships may be back by dispatch time; the bot caps to the live free
            count at launch. */}
        <input
          type="number"
          min={0}
          max={totalShips ?? undefined}
          value={transporters}
          onChange={e => p.onTransporters(Math.max(0, Math.min(totalShips ?? Infinity, Number(e.target.value))))}
          className={numInputClass}
        />
        {(totalShips ?? availableShips) !== null && (
          <button
            className="text-xs text-indigo-500 hover:text-indigo-700 font-medium"
            onClick={() => p.onTransporters((totalShips ?? availableShips)!)}
          >
            Max
          </button>
        )}
        <span className="text-sm text-slate-500">{t('dispatch_transporters_hint')}</span>
      </div>
      {availableShips !== null && transporters > availableShips && (
        <div className="mt-1.5 flex items-center gap-1.5 text-xs text-yellow-700 bg-yellow-50 border border-yellow-200 rounded-lg px-2 py-1.5">
          <i className="fa-solid fa-circle-info" />
          {t('dispatch_ships_over')}
        </div>
      )}
      <LootCapacityHint {...p} />
    </div>
  )
}

// F3: capacity vs the target's known warehouse loot
function LootCapacityHint({ target, shipCapacity, targetLoot, raidCap, transporters, totalShips, onTransporters }: Props) {
  const t = useT()
  if (!target || target.type !== 'enemy' || !shipCapacity) return null
  if (targetLoot <= 0) return null
  // One wave never brings more than the per-raid ceiling (~207k), however full
  // the warehouse: sizing the ships to the whole warehouse asked for thousands.
  const loot = raidCap ? Math.min(targetLoot, raidCap) : targetLoot
  const capacity = transporters * shipCapacity
  const needed = Math.ceil(loot / shipCapacity)
  const ok = capacity >= loot
  return (
    <div className={`mt-1.5 flex items-center gap-2 text-xs rounded-lg px-2 py-1.5 ${ok ? 'text-emerald-700 bg-emerald-50 border border-emerald-200' : 'text-orange-700 bg-orange-50 border border-orange-200'}`}>
      <i className={`fa-solid ${ok ? 'fa-circle-check' : 'fa-triangle-exclamation'}`} />
      <span className="flex-1">
        {t('dispatch_cap_loot', { cap: fmt(capacity), loot: fmt(loot) })}
        {!ok && ` · ${t('dispatch_cap_need', { n: String(needed) })}`}
      </span>
      {!ok && (
        <button
          className="text-indigo-600 hover:text-indigo-800 font-medium whitespace-nowrap"
          onClick={() => onTransporters(Math.min(totalShips ?? needed, needed))}
        >
          {t('dispatch_cap_fill')}
        </button>
      )}
    </div>
  )
}
