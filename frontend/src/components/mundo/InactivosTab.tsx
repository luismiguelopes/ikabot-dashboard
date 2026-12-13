import React, { useState, useCallback } from 'react'
import { useT } from '../../i18n'
import { Card } from '../ui/Card'
import { ConfirmModal } from '../ui/Modal'
import { pushToast } from '../ui/Toast'
import { apiAction } from '../../api'
import { SpyModal } from './SpyModal'
import { AttackModal } from './AttackModal'
import { FarmSettings } from '../dispatch/FarmSettings'
import type { WorldScanData, OwnCity } from '../../types'
import type { CitySpyCounts } from './types'
import { useTargetsData } from './targets/useTargetsData'
import { TargetRow } from './targets/TargetRow'
import { TargetDetails } from './targets/TargetDetails'
import { hasSpyReport, type EnrichedPlayer, type TargetSort } from './targets/targetModel'

const SORT_KEY = 'ikabot_targets_sort'

// ── InactivosTab ──────────────────────────────────────────────────────────────

interface InactivosTabProps {
  scanData: WorldScanData | null
  loading: boolean
  error: string | null
  onForceRefresh: () => void
  ownCities: OwnCity[]
  spyCounts: Record<string, CitySpyCounts>
  spyOriginCityId: string
}

export function InactivosTab({ scanData, loading, error, onForceRefresh, ownCities, spyCounts, spyOriginCityId }: InactivosTabProps) {
  const t = useT()
  const [expandedKey,    setExpandedKey]    = useState<string | null>(null)
  const [search,         setSearch]         = useState('')
  const [sortBy,         setSortByState]    = useState<TargetSort>(() => {
    try { return localStorage.getItem(SORT_KEY) === 'distance' ? 'distance' : 'priority' } catch { return 'priority' }
  })
  const setSortBy = (v: TargetSort) => {
    setSortByState(v)
    try { localStorage.setItem(SORT_KEY, v) } catch { /* private mode: keep it for this visit only */ }
  }
  const [spyTarget,      setSpyTarget]      = useState<EnrichedPlayer | null>(null)
  const [attackTarget,   setAttackTarget]   = useState<EnrichedPlayer | null>(null)
  const [dispatchedKeys, setDispatchedKeys] = useState<Set<string>>(new Set())
  const [confirmModal,   setConfirmModal]   = useState<{ action: 'force-warehouse' | 'recall', player: EnrichedPlayer } | null>(null)
  const [showFarmSettings, setShowFarmSettings] = useState(false)
  const {
    players, farmIds, farmByCity, queuePos, sweepAtByCityId, ambiguousCityKeys,
    addFarm, farmAction, ignore,
  } = useTargetsData(scanData, search, sortBy)

  const handleForceWarehouse = useCallback((p: EnrichedPlayer) => {
    setConfirmModal({ action: 'force-warehouse', player: p })
  }, [])

  const handleRecallSpy = useCallback((p: EnrichedPlayer) => {
    setConfirmModal({ action: 'recall', player: p })
  }, [])

  const handleConfirmAction = useCallback(() => {
    if (!confirmModal) return
    const { action, player } = confirmModal
    setConfirmModal(null)
    const url = action === 'force-warehouse' ? '/api/espionage/force-warehouse' : '/api/espionage/recall-spy'
    apiAction(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cityId: player.cityId }),
    }).then(d => {
      if (d && d.ok)
        pushToast(action === 'force-warehouse' ? `Inspecção agendada — ${player.cityName}` : `Espião chamado de volta — ${player.cityName}`, 'ok')
    })
  }, [confirmModal])

  if (loading) return <Card className="p-8 text-center text-slate-400 text-sm">{t('loading')}</Card>
  if (error) return (
    <Card className="p-8 text-center">
      <p className="text-slate-500 text-sm mb-3">{error}</p>
      <button onClick={onForceRefresh} className="px-4 py-2 bg-orange-500 hover:bg-orange-600 text-white text-sm rounded-lg">
        {t('force_first_scan')}
      </button>
    </Card>
  )
  // Only an empty list WITHOUT a search replaces the page: with a search the box must stay on
  // screen, or a search that matches nothing hides the only way to clear it.
  if (players.length === 0 && !search.trim()) return (
    <Card className="p-8 text-center text-slate-400 text-sm">{t('no_players_found')}</Card>
  )

  return (
    <div>
      <div className="mb-3">
        <button
          onClick={() => setShowFarmSettings(v => !v)}
          className="inline-flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-white border border-slate-200 text-slate-600 hover:bg-slate-50"
        >
          <i className="fa-solid fa-seedling text-emerald-600" />
          {t('farm_settings_title')}
          <i className={`fa-solid fa-chevron-${showFarmSettings ? 'up' : 'down'} text-[10px]`} />
        </button>
        {showFarmSettings && (
          <Card className="mt-2">
            <FarmSettings />
          </Card>
        )}
      </div>
      <div className="mb-2 flex flex-wrap items-center gap-3">
        <div className="relative w-full max-w-xs">
          <i className="fa-solid fa-magnifying-glass absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-300 text-xs" />
          <input
            type="search" value={search} onChange={e => setSearch(e.target.value)}
            placeholder={t('targets_search')}
            className="w-full pl-8 pr-2 py-1.5 text-sm border border-slate-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-indigo-300"
          />
        </div>
        <div className="flex items-center gap-1.5 text-xs text-slate-500" role="group" aria-label={t('targets_sort_label')}>
          <span>{t('targets_sort_label')}:</span>
          {(['priority', 'distance'] as const).map(v => (
            <button
              key={v} type="button" onClick={() => setSortBy(v)} aria-pressed={sortBy === v}
              className={`px-2.5 py-1 rounded-lg border ${sortBy === v
                ? 'bg-indigo-600 border-indigo-600 text-white'
                : 'bg-white border-slate-200 text-slate-600 hover:bg-slate-50'}`}
            >
              {t(v === 'priority' ? 'targets_sort_priority' : 'targets_sort_distance')}
            </button>
          ))}
        </div>
      </div>
      <Card>
        <div className="overflow-x-auto">
          <table className="w-full">
            <thead>
              <tr className="bg-slate-800 text-white text-xs uppercase tracking-wide">
                <th className="px-3 py-3 font-semibold text-center whitespace-nowrap" title={t('col_queue_pos')}>#</th>
                <th className="px-3 py-3 font-semibold text-left whitespace-nowrap">{t('col_state')}</th>
                <th className="px-3 py-3 font-semibold text-left whitespace-nowrap">{t('col_city')}</th>
                <th className="px-3 py-3 font-semibold text-left whitespace-nowrap">{t('col_player')}</th>
                <th className="px-3 py-3 font-semibold text-center whitespace-nowrap">{t('col_troops')}</th>
                <th className="px-3 py-3 font-semibold text-center whitespace-nowrap">{t('col_ships')}</th>
                <th className="px-3 py-3 font-semibold text-right whitespace-nowrap">{t('col_resources')}</th>
                <th className="px-3 py-3 font-semibold text-center" colSpan={3} />
              </tr>
            </thead>
            <tbody>
              {players.length === 0 && (
                <tr><td colSpan={10} className="p-8 text-center text-slate-400 text-sm">{t('no_players_found')}</td></tr>
              )}
              {players.map((p, idx) => {
                const isExpanded = expandedKey === p.cKey
                const cid = p.cityId ? String(p.cityId) : undefined
                const farm = cid ? farmByCity[cid] : undefined
                // A farmed target is always expandable: its controls (run now, pause, remove, the
                // tunables) used to be reachable only while the last mission was DONE with a
                // report, and an open panel closed itself when a poll changed that.
                const expandable = hasSpyReport(p) || !!farm
                const onFarmAction = (body: Record<string, unknown>, remove = false) => farmAction(String(p.cityId), body, remove)

                return (
                  <React.Fragment key={p.cKey}>
                    <TargetRow
                      p={p} idx={idx} farm={farm}
                      queuePos={cid ? queuePos[cid] : undefined}
                      sweepAt={cid ? sweepAtByCityId[cid] : undefined}
                      ambiguous={ambiguousCityKeys.has(`${p.playerName}|${p.cityName}`)}
                      dispatched={dispatchedKeys.has(p.cKey)}
                      expandable={expandable} isExpanded={isExpanded}
                      onSpy={() => setSpyTarget(p)}
                      onToggle={() => setExpandedKey(prev => prev === p.cKey ? null : p.cKey)}
                      onForceWarehouse={() => handleForceWarehouse(p)}
                      onRecall={() => handleRecallSpy(p)}
                      onIgnore={() => ignore(p)}
                      onRemoveFarm={() => onFarmAction({}, true)}
                    />
                    {isExpanded && expandable && (
                      <TargetDetails
                        p={p} farm={farm} farmed={!!cid && farmIds.has(cid)}
                        onFarmAction={onFarmAction}
                        onAddFarm={mode => addFarm(p, mode)}
                        onAttack={() => setAttackTarget(p)}
                      />
                    )}
                  </React.Fragment>
                )
              })}
            </tbody>
          </table>
        </div>
        <div className="px-5 py-3 border-t border-slate-100 text-xs text-slate-400">
          {players.length !== 1 ? t('player_count_plural', { n: players.length }) : t('player_count_single', { n: players.length })}
        </div>
      </Card>

      {spyTarget && (
        <SpyModal
          player={spyTarget}
          ownCities={ownCities}
          spyCounts={spyCounts}
          originCityId={spyOriginCityId}
          onClose={() => setSpyTarget(null)}
          onDispatched={() => {
            setDispatchedKeys(prev => new Set([...prev, spyTarget.cKey]))
            pushToast(t('spy_queued_ok', { player: spyTarget.playerName }), 'ok')
          }}
        />
      )}

      {attackTarget && (
        <AttackModal
          player={attackTarget}
          ownCities={ownCities}
          defaultOriginCityId={spyOriginCityId}
          onClose={() => setAttackTarget(null)}
          onQueued={(name, at) => pushToast(at
            ? t('attack_queued_at', { player: name, at: new Date(at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) })
            : t('attack_queued', { player: name }), 'ok')}
        />
      )}

      {/* Confirmation modal for force-warehouse and recall */}
      {confirmModal && (
        <ConfirmModal
          title={confirmModal.action === 'force-warehouse' ? t('btn_force_warehouse') : t('btn_recall_spy')}
          tone={confirmModal.action === 'recall' ? 'blue' : 'amber'}
          body={
            <>
              {confirmModal.player.cityName}
              {ambiguousCityKeys.has(`${confirmModal.player.playerName}|${confirmModal.player.cityName}`) && (
                <span className="text-slate-400 text-xs ml-1">({confirmModal.player.cityId})</span>
              )}
              {' '}— {confirmModal.player.playerName}
            </>
          }
          onCancel={() => setConfirmModal(null)}
          onConfirm={handleConfirmAction}
        />
      )}
    </div>
  )
}
