import { useState, useEffect } from 'react'
import { useT } from '../../i18n'
import { useLiveClock } from '../../hooks/useLiveClock'
import { addFarmTarget } from '../../hooks/useFarmTargets'
import { Card, CardHeader } from '../ui/Card'
import { askConfirm } from '../ui/Modal'
import { apiAction } from '../../api'
import { btnClass, travelSecs } from './shared'
import type { MilitaryUnit } from './shared'
import { computeDispatchAfter, searchTargets, type DispatchTarget, type PendingAttack, type ScheduleType } from './dispatchModel'
import { useDispatchData } from './useDispatchData'
import { AssetsCard } from './AssetsCard'
import { TargetPicker } from './TargetPicker'
import { ScheduleField, EtaPreview } from './ScheduleField'
import { PendingQueue } from './PendingQueue'

export function DispatchPanel() {
  const t    = useT()
  const now  = useLiveClock()
  const data = useDispatchData()
  const { ownCities, military, pending, farmTargets, calib, reload } = data

  // Form state
  const [originCityName, setOriginCityName] = useState('')
  const [missionType,    setMissionType]    = useState<'army' | 'fleet'>('army')
  const [unitQty,        setUnitQty]        = useState<Record<string, number>>({})
  const [targetMode,     setTargetMode]     = useState<'own' | 'enemy'>('enemy')
  const [targetSearch,   setTargetSearch]   = useState('')
  const [target,         setTarget]         = useState<DispatchTarget | null>(null)
  const [scheduleType,   setScheduleType]   = useState<ScheduleType>('now')
  const [delayMinutes,   setDelayMinutes]   = useState(30)
  const [atTime,         setAtTime]         = useState('')
  const [transporters,   setTransporters]   = useState(0)
  const [submitting,     setSubmitting]     = useState(false)
  const [feedback,       setFeedback]       = useState<{ ok: boolean; msg: string } | null>(null)

  // First own city is the default origin once the list arrives
  useEffect(() => {
    if (ownCities.length > 0) setOriginCityName(prev => prev || ownCities[0].name)
  }, [ownCities])

  // ── Derived: units for selected city + mission type ─────────────────────────

  const cityMilitary = military?.byCityName?.[originCityName]
  const unitPool: Record<string, MilitaryUnit> =
    missionType === 'fleet'
      ? (cityMilitary?.fleet ?? {})
      : (cityMilitary?.troops ?? {})

  const availableUnits = Object.entries(unitPool).filter(([, u]) => u.amount > 0)

  // Reset unit quantities and transporters when city or mission type changes
  useEffect(() => { setUnitQty({}); setTransporters(0) }, [originCityName, missionType])

  const originCity = ownCities.find(c => c.name === originCityName)

  const searchResults = searchTargets({
    query: targetSearch, mode: targetMode, ownCities, originCityName,
    scanPlayers: data.scanPlayers, farmTargets, spyTargets: data.spyTargets,
  })

  // ── Derived: travel time + arrival estimate (F2) ───────────────────────────

  const calibRatio = missionType === 'army' ? (calib.troop?.ratio ?? 1) : (calib.fleet?.ratio ?? 1)
  const travel = originCity && target
    ? Math.round(travelSecs(originCity.x, originCity.y, target.islandX, target.islandY, missionType) * calibRatio)
    : null
  const dispatchAfter = () => computeDispatchAfter(scheduleType, delayMinutes, atTime, travel)
  const previewDispatchAt = dispatchAfter()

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
          dispatchAfter:    dispatchAfter(),
        }),
      })
      const json = await res.json()
      if (!res.ok) throw new Error(json.error ?? 'Erro desconhecido')
      setFeedback({ ok: true, msg: `Agendado → ${target.cityName} (${target.playerName})` })
      setUnitQty({})
      setTarget(null)
      setTargetSearch('')
      reload()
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
    reload()
  }

  // ── Farm (F4) ────────────────────────────────────────────────────────────────

  async function handleAddFarm() {
    if (!target || target.type !== 'enemy') return
    const res = await addFarmTarget(target)
    // only a 2xx says "added" (the server's reason goes to a toast) — a refusal used to be reported as success (P13.37)
    setFeedback(res
      ? { ok: true, msg: `${t('farm_add')}: ${target.cityName}` }
      : { ok: false, msg: `${t('farm_add_failed')}: ${target.cityName}` })
    reload()
  }

  const farmIds = new Set(farmTargets.map(f => f.target_city_id))

  // ── Render ──────────────────────────────────────────────────────────────────

  return (
    <div>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 mb-4">

        <AssetsCard
          ownCities={ownCities}
          military={military}
          originCityName={originCityName}
          onOriginChange={setOriginCityName}
          missionType={missionType}
          onMissionType={setMissionType}
          availableUnits={availableUnits}
          unitQty={unitQty}
          onUnitQty={(uid, n) => setUnitQty(prev => ({ ...prev, [uid]: n }))}
          transporters={transporters}
          onTransporters={setTransporters}
          availableShips={data.availableShips}
          totalShips={data.totalShips}
          shipCapacity={data.shipCapacity}
          raidCap={data.raidCap}
          target={target}
          targetLoot={target ? (data.lootByCity[target.cityId] ?? 0) : 0}
        />

        {/* ── Right panel: target + schedule ────────────────────────────── */}
        <Card>
          <CardHeader icon="fa-location-dot" title={t('dispatch_target_schedule')} />
          <div className="p-4 space-y-4">

            <TargetPicker
              mode={targetMode}
              onMode={mode => { setTargetMode(mode); setTargetSearch(''); setTarget(null) }}
              search={targetSearch}
              onSearch={setTargetSearch}
              results={searchResults}
              target={target}
              onTarget={setTarget}
              inFarm={!!target && farmIds.has(target.cityId)}
              onAddFarm={handleAddFarm}
            />

            <ScheduleField
              scheduleType={scheduleType}
              onScheduleType={setScheduleType}
              delayMinutes={delayMinutes}
              onDelayMinutes={setDelayMinutes}
              atTime={atTime}
              onAtTime={setAtTime}
            />

            {target && travel !== null && (
              <EtaPreview travel={travel} scheduleType={scheduleType} dispatchAt={previewDispatchAt} />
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

      <PendingQueue pending={pending} now={now} onCancel={handleCancel} />
    </div>
  )
}
