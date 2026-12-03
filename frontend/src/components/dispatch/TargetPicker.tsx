// Destination of the dispatch panel: enemy/own toggle, the search box and the chosen city.
import { useT } from '../../i18n'
import type { DispatchTarget } from './dispatchModel'

const labelClass = 'block text-xs font-semibold text-slate-500 uppercase tracking-wide mb-1'

interface Props {
  mode:          'own' | 'enemy'
  onMode:        (mode: 'own' | 'enemy') => void
  search:        string
  onSearch:      (q: string) => void
  results:       DispatchTarget[]
  target:        DispatchTarget | null
  onTarget:      (target: DispatchTarget | null) => void
  inFarm:        boolean
  onAddFarm:     () => void
}

export function TargetPicker({ mode, onMode, search, onSearch, results, target, onTarget, inFarm, onAddFarm }: Props) {
  const t = useT()
  return (
    <>
      {/* Target mode */}
      <div>
        <label className={labelClass}>{t('dispatch_dest_type')}</label>
        <div className="flex gap-2">
          {(['enemy', 'own'] as const).map(m => (
            <button
              key={m}
              onClick={() => onMode(m)}
              className={`flex-1 py-2 rounded-lg text-sm font-medium border transition-colors ${
                mode === m
                  ? 'bg-indigo-600 text-white border-indigo-600'
                  : 'bg-white text-slate-600 border-slate-200 hover:border-indigo-300'
              }`}
            >
              <i className={`fa-solid ${m === 'enemy' ? 'fa-skull' : 'fa-city'} mr-1.5`} />
              {t(m === 'enemy' ? 'dispatch_dest_enemy' : 'dispatch_dest_own')}
            </button>
          ))}
        </div>
      </div>

      {/* Search */}
      <div className="relative">
        <label className={labelClass}>{t('dispatch_search')}</label>
        {target ? (
          <SelectedTarget target={target} inFarm={inFarm} onAddFarm={onAddFarm} onClear={() => { onTarget(null); onSearch('') }} />
        ) : (
          <>
            <input
              type="text"
              placeholder={t(mode === 'enemy' ? 'dispatch_search_enemy_ph' : 'dispatch_search_own_ph')}
              value={search}
              onChange={e => onSearch(e.target.value)}
              className="w-full border border-slate-200 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-400"
            />
            {results.length > 0 && (
              <div className="absolute z-10 w-full mt-1 bg-white border border-slate-200 rounded-lg shadow-lg max-h-48 overflow-y-auto">
                {results.map((r, i) => (
                  <button
                    key={i}
                    className="w-full text-left px-3 py-2 text-sm hover:bg-indigo-50 border-b border-slate-100 last:border-0"
                    onClick={() => { onTarget(r); onSearch('') }}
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
    </>
  )
}

function SelectedTarget({ target, inFarm, onAddFarm, onClear }: {
  target: DispatchTarget; inFarm: boolean; onAddFarm: () => void; onClear: () => void
}) {
  const t = useT()
  const inactive = target.state === 'inactive'
  return (
    <div>
      <div className={`flex items-center gap-2 border rounded-lg px-3 py-2 ${inactive ? 'border-yellow-300 bg-yellow-50' : 'border-indigo-300 bg-indigo-50'}`}>
        <div className="flex-1">
          <div className={`text-sm font-semibold ${inactive ? 'text-yellow-800' : 'text-indigo-800'}`}>{target.cityName}</div>
          <div className={`text-xs ${inactive ? 'text-yellow-600' : 'text-indigo-500'}`}>{target.playerName} · ({target.islandX}:{target.islandY})</div>
        </div>
        {target.type === 'enemy' && target.cityId && !inFarm && (
          <button
            onClick={onAddFarm}
            title={t('farm_add')}
            className="text-xs text-amber-600 hover:text-amber-700 font-medium whitespace-nowrap"
          >
            <i className="fa-solid fa-seedling mr-1" />{t('farm_add')}
          </button>
        )}
        <button onClick={onClear} className="text-slate-400 hover:text-red-500">
          <i className="fa-solid fa-xmark" />
        </button>
      </div>
      {inactive && (
        <div className="mt-1.5 flex items-center gap-1.5 text-xs text-yellow-700 bg-yellow-50 border border-yellow-200 rounded-lg px-2 py-1.5">
          <i className="fa-solid fa-circle-info" />
          Jogador inactivo — atacável; confirma que ainda tem recursos antes de enviar
        </div>
      )}
    </div>
  )
}
