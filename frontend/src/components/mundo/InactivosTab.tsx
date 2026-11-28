import React, { useState, useEffect, useCallback, useMemo } from 'react'
import { useT } from '../../i18n'
import { fmt } from '../../utils'
import { Card } from '../ui/Card'
import { Td } from '../ui/TableCells'
import { ConfirmModal, askConfirm } from '../ui/Modal'
import { pushToast } from '../ui/Toast'
import { apiAction } from '../../api'
import { useLiveRefresh } from '../../hooks/useLiveRefresh'
import { SpyModal } from './SpyModal'
import { AttackModal } from './AttackModal'
import { FarmSettings } from '../dispatch/FarmSettings'
import type { WorldScanData, WorldScanPlayer, OwnCity } from '../../types'
import type { CitySpyCounts, LootStat, SpyMission } from './types'
import type { FarmTarget } from '../../types/farm'

// A verified full sweep lets a NON-fleet target be added to farm/loop without re-scouting for this long
// (mirrors the farm's _SWEEP_REUSE_MAX_AGE). Fleet targets are always re-scouted regardless.
const SAFE_SWEEP_VALID_MIN = 24 * 60

// One line saying what the farm will do with a target next, and why.
function farmLine(f: FarmTarget, t: (k: string, v?: Record<string, string | number>) => string): string {
  const hhmm = (ts?: number) => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : ''
  const now = Date.now() / 1000
  if (f.state === 'ATTACKING')
    return f.attack_return_at ? t('farm_line_back', { t: hhmm(f.attack_return_at) }) : ''
  if (f.state === 'SPYING') return t('farm_line_report')
  const why: string[] = []
  if (!f.swept_at) why.push(t('farm_line_unswept'))
  else if (f.is_fleet_target === 1) {
    const ships = f.last_enemy_ships || 0
    const back = f.enemy_return_at && f.enemy_return_at > now ? ' ' + t('farm_line_fleet_back', { t: hhmm(f.enemy_return_at) }) : ''
    // say what the flag rests on: ships seen, or how many clean sweeps it has had since
    const clean = !ships && f.clean_sweeps ? ' ' + t('farm_line_clean', { n: f.clean_sweeps }) : ''
    why.push((ships > 0 ? t('farm_line_fleet_n', { n: ships }) : t('farm_line_fleet')) + back + clean)
  }
  if (f.scout_fail_count) why.push(t('farm_line_fails', { n: f.scout_fail_count }))
  if (f.scout_fail_rounds) why.push(t('farm_line_rounds', { n: f.scout_fail_rounds }))
  const due = !f.next_run_at || f.next_run_at <= now
  const act = f.next_action === 'attack' ? t('farm_line_attack') : t('farm_line_spy')
  const when = due ? t('farm_line_now') : hhmm(f.next_run_at)
  return [`${act} · ${when}`, ...why].join(' — ')
}

// ── EnrichedPlayer ────────────────────────────────────────────────────────────

interface EnrichedPlayer extends WorldScanPlayer {
  mission: SpyMission | undefined
  totalResources: number | null
  hasTroops: boolean | null   // null = no garrison data; false = clear; true = has troops
  hasShips: boolean | null
  combatShips: number   // ships that fight a blockade (0 when unknown) — from the backend
  priority: number
  cKey: string  // cityId (or fallback) — mission/dispatched lookup, unique per city
  pKey: string  // `${playerId}_${islandX}_${islandY}` — mark/ignore key (per player+island)
  realLoot: LootStat | null      // what raids really brought home from this city
  realPerRaid: number | null     // realLoot.total / realLoot.raids
}

const lootKey = (player?: string, city?: string) => `${(player || '').toLowerCase()}|${(city || '').toLowerCase()}`

// One city's real loot from its id-matched row plus any older name-matched row.
function mergeLoot(a?: LootStat, b?: LootStat): LootStat | null {
  if (!a) return b ?? null
  if (!b) return a
  return {
    ...a,
    raids: a.raids + b.raids, total: a.total + b.total, last_ts: Math.max(a.last_ts, b.last_ts),
    wood: a.wood + b.wood, wine: a.wine + b.wine, marble: a.marble + b.marble,
    crystal: a.crystal + b.crystal, sulfur: a.sulfur + b.sulfur,
  }
}

// The loot figure used to filter and rank targets (P13.39): the real average per raid when
// raids have come home, otherwise the scouted warehouse; null = unknown.
function lootScore(p: EnrichedPlayer): number | null {
  return p.realPerRaid ?? p.totalResources
}

// ── MissionStatePill ──────────────────────────────────────────────────────────

function MissionStatePill({ priority, mission }: {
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

// Number field for a farm setting: edits a local draft and saves once on blur/Enter. Bound
// straight to the server value with a POST per keystroke, every keypress was reverted until the
// next 30s poll, so the fields could not actually be typed into.
function FarmNumInput({ value, min, max, className, onCommit }: {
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

const RES_LABELS: Record<string, string> = {
  wood: 'Madeira', wine: 'Vinho', marble: 'Mármore', glass: 'Cristal', sulfur: 'Enxofre',
}
const RES_KEYS = ['wood', 'wine', 'marble', 'glass', 'sulfur'] as const

const _ACTIVE_SPY_STATES = new Set([
  'TRAVELING', 'WAITING_AT_CITY', 'EXECUTING', 'EXECUTING_WAREHOUSE',
  'WAITING_FOR_GARRISON', 'EXECUTING_GARRISON',
])

export function InactivosTab({ scanData, loading, error, onForceRefresh, ownCities, spyCounts, spyOriginCityId }: InactivosTabProps) {
  const t = useT()
  const [expandedKey,    setExpandedKey]    = useState<string | null>(null)
  const [search,         setSearch]         = useState('')
  const [spyTarget,      setSpyTarget]      = useState<EnrichedPlayer | null>(null)
  const [attackTarget,   setAttackTarget]   = useState<EnrichedPlayer | null>(null)
  const [dispatchedKeys, setDispatchedKeys] = useState<Set<string>>(new Set())
  const [missions,       setMissions]       = useState<SpyMission[]>([])
  const [minLootTotal,   setMinLootTotal]   = useState(50000)
  const [ignoredKeys,    setIgnoredKeys]    = useState<Set<string>>(new Set())
  const [confirmModal,   setConfirmModal]   = useState<{ action: 'force-warehouse' | 'recall', player: EnrichedPlayer } | null>(null)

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
  const [farmIds,     setFarmIds]     = useState<Set<string>>(new Set())
  const [farmByCity,  setFarmByCity]  = useState<Record<string, FarmTarget>>({})
  // Real loot per source CITY (not per player): an owner with several cities must not show the sum
  // of all of them on each row. Matched by city id (P13.39); returns logged before ids were
  // recorded fall back to player + city name, like the farm's own figure (db _farm_real_loot).
  const [lootStats, setLootStats] = useState<LootStat[]>([])
  const [showFarmSettings, setShowFarmSettings] = useState(false)
  const loadFarm = () => fetch('/api/farm').then(r => r.json())
    .then((d: FarmTarget[]) => {
      if (!Array.isArray(d)) return
      setFarmIds(new Set(d.map(f => String(f.target_city_id))))
      setFarmByCity(Object.fromEntries(d.map(f => [String(f.target_city_id), f])))
    }).catch(() => {})  // background poll — stays silent on failure
  const loadLoot = () => fetch('/api/loot-stats?by=city').then(r => r.json())
    .then((d: LootStat[]) => {
      if (Array.isArray(d)) setLootStats(d)
    }).catch(() => {})
  useEffect(() => { loadFarm(); loadLoot() }, [])
  useLiveRefresh(() => { loadFarm(); loadLoot() }, ['db'], { minGapMs: 10000 })

  async function handleAddFarm(p: EnrichedPlayer, mode: 'farm' | 'loop' = 'farm') {
    if (!p.cityId) return
    const res = await apiAction('/api/farm/add', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        targetCityId: p.cityId, targetCityName: p.cityName, targetPlayer: p.playerName,
        islandId: p.islandId, islandX: p.islandX, islandY: p.islandY, mode,
      }),
    })
    if (res) {
      setFarmIds(prev => new Set([...prev, String(p.cityId)]))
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

  const handleIgnore = useCallback((p: EnrichedPlayer) => {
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

  const players = useMemo((): EnrichedPlayer[] => {
    const enriched: EnrichedPlayer[] = []
    const seenCityIds = new Set<string>()

    // Turn a (real or synthesized) scan player into an enriched target row: attach its latest
    // spy mission, derive seen loot / garrison, and compute the pipeline priority.
    const enrichOne = (p: WorldScanPlayer): EnrichedPlayer => {
      const pKey = `${p.playerId}_${p.islandX}_${p.islandY}`
      const cKey = p.cityId || `${p.playerName}_${p.cityName}_${p.islandX}_${p.islandY}`
      const mission = p.cityId ? latestMissionByCityId[p.cityId] : undefined

      let totalResources: number | null = null
      let hasTroops: boolean | null = null
      let hasShips: boolean | null = null
      let combatShips = 0

      if (mission?.state === 'DONE' && mission.result) {
        const res = mission.result.resources
        if (res) totalResources = Object.values(res).reduce((s, v) => s + (v || 0), 0)
        // The backend says whether the garrison leg really completed and what it saw. A failed
        // scout leaves both unknown (—) instead of reading as "no troops, no ships".
        if (mission.garrisonOk) {
          hasTroops = (mission.enemyTroops ?? 0) > 0
          hasShips = (mission.enemyShips ?? 0) > 0
          combatShips = mission.enemyCombatShips ?? 0
        }
      }

      let priority = 1
      if (mission) {
        if (mission.state === 'FAILED') priority = 0
        else if (_ACTIVE_SPY_STATES.has(mission.state)) priority = 2
        else if (mission.state === 'DONE') {
          const hasResources = !!(mission.result?.resources && Object.keys(mission.result.resources).length > 0)
          if (!mission.result || !hasResources) priority = 1
          else if (mission.garrisonOk) {
            priority = (totalResources || 0) >= minLootTotal ? (hasShips ? 5 : 6) : 4
          } else {
            priority = 3
          }
        }
      }

      const realLoot = realLootOf(p)
      const realPerRaid = realLoot && realLoot.raids > 0 ? Math.round(realLoot.total / realLoot.raids) : null
      return { ...p, mission, totalResources, hasTroops, hasShips, combatShips, priority, cKey, pKey, realLoot, realPerRaid }
    }

    // 1) Inactive players discovered by the world scan.
    for (const p of scanData?.players || []) {
      if (p.state !== 'inactive') continue
      const pKey = `${p.playerId}_${p.islandX}_${p.islandY}`
      const ignoreKey = p.cityId ? `${p.playerId}_${p.cityId}` : pKey
      // An ENABLED farm target is never hidden: the ignore mark is keyed per player+island, so
      // draining one city (Town-V) auto-ignored every city of that owner on the island and hid
      // Town-VIV / Town-VII while the farm was still raiding them.
      const farmOn = !!(p.cityId && farmByCity[String(p.cityId)]?.enabled)
      if (!farmOn && (ignoredKeys.has(ignoreKey) || ignoredKeys.has(pKey))) {
        // Ignored (e.g. auto-ignored after the farm drained it): keep it out of the active list
        // AND mark its city seen, so the farm-target synthesis below can't re-add it — a drained
        // target belongs only in the Ignoradas tab, not here. (A paused-but-not-ignored target is
        // not caught here, so it still shows with its resume button.)
        if (p.cityId) seenCityIds.add(String(p.cityId))
        continue
      }
      if (p.cityId) seenCityIds.add(String(p.cityId))
      enriched.push(enrichOne(p))
    }

    // 2) Farm targets absent from the current scan (e.g. added manually, or the scan is stale).
    //    Synthesize a row from the farm record so every target lives in one unified list
    //    instead of being split between this page and the Combat/Farm tab (Phase 3).
    //    When the scan still lists the city (owner now on vacation / active), reuse that real
    //    record: the 🚫 ignore button needs the real playerId — a synthetic `farm_<id>` key was
    //    written to the marks table and never matched anything, so ignoring did nothing.
    const scanByCity: Record<string, WorldScanPlayer> = {}
    for (const sp of scanData?.players || []) if (sp.cityId) scanByCity[String(sp.cityId)] = sp
    for (const [cid, f] of Object.entries(farmByCity)) {
      if (seenCityIds.has(String(cid))) continue
      seenCityIds.add(String(cid))
      const real = scanByCity[String(cid)]
      if (real) {
        const pKey = `${real.playerId}_${real.islandX}_${real.islandY}`
        if (!f.enabled && (ignoredKeys.has(`${real.playerId}_${real.cityId}`) || ignoredKeys.has(pKey))) continue
        enriched.push(enrichOne(real))
        continue
      }
      const synth: WorldScanPlayer = {
        playerId: `farm_${cid}`,
        cityId: String(cid),
        islandId: f.island_id != null ? String(f.island_id) : undefined,
        playerName: f.target_player || '',
        state: 'inactive',
        cityName: f.target_city_name || String(cid),
        islandName: '',
        islandX: f.island_x ?? 0,
        islandY: f.island_y ?? 0,
        nearestOwnCity: '',
        distance: Number.MAX_SAFE_INTEGER,
        mark: '',
        isNew: false,
      }
      enriched.push(enrichOne(synth))
    }

    // Below-minimum-loot cities are noise: keep a row only if the farm is actively working it,
    // or its known loot reaches the minimum. Unknown loot (never scouted) stays. This must apply
    // to the farm-synthesized rows too — a drained, disabled target that dropped out of the scan
    // would otherwise be re-created here with no filter at all. What raids really brought home
    // (average per return) wins over the scouted warehouse (P13.39): the farm's `last_loot` is a
    // spy estimate, not a yield.
    const needle = search.trim().toLowerCase()
    const visible = enriched.filter(p => {
      if (needle && !`${p.playerName} ${p.cityName} ${p.islandName ?? ''} ${p.allyTag ?? ''}`.toLowerCase().includes(needle))
        return false
      const farm = p.cityId ? farmByCity[String(p.cityId)] : undefined
      if (farm?.enabled) return true
      // A target paused after empty returns has a real yield near 0 by definition, so the loot
      // floor below would hide exactly the rows whose "paused" note the user needs to see.
      if (farm && farm.empty_returns) return true
      const known = lootScore(p)
      return known === null || known >= minLootTotal
    })

    visible.sort((a, b) => {
      // Queued (farmed, enabled) targets lead, in queue order; discoveries follow.
      const qa = a.cityId ? queuePos[String(a.cityId)] : undefined
      const qb = b.cityId ? queuePos[String(b.cityId)] : undefined
      if (qa && qb) return qa - qb
      if (qa && !qb) return -1
      if (!qa && qb) return 1
      if (b.priority !== a.priority) return b.priority - a.priority
      // within a priority: real yield per raid when known, else the scouted warehouse
      const la = lootScore(a), lb = lootScore(b)
      if (la !== null && lb !== null && la !== lb) return lb - la
      if (la !== null && lb === null) return -1
      if (la === null && lb !== null) return 1
      if (a.distance !== b.distance) return a.distance - b.distance
      return a.cKey.localeCompare(b.cKey)
    })

    return visible
  }, [scanData, ignoredKeys, latestMissionByCityId, minLootTotal, farmByCity, queuePos, search, realLootOf])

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
      <div className="mb-2 relative max-w-xs">
        <i className="fa-solid fa-magnifying-glass absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-300 text-xs" />
        <input
          type="search" value={search} onChange={e => setSearch(e.target.value)}
          placeholder={t('targets_search')}
          className="w-full pl-8 pr-2 py-1.5 text-sm border border-slate-200 rounded-lg bg-white focus:outline-none focus:ring-2 focus:ring-indigo-300"
        />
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
                const isExpanded  = expandedKey === p.cKey
                const hasReport   = p.mission?.state === 'DONE' && !!p.mission.result &&
                  !!(p.mission.result.resources && Object.keys(p.mission.result.resources).length > 0)
                const isActiveSpy = !!p.mission && _ACTIVE_SPY_STATES.has(p.mission.state)
                // A farmed target is always expandable: its controls (run now, pause, remove, the
                // tunables) used to be reachable only while the last mission was DONE with a
                // report, and an open panel closed itself when a poll changed that.
                const inFarm      = !!(p.cityId && farmByCity[String(p.cityId)])

                return (
                  <React.Fragment key={p.cKey}>
                    <tr className={`border-b transition-colors ${
                      isExpanded ? 'border-indigo-200 bg-indigo-50/30' : 'border-slate-100 hover:bg-slate-50'
                    } ${!isExpanded && idx % 2 ? 'bg-slate-50/40' : ''}`}>
                      <Td className="text-center px-1">
                        {(() => {
                          const q = p.cityId ? queuePos[String(p.cityId)] : undefined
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
                            const f = p.cityId ? farmByCity[String(p.cityId)] : undefined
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
                            const f = p.cityId ? farmByCity[String(p.cityId)] : undefined
                            if (!f) return null
                            // another player's fleet holds the port: the farm does nothing here
                            if (f.port_blocked_by)
                              return <span className="text-[10px] text-red-600 leading-tight max-w-[11rem]">{t('farm_line_port_blocked', { p: f.port_blocked_by })}</span>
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
                          {ambiguousCityKeys.has(`${p.playerName}|${p.cityName}`) && (
                            <span className="text-slate-400 text-xs font-normal ml-1">({p.cityId})</span>
                          )}
                        </div>
                        <div className="text-xs text-slate-400">{p.islandName} ({p.islandX},{p.islandY})</div>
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
                          onClick={() => setSpyTarget(p)}
                          title={!p.cityId || !p.islandId ? t('spy_no_city_id') : t('spy_send_btn')}
                          disabled={!p.cityId || !p.islandId}
                          className={`w-7 h-7 rounded-lg flex items-center justify-center text-xs transition-colors ${
                            !p.cityId || !p.islandId
                              ? 'bg-slate-50 text-slate-200 cursor-not-allowed'
                              : dispatchedKeys.has(p.cKey)
                                ? 'bg-amber-200 text-amber-700 hover:bg-amber-300'
                                : p.mission?.state === 'DONE'
                                  ? 'bg-emerald-100 text-emerald-700 hover:bg-emerald-200'
                                  : isActiveSpy
                                    ? 'bg-indigo-100 text-indigo-600 hover:bg-indigo-200'
                                    : p.mission?.state === 'FAILED'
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
                          {(hasReport || inFarm) ? (
                            <button
                              onClick={() => setExpandedKey(prev => prev === p.cKey ? null : p.cKey)}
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
                              onClick={() => handleForceWarehouse(p)}
                              title={t('btn_force_warehouse')}
                              className="w-7 h-7 rounded-lg flex items-center justify-center text-xs text-amber-400 hover:text-amber-600 hover:bg-amber-50 transition-colors"
                            >
                              <i className="fa-solid fa-magnifying-glass" />
                            </button>
                          ) : <span className="block w-7 h-7" />}
                          {/* Safe target: warehouse + garrison + movements all succeeded */}
                          {p.cityId && sweepAtByCityId[String(p.cityId)] ? (() => {
                            const ageMin = Math.max(0, Math.round((Date.now() / 1000 - sweepAtByCityId[String(p.cityId)]) / 60))
                            const isFleet = !!p.cityId && farmByCity[String(p.cityId)]?.is_fleet_target === 1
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
                              onClick={() => handleRecallSpy(p)}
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
                            onClick={() => handleIgnore(p)}
                            title={t('btn_ignore_city')}
                            className="w-7 h-7 rounded-lg flex items-center justify-center text-xs text-slate-300 hover:text-red-400 hover:bg-red-50 transition-colors"
                          >
                            🚫
                          </button>
                          ) : <span className="block w-7 h-7" />}
                          {p.cityId && farmByCity[String(p.cityId)] ? (
                            <button
                              onClick={() => farmAction(String(p.cityId), {}, true)}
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

                    {isExpanded && (hasReport || inFarm) && (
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
                            {(() => {
                              const f = p.cityId ? farmByCity[String(p.cityId)] : undefined
                              if (!f) return null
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
                                        onCommit={v => farmAction(String(p.cityId), { minLoot: v })} />
                                    </span>
                                    <button
                                      onClick={() => farmAction(String(p.cityId), { mode: f.mode === 'loop' ? 'farm' : 'loop' })}
                                      title={t('farm_mode_hint')}
                                      className="px-1.5 py-0.5 rounded border border-slate-200 hover:bg-slate-50 text-slate-500"
                                    >
                                      <i className={`fa-solid ${f.mode === 'loop' ? 'fa-repeat' : 'fa-seedling'} mr-1`} />
                                      {f.mode === 'loop' ? t('farm_mode_loop') : t('farm_mode_farm')}
                                    </button>
                                    <span className="flex items-center gap-1" title={t('farm_maxships_hint')}>
                                      {t('farm_maxships')}
                                      <FarmNumInput min={0} max={9999} value={f.max_enemy_ships ?? 0} className="w-14 border border-slate-200 rounded px-1 py-0.5 text-right"
                                        onCommit={v => farmAction(String(p.cityId), { maxEnemyShips: v })} />
                                    </span>
                                    {f.is_fleet_target === 1 && (
                                      <>
                                        <span className="flex items-center gap-1" title={t('farm_fleetlead_hint')}>
                                          {t('farm_fleetlead')}
                                          <FarmNumInput min={1} max={120} value={f.fleet_lead_min ?? 5} className="w-12 border border-slate-200 rounded px-1 py-0.5 text-right"
                                        onCommit={v => farmAction(String(p.cityId), { fleetLeadMin: v })} />min
                                        </span>
                                        <span className="flex items-center gap-1" title={t('farm_disperse_hint')}>
                                          {t('farm_disperse')}
                                          <FarmNumInput min={1} max={1440} value={f.disperse_min ?? 240} className="w-14 border border-slate-200 rounded px-1 py-0.5 text-right"
                                        onCommit={v => farmAction(String(p.cityId), { disperseMin: v })} />min
                                        </span>
                                      </>
                                    )}
                                  </div>
                                  <div className="ml-auto flex items-center gap-3">
                                    <button onClick={() => farmAction(String(p.cityId), { runNow: true })}
                                            disabled={f.state === 'ATTACKING'}
                                            className="text-xs text-indigo-500 hover:text-indigo-700 font-medium disabled:opacity-40 disabled:cursor-not-allowed" title={f.state === 'ATTACKING' ? t('farm_runnow_busy') : t('farm_runnow')}>
                                      <i className="fa-solid fa-bolt mr-1" />{t('farm_runnow')}
                                    </button>
                                    <button onClick={() => farmAction(String(p.cityId), { enabled: !f.enabled })}
                                            className="text-xs text-slate-500 hover:text-slate-700"
                                            title={f.enabled ? t('pause_pause') : t('pause_resume')}>
                                      <i className={`fa-solid ${f.enabled ? 'fa-pause' : 'fa-play'}`} />
                                    </button>
                                    <button onClick={() => farmAction(String(p.cityId), {}, true)}
                                            className="text-xs text-red-400 hover:text-red-600" title={t('farm_remove')}>
                                      <i className="fa-solid fa-trash" />
                                    </button>
                                  </div>
                                </div>
                              )
                            })()}

                            {/* Manual attack + add-to-farm (when spied and ready) */}
                            <div className="flex justify-end items-center gap-2 pt-1">
                              {/* Ships in port (priority 5) can be farmed too (P13.41): the farm blockades
                                  first. They used to be addable only from the Combat search. */}
                              {p.priority === 5 && p.cityId && !farmIds.has(String(p.cityId)) && (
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
                                farmIds.has(String(p.cityId)) ? (
                                  <span className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-emerald-600">
                                    <i className="fa-solid fa-seedling" /> {t('farm_in')}
                                  </span>
                                ) : (
                                  <>
                                    <button
                                      onClick={() => handleAddFarm(p)}
                                      title={t('farm_add')}
                                      className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-amber-500 hover:bg-amber-600 text-white rounded-lg transition-colors"
                                    >
                                      <i className="fa-solid fa-seedling" /> {t('farm_add')}
                                    </button>
                                    <button
                                      onClick={() => handleAddFarm(p, 'loop')}
                                      title={t('loop_add_hint')}
                                      className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-rose-600 hover:bg-rose-700 text-white rounded-lg transition-colors"
                                    >
                                      <i className="fa-solid fa-repeat" /> {t('loop_add')}
                                    </button>
                                  </>
                                )
                              )}
                              <button
                                onClick={() => setAttackTarget(p)}
                                className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-red-600 hover:bg-red-700 text-white rounded-lg transition-colors"
                              >
                                <i className="fa-solid fa-crosshairs" /> {t('attack_prepare')}
                              </button>
                            </div>
                          </div>
                        </td>
                      </tr>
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

// ── IgnoradasTab ──────────────────────────────────────────────────────────────

