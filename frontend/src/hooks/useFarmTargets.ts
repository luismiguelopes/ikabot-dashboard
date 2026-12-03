// Farm targets shared by the targets tab and the dispatch panel: the list from /api/farm, kept
// fresh from the bot's SQLite writes, and the call that adds a city to the farm.
import { useState, useEffect, useCallback } from 'react'
import { apiAction } from '../api'
import { useLiveRefresh } from './useLiveRefresh'
import type { FarmTarget } from '../types/farm'

export interface FarmCandidate {
  cityId:     string | number
  cityName:   string
  playerName: string
  islandId?:  string | number
  islandX:    number
  islandY:    number
}

export function useFarmTargets() {
  const [farmTargets, setFarmTargets] = useState<FarmTarget[]>([])
  const reload = useCallback(() => fetch('/api/farm').then(r => r.json())
    .then((d: FarmTarget[]) => { if (Array.isArray(d)) setFarmTargets(d) })
    .catch(() => {}), [])  // background poll — stays silent on failure
  useEffect(() => { reload() }, [reload])
  useLiveRefresh(reload, ['db'], { minGapMs: 10000 })
  return { farmTargets, reload }
}

// Only a 2xx counts as added; the server's reason for a refusal goes to a toast (P13.37).
export function addFarmTarget(c: FarmCandidate, mode?: 'farm' | 'loop') {
  return apiAction('/api/farm/add', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      targetCityId: c.cityId, targetCityName: c.cityName, targetPlayer: c.playerName,
      islandId: c.islandId, islandX: c.islandX, islandY: c.islandY,
      ...(mode ? { mode } : {}),
    }),
  })
}
