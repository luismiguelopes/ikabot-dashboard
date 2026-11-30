import { useState, useEffect, useMemo } from 'react'
import { useT, useLang } from '../i18n'
import { fmt, fmtTs, fmtDuration, fmtForecast } from '../utils'
import { useLiveClock } from '../hooks/useLiveClock'
import { MATERIALS } from '../constants'
import { Card } from './ui/Card'
import { PageHeader } from './ui/PageHeader'
import { askConfirm } from './ui/Modal'
import { ConstructionTemplate } from './ConstructionTemplate'
import { apiAction, pollInterval, clearPoll } from '../api'
import type { ApiData, BuildingQueue, BuildingCostsData, Movement, QueueItem } from '../types'

// One stable fallback: a fresh {} on every render made every memo that depends on it recompute.
const NO_EMPIRE: ApiData['empireData'] = {}

interface BuildingInCity {
  name: string
  level: number
  isBusy: boolean
}

function QueueBudget({ queue, costsData, data }: { queue: BuildingQueue | null; costsData: BuildingCostsData | null; data: ApiData }) {
  const t    = useT()
  const lang = useLang() as 'pt' | 'en'
  const now  = useLiveClock()

  // In-transit own resources (forecast counts what is already on the way)
  const [inTransit, setInTransit] = useState<number[]>([0, 0, 0, 0, 0])
  useEffect(() => {
    fetch('/api/movements').then(r => r.json()).then((moves: Movement[]) => {
      const totals = [0, 0, 0, 0, 0]
      const idx: Record<string, number> = { Wood: 0, Wine: 1, Marble: 2, Crystal: 3, Sulfur: 4 }
      for (const m of moves || []) {
        if (!m.isOwn || m.direction !== '->') continue
        for (const r of m.resources || []) {
          const i = idx[r.resource]
          if (i === undefined) continue
          totals[i] += parseInt(String(r.amount).replace(/[.,\s ]/g, ''), 10) || 0
        }
      }
      setInTransit(totals)
    }).catch(() => {})
  }, [])

  const budget = useMemo(() => {
    if (!costsData) return null
    const total = [0, 0, 0, 0, 0]
    const empireData = data.empireData
    let itemCount = 0

    const inProg = queue?.inProgress || {}
    for (const [city, items] of Object.entries(queue?.queues || {})) {
      const cityBuildings = empireData[city] || {}
      const cityCosts = costsData.cities[city] || {}
      const cityInProg = inProg[city]
      for (const item of items) {
        const currentLevel = parseInt(String(cityBuildings[item.building] || '0')) || 0
        // If this exact building is already under construction, its first level cost is already
        // paid — start from the next level to avoid overcounting.
        const startLevel = (cityInProg?.building === item.building)
          ? cityInProg.fromLevel + 2
          : currentLevel + 1
        const bCosts = cityCosts[item.building]
        if (!bCosts) continue
        for (let lv = startLevel; lv <= item.targetLevel; lv++) {
          const c = bCosts.costs[String(lv)]
          if (!c) continue
          total[0] += c.wood   || 0
          total[1] += c.wine   || 0
          total[2] += c.marble || 0
          total[3] += c.glass  || 0
          total[4] += c.sulfur || 0
        }
        itemCount++
      }
    }

    // Available = current stock + resources already in transit between own cities
    const available = [...inTransit]
    Object.values(data.resourcesData).forEach(city => {
      available[0] += city.Wood    || 0
      available[1] += city.Wine    || 0
      available[2] += city.Marble  || 0
      available[3] += city.Crystal || 0
      available[4] += city.Sulfur  || 0
    })

    // Net accumulation rate per hour. Wine is special: population consumption eats
    // into the stock, so the rate that matters is production − consumption (can be ≤0).
    const production = [...data.statusSummary.resources.production]
    const effRate = [...production]
    effRate[1] = production[1] - (data.statusSummary.wine_consumption || 0)
    return { total, available, effRate, itemCount }
  }, [queue, costsData, data, inTransit])

  const totalQueued = Object.values(queue?.queues || {}).reduce((s, v) => s + v.length, 0)

  if (totalQueued === 0) return null

  if (!costsData) return (
    <div className="flex items-center gap-2 text-xs text-amber-600 bg-amber-50 border border-amber-200 rounded-lg px-4 py-2.5">
      <i className="fa-solid fa-circle-info shrink-0" />
      {t('budget_no_costs')}
    </div>
  )

  if (!budget) return null

  const nowSecs = now   // useLiveClock already returns seconds (dividing again gave 1970 dates)
  const activeResources = MATERIALS.map((m, i) => {
    const missing  = Math.max(0, budget.total[i] - budget.available[i])
    const rate     = budget.effRate[i]
    // null = never accumulates (rate ≤ 0 while still missing); 0 = already covered
    const etaSecs  = missing <= 0 ? 0 : rate > 0 ? (missing / rate) * 3600 : null
    return {
      ...m,
      needed:    budget.total[i],
      available: budget.available[i],
      inTransit: inTransit[i],
      missing,
      rate,
      etaSecs,
    }
  }).filter(r => r.needed > 0)

  // Overall = worst per-resource ETA; null if any needed resource never accumulates
  const overallEta = activeResources.reduce<number | null>((worst, r) => {
    if (worst === null || r.etaSecs === null) return r.etaSecs === null ? null : worst
    return Math.max(worst, r.etaSecs)
  }, 0)

  return (
    <Card>
      <div className="px-5 py-4">
        <div className="flex items-center justify-between mb-3">
          <p className="text-xs font-semibold text-slate-500 uppercase tracking-wide flex items-center gap-1.5">
            <i className="fa-solid fa-sack-dollar text-indigo-400" /> {t('budget_title')}
          </p>
          <span className="text-xs text-slate-400">{t('budget_total_items', { n: String(budget.itemCount) })}</span>
        </div>
        {activeResources.length === 0 ? (
          <p className="text-sm text-emerald-600 flex items-center gap-1.5">
            <i className="fa-solid fa-circle-check" /> {t('budget_ready')}
          </p>
        ) : (
          <div className="space-y-2">
            {activeResources.map(r => {
              const pct = Math.min(100, Math.round((r.available / r.needed) * 100))
              return (
                <div key={r.en} className="space-y-1">
                  <div className="flex items-center gap-2 text-xs">
                    <span className={`flex items-center gap-1 w-24 shrink-0 font-medium text-slate-600`}>
                      <i className={`fa-solid ${r.icon} ${r.color}`} /> {r[lang]}
                    </span>
                    <span className="text-slate-400 w-20 text-right font-mono">{fmt(r.available)}</span>
                    <span className="text-slate-300">/</span>
                    <span className="text-slate-600 font-mono w-20">{fmt(r.needed)}</span>
                    <span className={`ml-auto font-semibold font-mono w-24 text-right ${r.missing > 0 ? 'text-red-500' : 'text-emerald-600'}`}>
                      {r.missing > 0 ? `-${fmt(r.missing)}` : '✓'}
                    </span>
                  </div>
                  <div className="h-1.5 bg-slate-100 rounded-full overflow-hidden">
                    <div
                      className={`h-full rounded-full transition-all ${pct >= 100 ? 'bg-emerald-400' : pct >= 60 ? 'bg-yellow-400' : 'bg-red-400'}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                  {r.missing > 0 && (
                    <div className="text-[11px] text-slate-400 text-right">
                      {r.etaSecs === null
                        ? <span className="text-red-400"><i className="fa-solid fa-triangle-exclamation mr-1" />{t('budget_wine_shrinking')}</span>
                        : <>{t('budget_ready_at', { time: fmtForecast(nowSecs + r.etaSecs, lang) })} · {fmtDuration(r.etaSecs)}</>}
                      {r.inTransit > 0 && <span className="ml-1 text-indigo-400">({t('budget_in_transit', { n: fmt(r.inTransit) })})</span>}
                    </div>
                  )}
                </div>
              )
            })}
            {overallEta !== null && overallEta > 0 && (
              <p className="text-xs text-indigo-500 font-medium pt-1">
                <i className="fa-solid fa-hourglass-half mr-1" />
                {t('budget_all_ready_at', { time: fmtForecast(nowSecs + overallEta, lang) })} · {fmtDuration(overallEta)}
              </p>
            )}
            {overallEta === 0 && (
              <p className="text-xs text-emerald-600 font-medium pt-1">
                <i className="fa-solid fa-circle-check mr-1" /> {t('budget_ready')}
              </p>
            )}
          </div>
        )}
      </div>
    </Card>
  )
}

export function BuildingQueueTab({ data }: { data: ApiData | null }) {
  const t    = useT()
  const lang = useLang()
  const now  = useLiveClock()
  const [activeTab, setActiveTab]       = useState<'queue' | 'template'>('queue')
  const [queue, setQueue]               = useState<BuildingQueue | null>(null)
  const [selCity, setSelCity]           = useState('')
  const [targetLevels, setTargetLevels] = useState<Record<string, number>>({})
  const [costsData, setCostsData]       = useState<BuildingCostsData | null>(null)
  const [refreshMsg, setRefreshMsg]     = useState('')

  const fetchQueue = () =>
    fetch('/api/building-queue').then(r => r.json()).then(setQueue).catch(() => {})

  // The queue was read once, on opening the tab, while the bot keeps starting and removing
  // items: re-read it whenever the empire data refreshes and every 30s.
  useEffect(() => { fetchQueue() }, [data?.lastUpdatedTs])
  useEffect(() => {
    const id = pollInterval(fetchQueue, 30000)
    return () => clearPoll(id)
  }, [])

  useEffect(() => {
    fetch('/api/building-costs')
      .then(r => r.ok ? r.json() : null)
      .then((d: BuildingCostsData | null) => { if (d && !(d as any).error) setCostsData(d) })
      .catch(() => {})
  }, [])

  const handleForceRefresh = () => {
    setRefreshMsg('sending')
    fetch('/api/building-costs/refresh', { method: 'POST' })
      .then(r => r.json())
      .then(() => setRefreshMsg('ok'))
      .catch(() => setRefreshMsg('error'))
  }

  const handleForceQueue = () => {
    fetch('/api/building-queue/check', { method: 'POST' }).catch(() => {})
    setRefreshMsg('ok')
    setTimeout(() => setRefreshMsg(''), 3000)
  }

  const handleToggleEnabled = () => {
    const newEnabled = !(queue?.enabled ?? true)
    fetch('/api/building-queue/enabled', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: newEnabled }),
    }).then(fetchQueue)
  }

  const handleClearCity = async (city: string) => {
    if (!(await askConfirm(t('queue_clear_confirm', { city })))) return
    fetch('/api/building-queue/clear', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cityName: city }),
    }).then(fetchQueue)
  }

  const handleClearAll = async () => {
    if (!(await askConfirm(t('queue_clear_all_confirm')))) return
    fetch('/api/building-queue/clear', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }).then(fetchQueue)
  }


  const empireData = data?.empireData || NO_EMPIRE
  const cityNames  = useMemo(() => Object.keys(empireData).sort(), [empireData])

  useEffect(() => {
    if (!selCity && cityNames.length > 0) setSelCity(cityNames[0])
  }, [cityNames, selCity])

  const buildingsInCity = useMemo((): BuildingInCity[] => {
    if (!selCity || !empireData[selCity]) return []
    return Object.entries(empireData[selCity])
      .filter(([k, v]) => k !== '_constructionEnds' && v !== '')
      .map(([k, v]) => ({ name: k, level: parseInt(String(v)) || 0, isBusy: String(v).endsWith('+') }))
      .sort((a, b) => a.name.localeCompare(b.name))
  }, [selCity, empireData])

  // Only levels the user typed are stored; the default (current level + 1) is worked out from
  // the live level, so it stays valid after a building finishes an upgrade.
  useEffect(() => { setTargetLevels({}) }, [selCity])

  const queues          = queue?.queues          || {}
  const inProgress      = queue?.inProgress      || {}
  const transportErrors = queue?.transportErrors || {}

  const cityQueue      = queues[selCity] || []
  const cityInProgress = inProgress[selCity]
  const cityError      = transportErrors[selCity]
  const queuedSet      = new Set(cityQueue.map(i => i.building))

  const totalQueued = (city: string) =>
    (queues[city]?.length || 0) + (inProgress[city] ? 1 : 0)

  const handleAdd = (buildingName: string) => {
    const building    = buildingsInCity.find(b => b.name === buildingName)
    const targetLevel = targetLevels[buildingName] ?? (building ? building.level + 1 : 0)
    if (!selCity || !targetLevel) return
    fetch('/api/building-queue/add', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cityName: selCity, buildingName, targetLevel }),
    }).then(fetchQueue)
  }

  // Queue actions name the item by its id, not its position: the list on screen goes stale
  // when the bot starts a build and pops the head, and a bare index would then remove or
  // move a different building. A stale id gets a 409 → toast, and the list is refreshed.
  const handleRemove = (item: QueueItem, idx: number) => {
    apiAction('/api/building-queue/remove', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(item.id != null ? { cityName: selCity, id: item.id } : { cityName: selCity, index: idx }),
    }).then(fetchQueue)
  }

  const handleReorder = (item: QueueItem, fromIndex: number, delta: number) => {
    apiAction('/api/building-queue/reorder', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(item.id != null
        ? { cityName: selCity, id: item.id, delta }
        : { cityName: selCity, fromIndex, toIndex: fromIndex + delta }),
    }).then(fetchQueue)
  }

  if (!data) return (
    <div>
      <PageHeader icon="fa-list-check" title={t('queue_title')} />
      <p className="text-slate-500 text-sm mt-4">{t('queue_no_data')}</p>
    </div>
  )

  return (
    <div className="space-y-4">
      <PageHeader icon="fa-list-check" title={t('queue_title')} />

      {/* Status card */}
      <Card>
        <div className="px-5 py-4 flex flex-wrap items-center gap-4">
          <div className="flex-1 min-w-0 space-y-1">
            {data?.lastUpdated && (
              <p className="text-sm text-slate-600">
                <i className="fa-regular fa-clock mr-1.5 text-slate-400" />
                {t('queue_last_cycle', { ts: data.lastUpdated })}
              </p>
            )}
            <p className="text-xs text-slate-400">
              {costsData?.lastUpdated
                ? <><i className="fa-solid fa-cube mr-1" />{t('last_extraction', { ts: fmtTs(costsData.lastUpdated, lang) })}<span className="ml-2 text-slate-300">{t('updates_3d')}</span></>
                : <span className="italic">{t('costs_unavailable')}</span>
              }
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0 flex-wrap">
            {refreshMsg === 'sending' && <span className="text-xs text-slate-400">{t('sending_request')}</span>}
            {refreshMsg === 'ok'      && <span className="text-xs text-emerald-600 font-medium">{t('scheduled_ok')}</span>}
            {refreshMsg === 'error'   && <span className="text-xs text-red-500">{t('schedule_error')}</span>}
            <button
              onClick={handleToggleEnabled}
              title={(queue?.enabled ?? true) ? t('queue_toggle_disable') : t('queue_toggle_enable')}
              className={`flex items-center gap-1.5 px-3 py-2 text-sm font-medium rounded-lg border transition-colors ${
                (queue?.enabled ?? true)
                  ? 'bg-emerald-50 text-emerald-700 border-emerald-200 hover:bg-emerald-100'
                  : 'bg-orange-50 text-orange-700 border-orange-200 hover:bg-orange-100'
              }`}
            >
              <i className={`fa-solid ${(queue?.enabled ?? true) ? 'fa-play' : 'fa-pause'} text-xs`} />
              {(queue?.enabled ?? true) ? t('queue_enabled') : t('queue_disabled')}
            </button>
            <button
              onClick={handleClearAll}
              title={t('queue_clear_all')}
              className="flex items-center gap-1.5 px-3 py-2 bg-red-50 hover:bg-red-100 text-red-600 border border-red-200 text-sm font-medium rounded-lg transition-colors"
            >
              <i className="fa-solid fa-trash-can text-xs" />
              {t('queue_clear_all')}
            </button>
            <button
              onClick={handleForceQueue}
              className="flex items-center gap-2 px-3 py-2 bg-indigo-600 hover:bg-indigo-700 text-white text-sm font-medium rounded-lg transition-colors"
            >
              <i className="fa-solid fa-bolt" />
              {t('queue_force_check')}
            </button>
            <button
              onClick={handleForceRefresh}
              className="flex items-center gap-2 px-3 py-2 bg-slate-700 hover:bg-slate-600 text-white text-sm font-medium rounded-lg transition-colors"
            >
              <i className="fa-solid fa-rotate" />
              {t('force_update')}
            </button>
          </div>
        </div>
      </Card>

      {/* Sub-tab pills */}
      <div className="flex gap-2">
        {(['queue', 'template'] as const).map(key => (
          <button
            key={key}
            onClick={() => setActiveTab(key)}
            className={`flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-lg border transition-colors ${
              activeTab === key
                ? 'bg-indigo-600 text-white border-indigo-600 shadow'
                : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
            }`}
          >
            <i className={`fa-solid ${key === 'queue' ? 'fa-list-check' : 'fa-layer-group'}`} />
            {key === 'queue' ? t('queue_panel') : t('template_tab')}
          </button>
        ))}
      </div>

      {activeTab === 'template' && (
        <ConstructionTemplate data={data} queue={queue} costsData={costsData} onApplied={fetchQueue} />
      )}


      {activeTab === 'queue' && <>
      {/* Queue budget */}
      <QueueBudget queue={queue} costsData={costsData} data={data} />

      {/* City tab pills */}
      <div className="flex gap-2 flex-wrap">
        {cityNames.map(city => {
          const count    = totalQueued(city)
          const hasError = !!transportErrors[city]
          return (
            <div key={city} className="flex items-center gap-0.5">
              <button
                onClick={() => setSelCity(city)}
                className={`flex items-center gap-1.5 px-3 py-1.5 text-sm font-medium border-y border-l transition-colors ${count > 0 ? 'rounded-l-lg' : 'rounded-lg border-r'} ${
                  selCity === city
                    ? 'bg-indigo-600 text-white border-indigo-600 shadow'
                    : hasError
                      ? 'bg-white text-slate-600 border-orange-300 hover:bg-orange-50'
                      : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
                }`}
              >
                {hasError && <i className="fa-solid fa-triangle-exclamation text-orange-400 text-xs" />}
                {city}
                {count > 0 && (
                  <span className={`text-xs rounded-full px-1.5 py-0.5 font-semibold ${
                    selCity === city ? 'bg-white text-indigo-600' : 'bg-indigo-100 text-indigo-700'
                  }`}>{count}</span>
                )}
              </button>
              {count > 0 && (
                <button
                  onClick={() => handleClearCity(city)}
                  title={t('queue_clear_city')}
                  className={`px-1.5 py-1.5 rounded-r-lg border transition-colors ${
                    selCity === city
                      ? 'bg-indigo-700 hover:bg-red-600 text-white border-indigo-600'
                      : 'bg-white text-red-400 border-slate-200 hover:bg-red-50 hover:text-red-600 hover:border-red-200'
                  }`}
                >
                  <i className="fa-solid fa-xmark text-xs" />
                </button>
              )}
            </div>
          )
        })}
      </div>

      {selCity && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 items-start">

          {/* Buildings list */}
          <Card>
            <div className="px-5 py-4">
              <h3 className="font-semibold text-slate-700 mb-3 flex items-center gap-2">
                <i className="fa-solid fa-landmark text-indigo-400" />
                {t('queue_buildings_panel')}
              </h3>
              <div className="space-y-1.5">
                {buildingsInCity.map(b => {
                  const inQueue  = queuedSet.has(b.name) || cityInProgress?.building === b.name
                  const targetLv = targetLevels[b.name] ?? (b.level + 1)
                  const invalid  = !targetLv || targetLv <= b.level
                  return (
                    <div
                      key={b.name}
                      className={`flex items-center gap-3 px-3 py-2.5 rounded-lg transition-colors ${
                        inQueue
                          ? 'bg-indigo-50 border border-indigo-100'
                          : 'bg-slate-50 hover:bg-slate-100 border border-transparent'
                      }`}
                    >
                      <div className="flex-1 min-w-0">
                        <span className="font-medium text-slate-700 text-sm truncate">{b.name}</span>
                        {b.isBusy && <span className="ml-1.5 text-xs text-blue-500 font-semibold">↑</span>}
                      </div>
                      <span className="text-xs font-mono text-slate-400 shrink-0">lv {b.level}</span>
                      <span className="text-slate-300 shrink-0">→</span>
                      <input
                        type="number"
                        min={b.level + 1}
                        value={targetLv}
                        onChange={e => setTargetLevels(prev => ({ ...prev, [b.name]: parseInt(e.target.value) || b.level + 1 }))}
                        disabled={inQueue}
                        className="w-14 border border-slate-200 rounded px-2 py-1 text-sm text-center focus:outline-none focus:ring-1 focus:ring-indigo-400 disabled:opacity-40 disabled:cursor-default"
                      />
                      {inQueue ? (
                        <span className="shrink-0 w-8 h-8 flex items-center justify-center rounded-lg bg-indigo-100 text-indigo-500">
                          <i className="fa-solid fa-check text-xs" />
                        </span>
                      ) : (
                        <button
                          onClick={() => handleAdd(b.name)}
                          disabled={invalid}
                          title={t('queue_add_btn')}
                          className="shrink-0 w-8 h-8 flex items-center justify-center rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 disabled:opacity-30 transition-colors"
                        >
                          <i className="fa-solid fa-plus text-xs" />
                        </button>
                      )}
                    </div>
                  )
                })}
                {buildingsInCity.length === 0 && (
                  <p className="text-sm text-slate-400 py-2">{t('queue_no_data')}</p>
                )}
              </div>
            </div>
          </Card>

          {/* Queue panel */}
          <Card>
            <div className="px-5 py-4">
              <h3 className="font-semibold text-slate-700 mb-3 flex items-center gap-2">
                <i className="fa-solid fa-list-check text-indigo-400" />
                {t('queue_panel')}
                {cityQueue.length > 0 && (
                  <span className="ml-1 text-xs bg-indigo-100 text-indigo-700 rounded-full px-2 py-0.5 font-semibold">
                    {cityQueue.length}
                  </span>
                )}
              </h3>

              {cityError && (
                <div className="mb-3 flex items-start gap-2 px-3 py-2.5 rounded-lg bg-orange-50 border border-orange-200 text-orange-700 text-xs">
                  <i className="fa-solid fa-triangle-exclamation mt-0.5 shrink-0" />
                  <div>
                    <span className="font-semibold">{t('transport_error')}: </span>
                    {t('transport_error_detail', {
                      resource: cityError.resource,
                      origin:   cityError.origin,
                      ts:       new Date(cityError.failedAt * 1000).toLocaleTimeString(),
                    })}
                  </div>
                </div>
              )}

              {cityQueue.length === 0 && !cityInProgress ? (
                <div className="py-6 flex flex-col items-center gap-2 text-slate-400">
                  <i className="fa-solid fa-inbox text-2xl" />
                  <p className="text-sm">{t('queue_empty')}</p>
                </div>
              ) : (
                <div className="space-y-2">
                  {cityInProgress && (
                    <div className="flex items-center gap-3 px-3 py-3 rounded-lg bg-blue-50 border border-blue-200">
                      <span className="shrink-0 w-6 h-6 flex items-center justify-center rounded-full bg-blue-200 text-blue-700 text-xs font-bold">
                        <i className="fa-solid fa-hammer" />
                      </span>
                      <div className="flex-1 min-w-0">
                        <span className="font-semibold text-blue-800 text-sm">{cityInProgress.building}</span>
                        <span className="ml-2 text-xs text-blue-500">
                          {cityInProgress.fromLevel} → {cityInProgress.toLevel}
                        </span>
                      </div>
                      <span className="text-xs font-mono font-semibold text-blue-700 shrink-0">
                        {cityInProgress.eta
                          ? (cityInProgress.eta <= now ? t('home_constr_done') : fmtDuration(Math.max(0, cityInProgress.eta - now)))
                          : t('queue_status_building')}
                      </span>
                    </div>
                  )}

                  {cityQueue.map((item, idx) => {
                    const curLv = parseInt(String(empireData[selCity]?.[item.building] ?? '')) || 0
                    return (
                      <div
                        key={item.id ?? idx}
                        className="flex items-center gap-3 px-3 py-2.5 rounded-lg bg-slate-50 border border-slate-100 hover:bg-slate-100 transition-colors"
                      >
                        <span className="shrink-0 w-5 text-xs text-slate-400 text-right font-mono">{idx + 1}.</span>
                        <div className="flex-1 min-w-0">
                          <span className="font-medium text-slate-700 text-sm truncate">{item.building}</span>
                          <span className="ml-2 text-xs text-slate-400">
                            lv {curLv} → {item.targetLevel}
                          </span>
                        </div>
                        <div className="flex gap-0.5 shrink-0">
                          <button
                            onClick={() => handleReorder(item, idx, -1)}
                            disabled={idx === 0}
                            className="p-1 rounded text-slate-400 hover:text-slate-600 hover:bg-slate-200 disabled:opacity-20 transition-colors"
                          ><i className="fa-solid fa-chevron-up text-xs" /></button>
                          <button
                            onClick={() => handleReorder(item, idx, 1)}
                            disabled={idx === cityQueue.length - 1}
                            className="p-1 rounded text-slate-400 hover:text-slate-600 hover:bg-slate-200 disabled:opacity-20 transition-colors"
                          ><i className="fa-solid fa-chevron-down text-xs" /></button>
                          <button
                            onClick={() => handleRemove(item, idx)}
                            className="p-1 rounded text-red-400 hover:text-red-600 hover:bg-red-50 transition-colors"
                          ><i className="fa-solid fa-xmark text-xs" /></button>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          </Card>

        </div>
      )}
      </>}
    </div>
  )
}
