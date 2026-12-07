// One farm target as /api/farm returns it: every column of the farm_targets table
// (db_manager.farm_list, `SELECT *`, `enabled` turned into a boolean) plus the fields the
// API adds (farm_add always writes the identity fields, never NULL). The only type for a farm target in the frontend — keep it in step with the API.
export interface FarmTarget {
  // Identity
  id:               number
  target_city_id:   string
  target_city_name: string
  target_player:    string
  island_id:        string
  island_x:         number
  island_y:         number

  // Per-target settings (editable inline, posted to /api/farm/update)
  enabled:          boolean
  mode:             string        // 'farm' | 'loop'
  interval_hours:   number
  min_loot:         number
  max_enemy_ships:  number
  respy_every:      number
  fleet_lead_min:   number
  disperse_min:     number
  note:             string

  // What the farm is doing and why (shown under the state pill)
  state:              string
  next_action:        string
  next_run_at:        number
  spy_dispatched_at:  number
  respy_launched_at:  number
  last_spy_at:        number
  swept_at:           number
  attack_return_at:   number
  last_attack_at:     number
  enemy_return_at:    number
  last_troop_journey: number  // round-trip basis for the loot/hour queue score
  last_transporters:  number
  last_enemy_ships:   number
  last_loot:          number
  is_fleet_target:    number
  clean_sweeps:       number
  scout_fail_count:   number
  scout_fail_rounds:  number
  force_fresh_spy:    number
  raids_since_spy:    number
  low_raids:          number
  total_raids:        number
  created_at:         number

  // Added by the API
  total_loot:      number          // what really came home (loot_log), not the stored column
  loot_returns:    number
  empty_returns:   number          // latest returns in a row that came home with nothing
  port_blocked_by: string | null   // foreign player whose fleet holds the port
  player_active_since: number | null  // paused: the owner is active again (comes back by itself)
  queue_pos?:      number          // order the bot works the targets in; enabled targets only
}
