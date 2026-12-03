// Data for the dispatch panel: own cities, units, ships, the attack queue and every known
// destination (world scan, farm, spied cities), kept fresh while the page is open.
import { useState, useEffect, useCallback } from 'react'
import { useLiveRefresh } from '../../hooks/useLiveRefresh'
import { useFarmTargets } from '../../hooks/useFarmTargets'
import type { OwnCity, WorldScanPlayer } from '../../types'
import type { MilitaryData } from './shared'
import type { DispatchTarget, PendingAttack } from './dispatchModel'

interface TravelCalibration { troop?: { ratio: number }; fleet?: { ratio: number } }

export function useDispatchData() {
  const [ownCities,      setOwnCities]      = useState<OwnCity[]>([])
  const [military,       setMilitary]       = useState<MilitaryData | null>(null)
  const [scanPlayers,    setScanPlayers]    = useState<WorldScanPlayer[]>([])
  const [pending,        setPending]        = useState<PendingAttack[]>([])
  const [availableShips, setAvailableShips] = useState<number | null>(null)
  const [spyTargets,     setSpyTargets]     = useState<DispatchTarget[]>([])
  const [totalShips,     setTotalShips]     = useState<number | null>(null)
  const [shipCapacity,   setShipCapacity]   = useState<number | null>(null)
  const [raidCap,        setRaidCap]        = useState<number | null>(null)
  const [lootByCity,     setLootByCity]     = useState<Record<string, number>>({})
  // P6.7: correct the fixed travel model with the real/estimated ratio observed by the farm
  const [calib,          setCalib]          = useState<TravelCalibration>({})
  const { farmTargets, reload: reloadFarm } = useFarmTargets()

  // What the bot changes while the page is open (P13.40): the attack queue, ships, units and spy
  // reports. These never refreshed — a pending attack stayed "dispatching". The farm list
  // refreshes itself (useFarmTargets).
  const loadLive = useCallback(() => {
    fetch('/api/military').then(r => r.json()).then(setMilitary).catch(() => {})

    fetch('/api/espionage/attack-queue').then(r => r.json()).then((data: any) => {
      setPending(data?.pending ?? [])
    }).catch(() => {})

    fetch('/api/data').then(r => r.json()).then((data: any) => {
      setAvailableShips(data?.statusSummary?.ships?.available ?? null)
      setTotalShips(data?.statusSummary?.ships?.total ?? null)
      setShipCapacity(data?.statusSummary?.shipCapacity ?? null)
    }).catch(() => {})

    // Known warehouse loot per target city, from the latest DONE spy report (F3)
    fetch('/api/espionage/missions').then(r => r.json()).then((d: any) => {
      const map: Record<string, { ts: number; loot: number }> = {}
      // Every city we have ever sent spies to is a known target, even when it sits outside
      // the world-scan radius — keep them searchable as destinations.
      const spied: Record<string, DispatchTarget> = {}
      for (const m of d?.missions ?? []) {
        // islandId is required by /api/dispatch/combat — skip reports that lack it.
        if (m.targetCityId && m.targetCityName && m.islandId) {
          spied[String(m.targetCityId)] = {
            type:       'enemy',
            cityId:     String(m.targetCityId),
            cityName:   m.targetCityName,
            playerName: m.targetPlayerName ?? '',
            islandId:   String(m.islandId ?? ''),
            islandX:    Number(m.islandX ?? 0),
            islandY:    Number(m.islandY ?? 0),
          }
        }
        if (m.state !== 'DONE' || !m.targetCityId || !m.result?.resources) continue
        const loot = Object.values(m.result.resources as Record<string, number>).reduce((a, b) => a + b, 0)
        const ts = m.result.reportedAt ?? m.executedAt ?? 0
        const cur = map[String(m.targetCityId)]
        if (!cur || ts >= cur.ts) map[String(m.targetCityId)] = { ts, loot }
      }
      setLootByCity(Object.fromEntries(Object.entries(map).map(([k, v]) => [k, v.loot])))
      setSpyTargets(Object.values(spied))
    }).catch(() => {})
  }, [])

  const reload = useCallback(() => {
    fetch('/api/own-cities').then(r => r.json()).then((data: OwnCity[]) => {
      if (Array.isArray(data)) setOwnCities(data)
    }).catch(() => {})

    fetch('/api/world-scan').then(r => r.json()).then((data: any) => {
      setScanPlayers(data?.players ?? [])
    }).catch(() => {})

    // what one wave can carry home, whatever the fleet size (learned from real returns)
    fetch('/api/farm/army').then(r => r.json()).then((d: any) => setRaidCap(d?.lootCapInUse ?? null)).catch(() => {})

    reloadFarm()
    loadLive()
  }, [loadLive, reloadFarm])

  useEffect(() => { reload() }, [reload])
  useEffect(() => {
    fetch('/api/travel-calibration').then(r => r.json()).then(setCalib).catch(() => {})
  }, [])
  useLiveRefresh(loadLive, ['db', 'empire', 'military'], { minGapMs: 10000 })

  return {
    ownCities, military, scanPlayers, pending, farmTargets, spyTargets, lootByCity,
    availableShips, totalShips, shipCapacity, raidCap, calib, reload,
  }
}
