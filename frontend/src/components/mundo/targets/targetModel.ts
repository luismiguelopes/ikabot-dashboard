// Pure model of the targets tab: the enriched row type and the functions that build, filter
// and rank the list. No React here, so the rules can be read (and tested) on their own.
import type { WorldScanData, WorldScanPlayer } from '../../../types'
import type { LootStat, SpyMission } from '../types'
import type { FarmTarget } from '../../../types/farm'

// A verified full sweep lets a NON-fleet target be added to farm/loop without re-scouting for this long
// (mirrors the farm's _SWEEP_REUSE_MAX_AGE). Fleet targets are always re-scouted regardless.
export const SAFE_SWEEP_VALID_MIN = 24 * 60

export const RES_LABELS: Record<string, string> = {
  wood: 'Madeira', wine: 'Vinho', marble: 'Mármore', glass: 'Cristal', sulfur: 'Enxofre',
}
export const RES_KEYS = ['wood', 'wine', 'marble', 'glass', 'sulfur'] as const

export const ACTIVE_SPY_STATES = new Set([
  'TRAVELING', 'WAITING_AT_CITY', 'EXECUTING', 'EXECUTING_WAREHOUSE',
  'WAITING_FOR_GARRISON', 'EXECUTING_GARRISON',
])

// A failed scout older than this says nothing about the target any more: the row shows it
// muted (with its reason) instead of as a red "failed" at the bottom of the list.
export const FAILED_STALE_DAYS = 7

export function isStaleFailure(m: SpyMission | undefined, now = Date.now() / 1000): boolean {
  return m?.state === 'FAILED' && now - (m.dispatchedAt || 0) > FAILED_STALE_DAYS * 86400
}

// The owner went on vacation or became active again after the world scan read the city: the
// row is no target until a newer scan reads it as inactive again (or the farm works it).
export function failedOnOwner(m: SpyMission | undefined, p: WorldScanPlayer): boolean {
  return m?.state === 'FAILED' && !!m.failKind && (p.seenAt ?? 0) < (m.dispatchedAt || 0)
}

type Translate = (k: string, v?: Record<string, string | number>) => string

// One line saying what the farm will do with a target next, and why.
export function farmLine(f: FarmTarget, t: Translate): string {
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

export interface EnrichedPlayer extends WorldScanPlayer {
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

export const lootKey = (player?: string, city?: string) => `${(player || '').toLowerCase()}|${(city || '').toLowerCase()}`

// One city's real loot from its id-matched row plus any older name-matched row.
export function mergeLoot(a?: LootStat, b?: LootStat): LootStat | null {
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
export function lootScore(p: EnrichedPlayer): number | null {
  return p.realPerRaid ?? p.totalResources
}

// True when the latest mission is a DONE scout that read the warehouse.
export function hasSpyReport(p: EnrichedPlayer): boolean {
  return p.mission?.state === 'DONE' && !!p.mission.result &&
    !!(p.mission.result.resources && Object.keys(p.mission.result.resources).length > 0)
}

export interface BuildTargetsInput {
  scanData: WorldScanData | null
  ignoredKeys: Set<string>
  latestMissionByCityId: Record<string, SpyMission>
  minLootTotal: number
  farmByCity: Record<string, FarmTarget>
  queuePos: Record<string, number>
  search: string
  realLootOf: (p: WorldScanPlayer) => LootStat | null
  // 'distance' lists nearest first (to scout in order); 'priority' is the pipeline ranking.
  sortBy?: TargetSort
}

export type TargetSort = 'priority' | 'distance'

// The rows of the targets tab: scan inactives plus farm targets the scan no longer lists,
// filtered by search and minimum loot, ranked farm queue first.
export function buildTargets({
  scanData, ignoredKeys, latestMissionByCityId, minLootTotal, farmByCity, queuePos, search, realLootOf,
  sortBy = 'priority',
}: BuildTargetsInput): EnrichedPlayer[] {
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
      if (mission.state === 'FAILED') priority = isStaleFailure(mission) ? 1 : 0
      else if (ACTIVE_SPY_STATES.has(mission.state)) priority = 2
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
    if (!farmOn && p.cityId && failedOnOwner(latestMissionByCityId[p.cityId], p)) continue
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

  if (sortBy === 'distance') {
    // Nearest first; farm targets the scan no longer lists have no distance and go last.
    visible.sort((a, b) => (a.distance - b.distance) || a.cKey.localeCompare(b.cKey))
    return visible
  }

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
}
