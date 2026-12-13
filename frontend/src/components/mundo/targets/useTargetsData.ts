// Data for the targets tab: spy missions, farm targets, real loot and ignore marks, kept fresh
// from the bot's SQLite writes, plus the actions that change them.
import { useState, useEffect, useCallback, useMemo } from 'react'
import { useT } from '../../../i18n'
import { askConfirm } from '../../ui/Modal'
import { pushToast } from '../../ui/Toast'
import { apiAction } from '../../../api'
import { useLiveRefresh } from '../../../hooks/useLiveRefresh'
import { useFarmTargets, addFarmTarget } from '../../../hooks/useFarmTargets'
import type { WorldScanData, WorldScanPlayer } from '../../../types'
import type { LootStat, SpyMission } from '../types'
import type { FarmTarget } from '../../../types/farm'
import { buildTargets, lootKey, mergeLoot, type EnrichedPlayer, type TargetSort } from './targetModel'

export function useTargetsData(scanData: WorldScanData | null, search: string, sortBy: TargetSort = 'priority') {
  const t = useT()
  const [missions,       setMissions]       = useState<SpyMission[]>([])
  const [minLootTotal,   setMinLootTotal]   = useState(50000)
  const [ignoredKeys,    setIgnoredKeys]    = useState<Set<string>>(new Set())

  useEffect(() => {
    if (!scanData?.players) return
    setIgnoredKeys(new Set(
      scanData.players
        .filter(p => p.mark === 'ignorar')
        .map(p => `${p.playerId}_${p.islandX}_${p.islandY}`)
    ))
  }, [scanData])

  // missions, farm and loot are in SQLite: refresh when the bot writes there instead of a
  // 30s poll that ran whether anything changed or not (P13.40)
  const loadMissions = useCallback(() => fetch('/api/espionage/missions').then(r => r.json())
    .then((d: { missions: SpyMission[] }) => { if (Array.isArray(d?.missions)) setMissions(d.missions) }).catch(() => {}), [])
  useEffect(() => { loadMissions() }, [loadMissions])
  useLiveRefresh(loadMissions, ['db'], { minGapMs: 10000 })

  useEffect(() => {
    fetch('/api/espionage/settings').then(r => r.json())
      .then(d => { if (d.minLootTotal != null) setMinLootTotal(d.minLootTotal) }).catch(() => {})
  }, [])

  // Farm membership + per-target loot brought — for the unified target row (Phase 3)
  const { farmTargets, reload: loadFarm } = useFarmTargets()
  // Added this session before the farm list reloads, so the row flips to "in farm" at once.
  const [justAdded, setJustAdded] = useState<Set<string>>(new Set())
  const farmByCity = useMemo((): Record<string, FarmTarget> =>
    Object.fromEntries(farmTargets.map(f => [String(f.target_city_id), f])), [farmTargets])
  const farmIds = useMemo(() =>
    new Set([...farmTargets.map(f => String(f.target_city_id)), ...justAdded]), [farmTargets, justAdded])
  // a fresh list is the truth again (a target removed later must not stay marked)
  useEffect(() => { setJustAdded(new Set()) }, [farmTargets])
  // Real loot per source CITY (not per player): an owner with several cities must not show the sum
  // of all of them on each row. Matched by city id (P13.39); returns logged before ids were
  // recorded fall back to player + city name, like the farm's own figure (db _farm_real_loot).
  const [lootStats, setLootStats] = useState<LootStat[]>([])
  const loadLoot = useCallback(() => fetch('/api/loot-stats?by=city').then(r => r.json())
    .then((d: LootStat[]) => {
      if (Array.isArray(d)) setLootStats(d)
    }).catch(() => {}), [])
  useEffect(() => { loadLoot() }, [loadLoot])
  useLiveRefresh(loadLoot, ['db'], { minGapMs: 10000 })

  async function addFarm(p: EnrichedPlayer, mode: 'farm' | 'loop' = 'farm') {
    if (!p.cityId) return
    const res = await addFarmTarget({ ...p, cityId: p.cityId }, mode)
    if (res) {
      setJustAdded(prev => new Set([...prev, String(p.cityId)]))
      pushToast(`${t(mode === 'loop' ? 'loop_add' : 'farm_add')}: ${p.cityName}`, 'ok')
    }
    loadFarm()
  }

  async function farmAction(cityId: string, body: Record<string, unknown>, remove = false) {
    // Removing wipes the target's history (sweep, counters, tunables) and forces a new first
    // full sweep if it is added again — one click used to do it.
    if (remove && !(await askConfirm(t('farm_remove_confirm')))) return
    await apiAction(remove ? '/api/farm/remove' : '/api/farm/update', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ targetCityId: cityId, ...body }),
    })
    loadFarm()
  }

  const ignore = useCallback((p: EnrichedPlayer) => {
    // The mark is per player+island and every click adds a strike (4 = permanent). On an
    // active farm target the row does not hide, so repeated clicks used to stack strikes.
    if (p.cityId && farmByCity[String(p.cityId)]?.enabled) {
      pushToast(t('ignore_farm_target'), 'error')
      return
    }
    const ignoreKey = p.cityId ? `${p.playerId}_${p.cityId}` : p.pKey
    setIgnoredKeys(prev => new Set([...prev, ignoreKey]))
    apiAction('/api/world-scan/mark', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ playerId: p.playerId, cityId: p.cityId, islandX: p.islandX, islandY: p.islandY, status: 'ignorar', note: 'Ignorado manualmente' }),
    })
  }, [farmByCity, t])

  const latestMissionByCityId = useMemo(() => {
    const map: Record<string, SpyMission> = {}
    for (const m of missions) {
      const key = m.targetCityId
      if (!key) continue
      if (!map[key] || m.dispatchedAt > map[key].dispatchedAt) map[key] = m
    }
    return map
  }, [missions])

  // Verified full sweep per city, taken from the newest COMPLETED scout — the same report the farm
  // judges. A newer scout that is still running or failed must not hide it (the farm keeps
  // re-scouting fleet targets, so the latest mission of a city rarely carries the mark).
  const sweepAtByCityId = useMemo(() => {
    const newest: Record<string, SpyMission> = {}
    for (const m of missions) {
      if (!m.targetCityId || m.state !== 'DONE') continue
      if (!newest[m.targetCityId] || m.dispatchedAt > newest[m.targetCityId].dispatchedAt) newest[m.targetCityId] = m
    }
    const map: Record<string, number> = {}
    for (const [cid, m] of Object.entries(newest)) if (m.fullSweepAt) map[cid] = m.fullSweepAt
    return map
  }, [missions])

  const ambiguousCityKeys = useMemo((): Set<string> => {
    if (!scanData?.players) return new Set()
    const counts: Record<string, number> = {}
    for (const p of scanData.players)
      counts[`${p.playerName}|${p.cityName}`] = (counts[`${p.playerName}|${p.cityName}`] || 0) + 1
    return new Set(Object.keys(counts).filter(k => counts[k] > 1))
  }, [scanData])

  // Farm queue position, mirroring farm_manager._queue_head and the Combat/Farm panel:
  // the one mid-cycle target leads, then enabled IDLE targets by loot/hour desc. Drained
  // (disabled) targets get no position. Lets the unified list show #1, #2… inline.
  const queuePos = useMemo((): Record<string, number> => {
    // The position comes from the backend, in the order the bot really works the targets.
    const pos: Record<string, number> = {}
    for (const f of Object.values(farmByCity))
      if (f.enabled && f.queue_pos) pos[String(f.target_city_id)] = f.queue_pos
    return pos
  }, [farmByCity])

  const realLootOf = useMemo(() => {
    const byId: Record<string, LootStat> = {}
    const byName: Record<string, LootStat> = {}
    for (const ls of lootStats) {
      if (ls.from_city_id) byId[ls.from_city_id] = ls
      else byName[lootKey(ls.from_player, ls.from_city)] = ls
    }
    return (p: WorldScanPlayer): LootStat | null => {
      const a = p.cityId ? byId[String(p.cityId)] : undefined
      const b = byName[lootKey(p.playerName, p.cityName)]
      return mergeLoot(a, b)
    }
  }, [lootStats])

  const players = useMemo((): EnrichedPlayer[] => buildTargets({
    scanData, ignoredKeys, latestMissionByCityId, minLootTotal, farmByCity, queuePos, search, realLootOf, sortBy,
  }), [scanData, ignoredKeys, latestMissionByCityId, minLootTotal, farmByCity, queuePos, search, realLootOf, sortBy])

  return {
    players, farmIds, farmByCity, queuePos, sweepAtByCityId, ambiguousCityKeys,
    addFarm, farmAction, ignore,
  }
}
