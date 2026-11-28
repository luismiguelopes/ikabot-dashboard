import { useState, useEffect, useCallback } from 'react'
import { useLiveRefresh } from '../../hooks/useLiveRefresh'
import { useT, useLang } from '../../i18n'
import { fmt, fmtDuration, fmtArrival } from '../../utils'
import { useLiveClock } from '../../hooks/useLiveClock'
import { Card, CardHeader } from '../ui/Card'
import { askConfirm } from '../ui/Modal'
import { apiAction } from '../../api'
import type { OwnCity, WorldScanPlayer } from '../../types'
import { selectClass, btnClass, travelSecs } from './shared'
import type { MilitaryData, MilitaryUnit } from './shared'
import type { FarmTarget } from '../../types/farm'

interface DispatchTarget {
  type:       'own' | 'enemy'
  cityId:     string
  cityName:   string
  playerName: string
  islandId:   string
  islandX:    number
  islandY:    number
  state?:     string
}

interface PendingAttack {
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
}

// Mirrors ATTACK_DISPATCH_GRACE_SECS in app.py: for this long after its dispatch time the bot
// may be sending the attack, so it can no longer be cancelled (the backend refuses with 409).
const DISPATCH_GRACE_SECS = 5 * 60
const beingDispatched = (item: PendingAttack, now: number) =>
  !item.waitsForFleet && now >= item.dispatchAfter && now - item.dispatchAfter < DISPATCH_GRACE_SECS


export function DispatchPanel() {
  const t    = useT()
  const lang = useLang()
  const now  = useLiveClock()

  // Data
  const [ownCities,      setOwnCities]      = useState<OwnCity[]>([])
  const [military,       setMilitary]       = useState<MilitaryData | null>(null)
  const [scanPlayers,    setScanPlayers]    = useState<WorldScanPlayer[]>([])
  const [pending,        setPending]        = useState<PendingAttack[]>([])
  const [availableShips, setAvailableShips] = useState<number | null>(null)
  const [farmTargets,    setFarmTargets]    = useState<FarmTarget[]>([])
  const [spyTargets,     setSpyTargets]     = useState<DispatchTarget[]>([])
  const [totalShips,     setTotalShips]     = useState<number | null>(null)
  const [shipCapacity,   setShipCapacity]   = useState<number | null>(null)
  const [raidCap,        setRaidCap]        = useState<number | null>(null)
  const [lootByCity,     setLootByCity]     = useState<Record<string, number>>({})

  // Form state
  const [originCityName, setOriginCityName] = useState('')
  const [missionType,    setMissionType]    = useState<'army' | 'fleet'>('army')
  const [unitQty,        setUnitQty]        = useState<Record<string, number>>({})
  const [targetMode,     setTargetMode]     = useState<'own' | 'enemy'>('enemy')
  const [targetSearch,   setTargetSearch]   = useState('')
  const [target,         setTarget]         = useState<DispatchTarget | null>(null)
  const [scheduleType,   setScheduleType]   = useState<'now' | 'delay' | 'at' | 'arrive'>('now')
  const [delayMinutes,   setDelayMinutes]   = useState(30)
  const [atTime,         setAtTime]         = useState('')
  const [transporters,   setTransporters]   = useState(0)
  const [submitting,     setSubmitting]     = useState(false)
  const [feedback,       setFeedback]       = useState<{ ok: boolean; msg: string } | null>(null)

  // ── Fetch data ──────────────────────────────────────────────────────────────

  // What the bot changes while the page is open (P13.40): the attack queue, the farm, ships,
  // units and spy reports. These never refreshed — a pending attack stayed "dispatching".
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

    fetch('/api/farm').then(r => r.json()).then((data: any) => {
      if (Array.isArray(data)) setFarmTargets(data)
    }).catch(() => {})
  }, [])

  const loadAll = useCallback(() => {
    fetch('/api/own-cities').then(r => r.json()).then((data: OwnCity[]) => {
      if (!Array.isArray(data)) return
      setOwnCities(data)
      if (data.length > 0 && !originCityName) setOriginCityName(data[0].name)
    }).catch(() => {})

    fetch('/api/world-scan').then(r => r.json()).then((data: any) => {
      setScanPlayers(data?.players ?? [])
    }).catch(() => {})

    // what one wave can carry home, whatever the fleet size (learned from real returns)
    fetch('/api/farm/army').then(r => r.json()).then((d: any) => setRaidCap(d?.lootCapInUse ?? null)).catch(() => {})

    loadLive()
  }, [originCityName, loadLive])

  useEffect(() => { loadAll() }, [])
  useLiveRefresh(loadLive, ['db', 'empire', 'military'], { minGapMs: 10000 })

  // ── Derived: units for selected city + mission type ─────────────────────────

  const cityMilitary = military?.byCityName?.[originCityName]
  const unitPool: Record<string, MilitaryUnit> =
    missionType === 'fleet'
      ? (cityMilitary?.fleet ?? {})
      : (cityMilitary?.troops ?? {})

  const availableUnits = Object.entries(unitPool).filter(([, u]) => u.amount > 0)

  // Reset unit quantities and transporters when city or mission type changes
  useEffect(() => { setUnitQty({}); setTransporters(0) }, [originCityName, missionType])

  // ── Derived: origin city metadata ──────────────────────────────────────────

  const originCity = ownCities.find(c => c.name === originCityName)

  // ── Filtered search results ─────────────────────────────────────────────────

  const searchResults: DispatchTarget[] = (() => {
    const q = targetSearch.trim().toLowerCase()
    if (!q || q.length < 2) return []
    if (targetMode === 'own') {
      return ownCities
        .filter(c => c.name !== originCityName && c.name.toLowerCase().includes(q))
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
    const fromScan: DispatchTarget[] = scanPlayers.map(p => ({
      type:       'enemy' as const,
      cityId:     String(p.cityId ?? ''),
      cityName:   p.cityName,
      playerName: p.playerName,
      islandId:   String(p.islandId ?? ''),
      islandX:    p.islandX,
      islandY:    p.islandY,
      state:      p.state,
    }))
    const fromFarm: DispatchTarget[] = farmTargets.map(f => ({
      type:       'enemy' as const,
      cityId:     String(f.target_city_id),
      cityName:   f.target_city_name,
      playerName: f.target_player ?? '',
      islandId:   String(f.island_id ?? ''),
      islandX:    Number(f.island_x ?? 0),
      islandY:    Number(f.island_y ?? 0),
    }))
    const seen = new Set<string>()
    return [...fromScan, ...fromFarm, ...spyTargets]
      .filter(r => {
        if (r.cityId) {
          if (seen.has(r.cityId)) return false
          seen.add(r.cityId)
        }
        return r.cityName?.toLowerCase().includes(q) || r.playerName?.toLowerCase().includes(q)
      })
      .slice(0, 10)
  })()

  // ── Derived: travel time + arrival estimate (F2) ───────────────────────────

  // P6.7: correct the fixed model with the real/estimated ratio observed by the farm
  const [calib, setCalib] = useState<{ troop?: { ratio: number }; fleet?: { ratio: number } }>({})
  useEffect(() => {
    fetch('/api/travel-calibration').then(r => r.json()).then(setCalib).catch(() => {})
  }, [])
  const calibRatio = missionType === 'army' ? (calib.troop?.ratio ?? 1) : (calib.fleet?.ratio ?? 1)

  const travel = originCity && target
    ? Math.round(travelSecs(originCity.x, originCity.y, target.islandX, target.islandY, missionType) * calibRatio)
    : null

  // ── Schedule helpers ────────────────────────────────────────────────────────

  function computeDispatchAfter(): number {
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

  const previewDispatchAt = computeDispatchAfter()
  const previewArrivalAt  = travel !== null ? previewDispatchAt + travel : null

  // ── Submit ──────────────────────────────────────────────────────────────────

  async function handleSubmit() {
    if (!originCity || !target) return
    const units = Object.fromEntries(
      Object.entries(unitQty).filter(([, v]) => v > 0)
    )
    if (Object.keys(units).length === 0) {
      setFeedback({ ok: false, msg: 'Selecciona pelo menos uma unidade.' })
      return
    }
    if ((scheduleType === 'at' || scheduleType === 'arrive') && !atTime) {   // empty time meant "now"
      setFeedback({ ok: false, msg: t('schedule_time_missing') })
      return
    }
    if (target.type === 'own' && !target.islandId) {
      setFeedback({ ok: false, msg: 'Cidade própria ainda sem islandId — força uma actualização do império (Home → Atualizar) e tenta de novo.' })
      return
    }

    setSubmitting(true)
    setFeedback(null)

    try {
      const res = await fetch('/api/dispatch/combat', {
        method:  'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          originCityId:     String(originCity.cityId),
          originCityName:   originCity.name,
          targetCityId:     target.cityId,
          targetCityName:   target.cityName,
          targetPlayerName: target.playerName,
          islandId:         target.islandId,
          islandX:          target.islandX,
          islandY:          target.islandY,
          missionType,
          targetType:       target.type,
          units,
          transporters:     missionType === 'army' ? transporters : 0,
          // 'arrive' is a client-side mode: the launch time is pre-computed, so the
          // backend sees a plain 'at' schedule
          scheduleType:     scheduleType === 'arrive' ? 'at' : scheduleType,
          delayMinutes,
          dispatchAfter:    computeDispatchAfter(),
        }),
      })
      const json = await res.json()
      if (!res.ok) throw new Error(json.error ?? 'Erro desconhecido')
      setFeedback({ ok: true, msg: `Agendado → ${target.cityName} (${target.playerName})` })
      setUnitQty({})
      setTarget(null)
      setTargetSearch('')
      loadAll()
    } catch (e: any) {
      setFeedback({ ok: false, msg: e.message })
    } finally {
      setSubmitting(false)
    }
  }

  // ── Cancel pending ──────────────────────────────────────────────────────────

  async function handleCancel(item: PendingAttack) {
    const coupled = pending.some(p => p.waitsForFleet === item.id)
    const ok = await askConfirm({
      title: t('dispatch_cancel_confirm', { target: `${item.targetCityName} · ${item.targetPlayerName}` }),
      body: coupled ? t('dispatch_cancel_coupled') : undefined,
      confirmLabel: t('dispatch_cancel_yes'),
      cancelLabel: t('dispatch_cancel_keep'),
    })
    if (!ok) return
    await apiAction('/api/espionage/attack-queue/cancel', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ id: item.id }),
    })
    loadAll()
  }

  // ── Farm (F4) ────────────────────────────────────────────────────────────────

  async function handleAddFarm() {
    if (!target || target.type !== 'enemy') return
    const res = await apiAction('/api/farm/add', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        targetCityId:   target.cityId,
        targetCityName: target.cityName,
        targetPlayer:   target.playerName,
        islandId:       target.islandId,
        islandX:        target.islandX,
        islandY:        target.islandY,
      }),
    })
    // only a 2xx says "added" (the server's reason goes to a toast) — a refusal used to be reported as success (P13.37)
    setFeedback(res
      ? { ok: true, msg: `${t('farm_add')}: ${target.cityName}` }
      : { ok: false, msg: `${t('farm_add_failed')}: ${target.cityName}` })
    loadAll()
  }

  const farmIds = new Set(farmTargets.map(f => f.target_city_id))

  // ── Render ──────────────────────────────────────────────────────────────────

  return (
    <div>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 mb-4">

        {/* ── Left panel: assets ─────────────────────────────────────────── */}
        <Card>
          <CardHeader icon="fa-shield-halved" title={t('dispatch_assets')} />
          <div className="p-4 space-y-4">

            {/* Origin city */}
            <div>
              <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
                {t('dispatch_origin')}
              </label>
              <select
                className={selectClass()}
                value={originCityName}
                onChange={e => setOriginCityName(e.target.value)}
              >
                {ownCities.map(c => (
                  <option key={c.cityId} value={c.name}>{c.name}</option>
                ))}
              </select>
            </div>

            {/* Mission type */}
            <div>
              <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
                {t('dispatch_mission')}
              </label>
              <div className="flex gap-2">
                {(['army', 'fleet'] as const).map(mt => (
                  <button
                    key={mt}
                    onClick={() => setMissionType(mt)}
                    className={`flex-1 py-2 rounded-lg text-sm font-medium border transition-colors ${
                      missionType === mt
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
              <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
                {t('dispatch_units')}
              </label>
              {availableUnits.length === 0 ? (
                <p className="text-slate-400 text-sm italic">
                  {military ? t('dispatch_no_units') : t('loading')}
                </p>
              ) : (
                <div className="space-y-2">
                  {availableUnits.map(([uid, unit]) => (
                    <div key={uid} className="flex items-center gap-3">
                      <span className="flex-1 text-sm text-slate-700">{unit.name}</span>
                      <span className="text-xs text-slate-400 w-16 text-right">
                        {t('attack_available')}: {fmt(unit.amount)}
                      </span>
                      <input
                        type="number"
                        min={0}
                        max={unit.amount}
                        value={unitQty[uid] ?? 0}
                        onChange={e => setUnitQty(prev => ({ ...prev, [uid]: Math.min(unit.amount, Math.max(0, Number(e.target.value))) }))}
                        className="w-24 border border-slate-200 rounded-lg px-2 py-1 text-sm text-right focus:outline-none focus:ring-2 focus:ring-indigo-400"
                      />
                      <button
                        className="text-xs text-indigo-500 hover:text-indigo-700 font-medium"
                        onClick={() => setUnitQty(prev => ({ ...prev, [uid]: unit.amount }))}
                      >
                        Max
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Transport ships — only for pillage */}
            {missionType === 'army' && (
              <div>
                <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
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
                    onChange={e => setTransporters(Math.max(0, Math.min(totalShips ?? Infinity, Number(e.target.value))))}
                    className="w-24 border border-slate-200 rounded-lg px-2 py-1 text-sm text-right focus:outline-none focus:ring-2 focus:ring-indigo-400"
                  />
                  {(totalShips ?? availableShips) !== null && (
                    <button
                      className="text-xs text-indigo-500 hover:text-indigo-700 font-medium"
                      onClick={() => setTransporters((totalShips ?? availableShips)!)}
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
                {/* F3: capacity vs the target's known warehouse loot */}
                {(() => {
                  if (!target || target.type !== 'enemy' || !shipCapacity) return null
                  const seen = lootByCity[target.cityId] ?? 0
                  if (seen <= 0) return null
                  // One wave never brings more than the per-raid ceiling (~207k), however full
                  // the warehouse: sizing the ships to the whole warehouse asked for thousands.
                  const loot = raidCap ? Math.min(seen, raidCap) : seen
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
                          onClick={() => setTransporters(Math.min(totalShips ?? needed, needed))}
                        >
                          {t('dispatch_cap_fill')}
                        </button>
                      )}
                    </div>
                  )
                })()}
              </div>
            )}
          </div>
        </Card>

        {/* ── Right panel: target + schedule ────────────────────────────── */}
        <Card>
          <CardHeader icon="fa-location-dot" title={t('dispatch_target_schedule')} />
          <div className="p-4 space-y-4">

            {/* Target mode */}
            <div>
              <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
                {t('dispatch_dest_type')}
              </label>
              <div className="flex gap-2">
                {(['enemy', 'own'] as const).map(mode => (
                  <button
                    key={mode}
                    onClick={() => { setTargetMode(mode); setTargetSearch(''); setTarget(null) }}
                    className={`flex-1 py-2 rounded-lg text-sm font-medium border transition-colors ${
                      targetMode === mode
                        ? 'bg-indigo-600 text-white border-indigo-600'
                        : 'bg-white text-slate-600 border-slate-200 hover:border-indigo-300'
                    }`}
                  >
                    <i className={`fa-solid ${mode === 'enemy' ? 'fa-skull' : 'fa-city'} mr-1.5`} />
                    {t(mode === 'enemy' ? 'dispatch_dest_enemy' : 'dispatch_dest_own')}
                  </button>
                ))}
              </div>
            </div>

            {/* Search */}
            <div className="relative">
              <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
                {t('dispatch_search')}
              </label>
              {target ? (
                <div>
                  <div className={`flex items-center gap-2 border rounded-lg px-3 py-2 ${target.state === 'inactive' ? 'border-yellow-300 bg-yellow-50' : 'border-indigo-300 bg-indigo-50'}`}>
                    <div className="flex-1">
                      <div className={`text-sm font-semibold ${target.state === 'inactive' ? 'text-yellow-800' : 'text-indigo-800'}`}>{target.cityName}</div>
                      <div className={`text-xs ${target.state === 'inactive' ? 'text-yellow-600' : 'text-indigo-500'}`}>{target.playerName} · ({target.islandX}:{target.islandY})</div>
                    </div>
                    {target.type === 'enemy' && target.cityId && !farmIds.has(target.cityId) && (
                      <button
                        onClick={handleAddFarm}
                        title={t('farm_add')}
                        className="text-xs text-amber-600 hover:text-amber-700 font-medium whitespace-nowrap"
                      >
                        <i className="fa-solid fa-seedling mr-1" />{t('farm_add')}
                      </button>
                    )}
                    <button onClick={() => { setTarget(null); setTargetSearch('') }} className="text-slate-400 hover:text-red-500">
                      <i className="fa-solid fa-xmark" />
                    </button>
                  </div>
                  {target.state === 'inactive' && (
                    <div className="mt-1.5 flex items-center gap-1.5 text-xs text-yellow-700 bg-yellow-50 border border-yellow-200 rounded-lg px-2 py-1.5">
                      <i className="fa-solid fa-circle-info" />
                      Jogador inactivo — atacável; confirma que ainda tem recursos antes de enviar
                    </div>
                  )}
                </div>
              ) : (
                <>
                  <input
                    type="text"
                    placeholder={t(targetMode === 'enemy' ? 'dispatch_search_enemy_ph' : 'dispatch_search_own_ph')}
                    value={targetSearch}
                    onChange={e => setTargetSearch(e.target.value)}
                    className="w-full border border-slate-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400"
                  />
                  {searchResults.length > 0 && (
                    <div className="absolute z-10 w-full mt-1 bg-white border border-slate-200 rounded-lg shadow-lg max-h-48 overflow-y-auto">
                      {searchResults.map((r, i) => (
                        <button
                          key={i}
                          className="w-full text-left px-3 py-2 text-sm hover:bg-indigo-50 border-b border-slate-100 last:border-0"
                          onClick={() => { setTarget(r); setTargetSearch('') }}
                        >
                          <span className="font-medium text-slate-800">{r.cityName}</span>
                          <span className="text-slate-400 ml-2 text-xs">{r.playerName} · ({r.islandX}:{r.islandY})</span>
                        </button>
                      ))}
                    </div>
                  )}
                </>
              )}
            </div>

            {/* Schedule */}
            <div>
              <label className="block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1">
                {t('dispatch_schedule')}
              </label>
              <div className="flex gap-2 mb-2">
                {(['now', 'delay', 'at', 'arrive'] as const).map(st => (
                  <button
                    key={st}
                    onClick={() => setScheduleType(st)}
                    className={`flex-1 py-1.5 rounded-lg text-xs font-medium border transition-colors ${
                      scheduleType === st
                        ? 'bg-indigo-600 text-white border-indigo-600'
                        : 'bg-white text-slate-600 border-slate-200 hover:border-indigo-300'
                    }`}
                  >
                    {t(st === 'now' ? 'dispatch_sched_now'
                       : st === 'delay' ? 'dispatch_sched_delay'
                       : st === 'at' ? 'dispatch_sched_at'
                       : 'dispatch_sched_arrive')}
                  </button>
                ))}
              </div>
              {scheduleType === 'delay' && (
                <div className="flex items-center gap-2">
                  <input
                    type="number"
                    min={1}
                    max={480}
                    value={delayMinutes}
                    onChange={e => setDelayMinutes(Math.max(1, Number(e.target.value)))}
                    className="w-24 border border-slate-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400"
                  />
                  <span className="text-sm text-slate-500">{t('dispatch_minutes')}</span>
                </div>
              )}
              {(scheduleType === 'at' || scheduleType === 'arrive') && (
                <input
                  type="time"
                  value={atTime}
                  onChange={e => setAtTime(e.target.value)}
                  className="border border-slate-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400"
                />
              )}
            </div>

            {/* ETA preview (F2) — travel model mirrors the bot's _calc_travel_secs */}
            {target && travel !== null && (
              <div className="rounded-lg bg-slate-50 border border-slate-200 px-3 py-2 text-xs text-slate-600 flex items-center gap-x-4 gap-y-1 flex-wrap">
                <span>
                  <i className="fa-solid fa-route mr-1 text-slate-400" />
                  {t('dispatch_travel')}: ~{fmtDuration(travel)}
                </span>
                {scheduleType === 'arrive' && (
                  <span>
                    <i className="fa-solid fa-paper-plane mr-1 text-slate-400" />
                    {t('dispatch_launch_at')} {fmtArrival(previewDispatchAt, lang)}
                  </span>
                )}
                {previewArrivalAt !== null && (
                  <span>
                    <i className="fa-solid fa-flag-checkered mr-1 text-slate-400" />
                    {t('dispatch_arrival')}: ~{fmtArrival(previewArrivalAt, lang)}
                  </span>
                )}
              </div>
            )}

            {/* Feedback */}
            {feedback && (
              <div className={`rounded-lg px-3 py-2 text-sm ${feedback.ok ? 'bg-emerald-50 text-emerald-700' : 'bg-red-50 text-red-600'}`}>
                <i className={`fa-solid ${feedback.ok ? 'fa-circle-check' : 'fa-circle-xmark'} mr-1.5`} />
                {feedback.msg}
              </div>
            )}

            {/* Submit */}
            <button
              className={btnClass('primary', 'w-full justify-center py-2.5')}
              onClick={handleSubmit}
              disabled={submitting || !target || !originCity}
            >
              {submitting
                ? <><i className="fa-solid fa-spinner fa-spin" /> {t('dispatch_sending')}</>
                : <><i className="fa-solid fa-paper-plane" /> {t('dispatch_send')}</>
              }
            </button>
          </div>
        </Card>
      </div>

      {/* ── Pending queue ─────────────────────────────────────────────────── */}
      {pending.length > 0 && (
        <Card>
          <CardHeader icon="fa-clock" title={`${t('dispatch_pending')} (${pending.length})`} />
          <div className="divide-y divide-slate-100">
            {pending.map(item => {
              const secsLeft  = Math.max(0, item.dispatchAfter - now)
              const dispatched = item.dispatchAfter <= now
              const busy = beingDispatched(item, now)
              return (
                <div key={item.id} className="px-5 py-3 flex items-center gap-4">
                  <div className="flex-1 min-w-0">
                    <div className="text-sm font-semibold text-slate-700">
                      <span className="text-indigo-600">{item.originCityName}</span>
                      <span className="mx-1.5 text-slate-400">→</span>
                      <span className="text-red-600">{item.targetCityName}</span>
                      <span className="text-slate-400 text-xs ml-1">({item.targetPlayerName})</span>
                    </div>
                    <div className="text-xs text-slate-400 mt-0.5 flex items-center gap-2">
                      <span>
                        <i className={`fa-solid ${item.missionType === 'fleet' ? 'fa-anchor' : 'fa-person-military-rifle'} mr-1`} />
                        {t(item.missionType === 'fleet' ? 'dispatch_naval' : 'dispatch_pillage')}
                      </span>
                      <span>·</span>
                      <span>{Object.entries(item.units).map(([, v]) => fmt(v)).join(' + ')} unidades</span>
                      {item.missionType !== 'fleet' && (item as any).transporters > 0 && (
                        <>
                          <span>·</span>
                          <span><i className="fa-solid fa-ship mr-1" />{fmt((item as any).transporters)} {t('dispatch_transporters')}</span>
                        </>
                      )}
                    </div>
                  </div>
                  <div className="text-right flex-shrink-0">
                    {dispatched ? (
                      <div className="text-xs text-emerald-600 font-semibold">
                        <i className="fa-solid fa-check mr-1" />{t('dispatch_dispatching')}
                      </div>
                    ) : (
                      <>
                        <div className="text-sm font-mono font-semibold text-slate-700">{fmtDuration(secsLeft)}</div>
                        <div className="text-xs text-slate-400">{fmtArrival(item.dispatchAfter, lang)}</div>
                      </>
                    )}
                  </div>
                  <button
                    onClick={() => handleCancel(item)}
                    disabled={busy}
                    className={`${btnClass('danger')} disabled:opacity-40 disabled:cursor-not-allowed`}
                    title={busy ? t('dispatch_cancel_busy') : t('cancel')}
                  >
                    <i className="fa-solid fa-xmark" />
                  </button>
                </div>
              )
            })}
          </div>
        </Card>
      )}
    </div>
  )
}
