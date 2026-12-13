import { useT } from '../../../i18n'
import { fmt } from '../../../utils'
import { Td } from '../../ui/TableCells'
import type { FarmTarget } from '../../../types/farm'
import { MissionStatePill } from './MissionStatePill'
import { ACTIVE_SPY_STATES, SAFE_SWEEP_VALID_MIN, farmLine, isStaleFailure, type EnrichedPlayer } from './targetModel'

export interface TargetRowProps {
  p: EnrichedPlayer
  idx: number
  farm: FarmTarget | undefined
  queuePos: number | undefined
  sweepAt: number | undefined
  ambiguous: boolean
  dispatched: boolean
  expandable: boolean
  isExpanded: boolean
  onSpy: () => void
  onToggle: () => void
  onForceWarehouse: () => void
  onRecall: () => void
  onIgnore: () => void
  onRemoveFarm: () => void
}

// One collapsed row of the targets table.
export function TargetRow({
  p, idx, farm, queuePos, sweepAt, ambiguous, dispatched, expandable, isExpanded,
  onSpy, onToggle, onForceWarehouse, onRecall, onIgnore, onRemoveFarm,
}: TargetRowProps) {
  const t = useT()
  const isActiveSpy = !!p.mission && ACTIVE_SPY_STATES.has(p.mission.state)

  return (
    <tr className={`border-b transition-colors ${
      isExpanded ? 'border-indigo-200 bg-indigo-50/30' : 'border-slate-100 hover:bg-slate-50'
    } ${!isExpanded && idx % 2 ? 'bg-slate-50/40' : ''}`}>
      <Td className="text-center px-1">
        {(() => {
          const q = queuePos
          if (!q) return <span className="text-slate-300 text-xs">—</span>
          return (
            <span className={`font-bold text-sm ${q === 1 ? 'text-red-600' : 'text-slate-500'}`}>#{q}</span>
          )
        })()}
      </Td>
      <Td>
        <div className="flex flex-col gap-1 items-start">
          <MissionStatePill priority={p.priority} mission={p.mission} />
          {(() => {
            const f = farm
            if (!f || !f.enabled) return null
            const fc = f.state === 'ATTACKING' ? 'bg-red-100 text-red-600'
              : f.state === 'SPYING' ? 'bg-blue-100 text-blue-600' : 'bg-amber-100 text-amber-700'
            return (
              <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium ${fc}`}>
                <i className="fa-solid fa-seedling text-[8px]" />
                {t(`farm_state_${f.state}`)}
              </span>
            )
          })()}
          {(() => {
            const f = farm
            if (!f) return null
            // another player's fleet holds the port: the farm does nothing here
            if (f.port_blocked_by)
              return <span className="text-[10px] text-red-600 leading-tight max-w-[11rem]">{t('farm_line_port_blocked', { p: f.port_blocked_by })}</span>
            // owner active again: paused, switched back on when the world scan sees them inactive
            if (!f.enabled && f.player_active_since)
              return <span className="text-[10px] text-amber-600 leading-tight max-w-[11rem]">{t('farm_line_paused_active')}</span>
            // a target switched off after waves that came home empty says so
            if (!f.enabled) return f.empty_returns
              ? <span className="text-[10px] text-red-600 leading-tight max-w-[11rem]">{t('farm_line_paused_empty', { n: f.empty_returns })}</span>
              : null
            const line = farmLine(f, t)
            return line ? <span className="text-[10px] text-slate-500 leading-tight max-w-[11rem]">{line}</span> : null
          })()}
        </div>
      </Td>
      <Td>
        <div className="font-medium text-slate-700 text-sm">
          {p.cityName}
          {ambiguous && (
            <span className="text-slate-400 text-xs font-normal ml-1">({p.cityId})</span>
          )}
        </div>
        <div className="text-xs text-slate-400">{p.islandName} ({p.islandX},{p.islandY})</div>
        {p.distance < Number.MAX_SAFE_INTEGER && (
          <div className="text-[10px] text-slate-400">
            <i className="fa-solid fa-ruler-horizontal mr-1" />
            {t('targets_dist_from', { d: p.distance.toFixed(1), c: p.nearestOwnCity })}
          </div>
        )}
      </Td>
      <Td>
        <div className="flex items-center gap-1">
          <span className="font-medium text-slate-800 text-sm">{p.playerName}</span>
          <span className="text-[11px]" title={p.state}>💤</span>
        </div>
        {p.allyTag && (
          <span className="px-1.5 py-0.5 bg-indigo-50 text-indigo-600 rounded text-xs font-mono">{p.allyTag}</span>
        )}
        {(() => {
          // matched by city id (name only for returns logged before ids)
          const ls = p.realLoot
          if (!ls || ls.total <= 0) return null
          return (
            <div className="text-[10px] text-amber-600 mt-0.5" title={t('farm_loot_brought')}>
              <i className="fa-solid fa-coins mr-1" />{fmt(ls.total)} · {ls.raids} {t('loot_raids')}
            </div>
          )
        })()}
      </Td>
      <Td className="text-center">
        {p.hasTroops === null
          ? <span className="text-slate-300 text-xs">—</span>
          : p.hasTroops
            ? <span className="text-red-500 font-bold text-sm">✗</span>
            : <span className="text-emerald-500 font-bold text-sm">✓</span>}
      </Td>
      <Td className="text-center">
        {p.hasShips === null
          ? <span className="text-slate-300 text-xs">—</span>
          : p.hasShips
            ? <span className="text-red-500 font-bold text-sm">✗</span>
            : <span className="text-emerald-500 font-bold text-sm">✓</span>}
      </Td>
      <Td className="text-right font-mono">
        {p.totalResources !== null
          ? <span className="text-slate-700">{p.totalResources.toLocaleString()}</span>
          : <span className="text-slate-300 text-xs">—</span>}
      </Td>
      {/* Spy button */}
      <Td className="text-center px-1">
        <button
          onClick={onSpy}
          title={!p.cityId || !p.islandId ? t('spy_no_city_id') : t('spy_send_btn')}
          disabled={!p.cityId || !p.islandId}
          className={`w-7 h-7 rounded-lg flex items-center justify-center text-xs transition-colors ${
            !p.cityId || !p.islandId
              ? 'bg-slate-50 text-slate-200 cursor-not-allowed'
              : dispatched
                ? 'bg-amber-200 text-amber-700 hover:bg-amber-300'
                : p.mission?.state === 'DONE'
                  ? 'bg-emerald-100 text-emerald-700 hover:bg-emerald-200'
                  : isActiveSpy
                    ? 'bg-indigo-100 text-indigo-600 hover:bg-indigo-200'
                    : p.mission?.state === 'FAILED' && !isStaleFailure(p.mission)
                      ? 'bg-red-100 text-red-500 hover:bg-red-200'
                      : 'bg-slate-100 text-slate-500 hover:bg-amber-100 hover:text-amber-700'
          }`}
        >
          <i className="fa-solid fa-user-secret" />
        </button>
      </Td>
      {/* Action buttons: report / force-warehouse / recall / ignore */}
      <Td className="text-center px-1">
        <div className="flex items-center justify-center gap-0.5">
          {expandable ? (
            <button
              onClick={onToggle}
              title={t('spy_report_title')}
              className={`w-7 h-7 rounded-lg flex items-center justify-center text-xs transition-colors ${
                isExpanded ? 'bg-indigo-500 text-white' : 'bg-emerald-50 text-emerald-600 hover:bg-emerald-100'
              }`}
            >
              <i className="fa-solid fa-file-lines" />
            </button>
          ) : <span className="block w-7 h-7" />}
          {(['WAITING_AT_CITY','EXECUTING_WAREHOUSE','WAITING_FOR_GARRISON','EXECUTING_GARRISON','DONE'].includes(p.mission?.state ?? '')
            || (p.mission?.state === 'FAILED' && p.mission?.originCityId)) ? (
            <button
              onClick={onForceWarehouse}
              title={t('btn_force_warehouse')}
              className="w-7 h-7 rounded-lg flex items-center justify-center text-xs text-amber-400 hover:text-amber-600 hover:bg-amber-50 transition-colors"
            >
              <i className="fa-solid fa-magnifying-glass" />
            </button>
          ) : <span className="block w-7 h-7" />}
          {/* Safe target: warehouse + garrison + movements all succeeded */}
          {p.cityId && sweepAt ? (() => {
            const ageMin = Math.max(0, Math.round((Date.now() / 1000 - sweepAt) / 60))
            const isFleet = farm?.is_fleet_target === 1
            const expired = ageMin > SAFE_SWEEP_VALID_MIN
            const tip = isFleet ? 'safe_target_fleet' : expired ? 'safe_target_expired' : 'safe_target_hint'
            return (
              <span
                title={t(tip, { n: ageMin })}
                className={`w-7 h-7 rounded-lg flex items-center justify-center text-xs ${
                  isFleet ? 'text-amber-500 bg-amber-50'
                    : expired ? 'text-slate-300' : 'text-emerald-600 bg-emerald-50'
                }`}
              >
                <i className="fa-solid fa-shield-halved" />
              </span>
            )
          })() : <span className="block w-7 h-7" />}
          {(p.mission?.originCityId && !['RECALLED'].includes(p.mission?.state ?? '')) ? (
            <button
              onClick={onRecall}
              title={t('btn_recall_spy')}
              className="w-7 h-7 rounded-lg flex items-center justify-center text-xs text-slate-400 hover:text-blue-500 hover:bg-blue-50 transition-colors"
            >
              <i className="fa-solid fa-arrow-rotate-left" />
            </button>
          ) : <span className="block w-7 h-7" />}
          {/* A farm-only row (city absent from the scan) has no real playerId to
              mark — the farm-remove button next to it is the way out. */}
          {!p.playerId.startsWith('farm_') ? (
          <button
            onClick={onIgnore}
            title={t('btn_ignore_city')}
            className="w-7 h-7 rounded-lg flex items-center justify-center text-xs text-slate-300 hover:text-red-400 hover:bg-red-50 transition-colors"
          >
            🚫
          </button>
          ) : <span className="block w-7 h-7" />}
          {p.cityId && farm ? (
            <button
              onClick={onRemoveFarm}
              title={t('btn_remove_farm')}
              className="w-7 h-7 rounded-lg flex items-center justify-center text-xs text-slate-400 hover:text-red-600 hover:bg-red-50 transition-colors"
            >
              <i className="fa-solid fa-seedling" />
              <i className="fa-solid fa-xmark text-[8px] -ml-1 -mt-2" />
            </button>
          ) : <span className="block w-7 h-7" />}
        </div>
      </Td>
    </tr>
  )
}
