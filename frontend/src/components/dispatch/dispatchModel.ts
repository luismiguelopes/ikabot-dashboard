// Types and pure helpers of the dispatch panel: target search and the launch time.
import type { OwnCity, WorldScanPlayer } from '../../types'
import type { FarmTarget } from '../../types/farm'

export interface DispatchTarget {
  type:       'own' | 'enemy'
  cityId:     string
  cityName:   string
  playerName: string
  islandId:   string
  islandX:    number
  islandY:    number
  state?:     string
}

export interface PendingAttack {
  id:               string
  originCityId:     string
  originCityName:   string
  targetCityId:     string
  targetCityName:   string
  targetPlayerName: string
  islandX:          number
  islandY:          number
  units:            Record<string, number>
  missionType:      string
  addedAt:          number
  dispatchAfter:    number
  waitsForFleet?:   string
  transporters?:    number
}

export type ScheduleType = 'now' | 'delay' | 'at' | 'arrive'

// Mirrors ATTACK_DISPATCH_GRACE_SECS in app.py: for this long after its dispatch time the bot
// may be sending the attack, so it can no longer be cancelled (the backend refuses with 409).
const DISPATCH_GRACE_SECS = 5 * 60
export const beingDispatched = (item: PendingAttack, now: number) =>
  !item.waitsForFleet && now >= item.dispatchAfter && now - item.dispatchAfter < DISPATCH_GRACE_SECS

export function searchTargets(opts: {
  query:          string
  mode:           'own' | 'enemy'
  ownCities:      OwnCity[]
  originCityName: string
  scanPlayers:    WorldScanPlayer[]
  farmTargets:    FarmTarget[]
  spyTargets:     DispatchTarget[]
}): DispatchTarget[] {
  const q = opts.query.trim().toLowerCase()
  if (!q || q.length < 2) return []
  if (opts.mode === 'own') {
    return opts.ownCities
      .filter(c => c.name !== opts.originCityName && c.name.toLowerCase().includes(q))
      .slice(0, 8)
      .map(c => ({
        type:       'own' as const,
        cityId:     String(c.cityId),
        cityName:   c.name,
        playerName: 'Própria',
        islandId:   String(c.islandId ?? ''),
        islandX:    c.x,
        islandY:    c.y,
      }))
  }
  // The world scan only covers islands within its radius, so it is NOT the full list of
  // known targets: farm targets and spied cities further out (e.g. target A once the radius
  // dropped 10 → 5) vanished from this search. Merge all three, scan first (it carries the
  // player state), de-duplicated by city id.
  const fromScan: DispatchTarget[] = opts.scanPlayers.map(p => ({
    type:       'enemy' as const,
    cityId:     String(p.cityId ?? ''),
    cityName:   p.cityName,
    playerName: p.playerName,
    islandId:   String(p.islandId ?? ''),
    islandX:    p.islandX,
    islandY:    p.islandY,
    state:      p.state,
  }))
  const fromFarm: DispatchTarget[] = opts.farmTargets.map(f => ({
    type:       'enemy' as const,
    cityId:     String(f.target_city_id),
    cityName:   f.target_city_name,
    playerName: f.target_player ?? '',
    islandId:   String(f.island_id ?? ''),
    islandX:    Number(f.island_x ?? 0),
    islandY:    Number(f.island_y ?? 0),
  }))
  const seen = new Set<string>()
  return [...fromScan, ...fromFarm, ...opts.spyTargets]
    .filter(r => {
      if (r.cityId) {
        if (seen.has(r.cityId)) return false
        seen.add(r.cityId)
      }
      return r.cityName?.toLowerCase().includes(q) || r.playerName?.toLowerCase().includes(q)
    })
    .slice(0, 10)
}

// Launch time (epoch seconds) for the chosen schedule. 'arrive' works backwards from the
// desired arrival; 'at'/'arrive' roll to tomorrow when the time has already passed today.
export function computeDispatchAfter(
  scheduleType: ScheduleType, delayMinutes: number, atTime: string, travel: number | null,
): number {
  const base = Math.floor(Date.now() / 1000)
  if (scheduleType === 'delay') return base + delayMinutes * 60
  if (scheduleType === 'at' && atTime) {
    const [h, m] = atTime.split(':').map(Number)
    const d = new Date()
    d.setHours(h, m, 0, 0)
    if (d.getTime() / 1000 <= base) d.setDate(d.getDate() + 1)
    return Math.floor(d.getTime() / 1000)
  }
  if (scheduleType === 'arrive' && atTime) {
    // Work backwards: launch = desired arrival − travel time
    const [h, m] = atTime.split(':').map(Number)
    const d = new Date()
    d.setHours(h, m, 0, 0)
    let arrival = Math.floor(d.getTime() / 1000)
    const tv = travel ?? 0
    while (arrival - tv <= base) arrival += 86400
    return arrival - tv
  }
  return base + 10
}
