// Shared types for the world-scan pages, extracted from MundoPage (P6.10 split).
export interface CitySpyCounts { available: number | null; inDefense: number | null; inTraining: number | null; deployed: number | null }

export interface LootStat {
  from_player: string; from_city?: string; from_city_id?: string; raids: number; last_ts: number; total: number
  wood: number; wine: number; marble: number; crystal: number; sulfur: number
}

export interface SpyMissionResult { success: boolean; targetCityName: string | null; resources: Record<string, number> | null; troops?: Record<string, number> | null; reportedAt: number }
export interface SpyGarrisonResult { success?: boolean; targetCityName?: string | null; troops: Record<string, number> | null; reportedAt?: number; error?: string }
export interface SpyMission {
  originCityId: string | null; targetCityId: string; targetPlayerName: string; targetCityName: string
  islandX: number; islandY: number; numAgents: number
  state: 'TRAVELING' | 'WAITING_AT_CITY' | 'EXECUTING' | 'EXECUTING_WAREHOUSE' | 'WAITING_FOR_GARRISON' | 'EXECUTING_GARRISON' | 'DONE' | 'FAILED' | 'RECALLED'
  dispatchedAt: number; arrivedAt: number | null; executedAt: number | null
  garrisonExecuteAfter: number | null; garrisonExecutedAt: number | null
  missionType: string | null; result: SpyMissionResult | null; garrisonResult: SpyGarrisonResult | null; error?: string
  /** Set when the mission was cancelled because of the target itself: owner on vacation or active again. */
  failKind?: 'vacation' | 'active'
  // Decided by the backend (one source for "is there a fleet"): never classify units in the browser.
  garrisonOk?: boolean; enemyShips?: number | null; enemyCombatShips?: number | null; enemyTroops?: number | null
  /** Epoch of the oldest leg when warehouse + garrison + movements all succeeded; null/undefined otherwise. */
  fullSweepAt?: number | null
}
