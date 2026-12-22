"""
Wine market buyer (F10): buys wine from player offers to keep the empire stocked,
inside hard guards — price ceiling, gold floor, per-cycle spend cap — and a dry-run
that plans without spending. Roles stay split from the balancer (buy vs. distribute).
"""
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if "telegram_notifier" not in sys.modules:
    sys.modules["telegram_notifier"] = types.ModuleType("telegram_notifier")

import transport_manager as tm


def _offer(seller, city, amount, price):
    return {"jugadorAComprar": seller, "ciudadDestino": city, "amountAvailable": amount,
            "tipo": "wine", "precio": price, "destinationCityId": "9", "cityId": "1",
            "position": "0", "type": "1", "resource": "1"}


class _Session:
    """Answers the purchase POST with the game's feedback (10 = done by default)."""
    def __init__(self, answer):
        self.answer = answer

    def post(self, *a, **k):
        return self.answer


_OK = json.dumps([["provideFeedback", [{"type": 10, "text": "ok"}]]])


def _run(monkeypatch, tmp_path, resources, offers, settings, gold=1_000_000, ships=100,
         reserve_all=False, answer=_OK, gold_after=None, problem=None):
    import queue_processor as qp
    import farm_manager as fm
    import empire_utils
    import ikabot.helpers.naval as naval
    import ikabot.helpers.pedirInfo as pedir

    calls = []
    max_prices = []
    # Fake the market/buyResources modules: importing the real ones pulls `requests`
    # (via botComm), absent from the test venv. process_wine_buyer imports these at
    # call time, so injecting them into sys.modules is enough.
    market = types.ModuleType("ikabot.helpers.market")
    market.getCommercialCities = lambda s: [{"id": 1, "name": "C1", "pos": 0, "rango": 5}]
    golds = [gold]
    gold_reads = []
    def fake_gold(s, c):
        gold_reads.append(1)
        g = golds[0]
        if gold_after is not None:
            golds[0] = gold_after          # later reads see the post-purchase balance
        return (g, 0)
    market.getGold = fake_gold
    buyres = types.ModuleType("ikabot.function.buyResources")
    buyres.getOffers = lambda s, c: list(offers)
    def fake_buy(session, city, offer, amt, ships_av, cap, max_price=None):
        # Same contract as the stock buy() of ikabot 7.8: (price, None) or (None, why).
        calls.append((offer["precio"], amt))
        max_prices.append(max_price)
        if problem is not None:
            return None, problem
        session.post(params={})
        return offer["precio"], None
    buyres.buy = fake_buy
    monkeypatch.setitem(sys.modules, "ikabot.helpers.market", market)
    monkeypatch.setitem(sys.modules, "ikabot.function.buyResources", buyres)

    own = [{"name": n, "cityId": i + 1, "islandId": "9"} for i, n in enumerate(resources)]
    own_path = tmp_path / "own.json"
    own_path.write_text(json.dumps(own))
    monkeypatch.setattr(tm, "OWN_CITIES_PATH", str(own_path))
    monkeypatch.setattr(tm, "WINE_BUY_STATUS_PATH", str(tmp_path / "status.json"))

    st = {"enabled": True, "dryRun": False, "targetHours": 72, "refillBelowHours": 48,
          "criticalHours": 6, "maxPricePerUnit": 15, "goldFloor": 100000,
          "maxSpendPerCycle": 200000, "ignoreCityIds": []}
    st.update(settings or {})
    monkeypatch.setattr(tm, "get_wine_buy_settings", lambda: st)
    monkeypatch.setattr(empire_utils, "is_paused", lambda: False)
    monkeypatch.setattr(qp, "_load_resources_json", lambda: resources)
    monkeypatch.setattr(pedir, "getShipCapacity", lambda s: (500, 2500), raising=False)
    monkeypatch.setattr(naval, "getAvailableShips", lambda s: ships, raising=False)
    # reserve_all: the farm reserves every trade ship (returns 0 to logistics)
    monkeypatch.setattr(fm, "apply_ship_reserve",
                        lambda n, label, now=None: (0 if reserve_all else n))
    monkeypatch.setattr(tm, "_set_market_resource", lambda s, c, r: None)
    monkeypatch.setattr(tm.time, "sleep", lambda *a, **k: None)

    tm.process_wine_buyer(session=_Session(answer), in_active_hours=True)
    status = json.loads((tmp_path / "status.json").read_text())
    _run.max_prices, _run.gold_reads = max_prices, len(gold_reads)
    return calls, status


def _city(cons, stock):
    return {"Wine": stock, "wineConsumptionPerHour": cons, "wineProductionPerHour": 0,
            "wineRunsOutIn": -1 if cons == 0 else 1}


def test_dry_run_plans_but_buys_nothing(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}                 # needs 300*72 = 21600
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": True})
    assert calls == []                               # nothing actually bought
    assert status["dryRun"] is True
    assert status["bought"] == 21600                 # full deficit planned
    assert status["spent"] == 21600 * 8


def test_real_buy_within_budget(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}                 # deficit 21600
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False})
    assert len(calls) == 1 and calls[0] == (8, 21600)
    assert status["spent"] == 21600 * 8 and status["bought"] == 21600


def test_price_ceiling_blocks_expensive_offers(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("Seller", "A", 50000, 40)]      # 40 > ceiling 15
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False, "maxPricePerUnit": 15})
    assert calls == [] and status["bought"] == 0
    assert status["note"] == "no offers within the price cap"


def test_gold_floor_is_never_crossed(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}                 # deficit 21600 units
    offers = [_offer("Seller", "A", 50000, 8)]
    # gold just 40000 above the floor -> at most 40000/8 = 5000 units
    calls, status = _run(monkeypatch, tmp_path, resources, offers,
                         {"dryRun": False, "goldFloor": 100000}, gold=140000)
    assert status["spent"] <= 40000
    assert status["bought"] == 5000


def test_spend_cap_limits_the_cycle(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers,
                         {"dryRun": False, "maxSpendPerCycle": 16000})
    assert status["spent"] <= 16000
    assert status["bought"] == 2000                  # 16000 / 8


def test_no_deficit_is_a_noop(monkeypatch, tmp_path):
    resources = {"A": _city(300, 300 * 100)}         # far above 72h target
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False})
    assert calls == [] and status["bought"] == 0 and status["deficit"] == 0


def test_deadband_skips_city_above_low_water(monkeypatch, tmp_path):
    """Inside the deadband (stock >= refillBelowHours of consumption): buy nothing,
    even though the city is below the fill target — avoids constant tiny top-ups."""
    resources = {"A": _city(300, 300 * 50)}          # 50h; below target 72 but above refill 48
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers,
                         {"dryRun": False, "targetHours": 72, "refillBelowHours": 48})
    assert calls == [] and status["bought"] == 0 and status["deficit"] == 0


def test_deadband_refills_to_target_when_below_low_water(monkeypatch, tmp_path):
    """Once below the low-water mark, buy a full batch up to the target (not just back
    to the low-water mark)."""
    resources = {"A": _city(300, 300 * 40)}          # 40h < refill 48 -> buy up to 72h
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers,
                         {"dryRun": False, "targetHours": 72, "refillBelowHours": 48})
    assert status["bought"] == 300 * (72 - 40)       # 9600
    assert len(calls) == 1 and calls[0] == (8, 9600)


def test_noncritical_yields_ships_to_farm(monkeypatch, tmp_path):
    """Not critical (30h left, above criticalHours 6): with the farm holding every ship,
    the buyer yields and buys nothing this cycle."""
    resources = {"A": _city(300, 300 * 30)}          # 30h: below refill 48, above critical 6
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers,
                         {"dryRun": False}, reserve_all=True)
    assert calls == [] and status["bought"] == 0
    assert status["note"] == "no free ships"


def test_critical_bypasses_ship_reserve(monkeypatch, tmp_path):
    """Critical (3h left, below criticalHours 6): the buyer uses the reserved ships too."""
    resources = {"A": _city(300, 300 * 3)}           # 3h < critical 6 -> emergency
    offers = [_offer("Seller", "A", 50000, 8)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers,
                         {"dryRun": False}, reserve_all=True)
    assert status["critical"] is True
    assert status["bought"] == 300 * 72 - 300 * 3    # filled to target despite the reserve
    assert len(calls) == 1


# ── P13.21: a purchase only counts when the game confirms it ─────────────────────

def test_refused_purchase_is_not_counted(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("Seller", "A", 50000, 8)]
    refused = json.dumps([["provideFeedback", [{"type": 11, "text": "A oferta já não existe"}]]])
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False}, answer=refused)
    assert len(calls) == 1                           # it was attempted…
    assert status["bought"] == 0 and status["spent"] == 0 and status["buys"] == []
    assert status["failedBuys"] == 1 and "not confirmed" in status["note"]


def test_unreadable_answer_is_settled_by_the_gold(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}                 # deficit 21600 @8 = 172800 gold
    offers = [_offer("Seller", "A", 50000, 8)]
    # gold went down by the cost → it happened
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False},
                         answer="<html>", gold=1_000_000, gold_after=1_000_000 - 172800)
    assert status["bought"] == 21600 and status["failedBuys"] == 0
    # gold did not move → it did not
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False},
                         answer="<html>", gold=1_000_000, gold_after=1_000_000)
    assert status["bought"] == 0 and status["failedBuys"] == 1


def test_buy_is_capped_at_the_price_it_was_planned_at(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("Seller", "A", 50000, 8)]
    _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False})
    assert _run.max_prices == [8]                    # a raised price is not paid


def test_the_reason_buy_gives_is_logged_and_nothing_is_counted(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("Seller", "A", 50000, 8)]
    why = "the offer of A now costs 9 gold, above max_price 8"
    warnings = []
    monkeypatch.setattr(tm.logger, "warning", lambda msg, *a, **k: warnings.append(msg))
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False},
                         problem=why)
    assert len(calls) == 1
    assert status["bought"] == 0 and status["spent"] == 0 and status["failedBuys"] == 1
    assert any(why in m for m in warnings)
    assert _run.gold_reads == 1                      # only the budget read: no confirmation read


def test_no_action_points_stops_at_the_first_refusal(monkeypatch, tmp_path):
    """Every other offer would be refused for the same reason: do not ask the game again."""
    resources = {"A": _city(300, 0)}
    offers = [_offer("S%d" % i, "A", 50000, 8 + i) for i in range(4)]
    why = "the game did not take the purchase: A cidade não tem mais pontos de acção disponíveis!"
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False}, problem=why)
    assert len(calls) == 1 and status["failedBuys"] == 1

    refused = json.dumps([["provideFeedback", [
        {"type": 11, "text": "A cidade não tem mais pontos de ação disponíveis!"}]]])
    calls, _ = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False}, answer=refused)
    assert len(calls) == 1


def test_other_refusals_still_try_the_next_offer(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("S%d" % i, "A", 50000, 8 + i) for i in range(3)]
    calls, status = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False},
                         problem="the offer is gone")
    assert len(calls) == 3 and status["failedBuys"] == 3


# ── P13.48: a preview never wipes the last real purchase ────────────────────────

def test_preview_keeps_the_last_real_purchase(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("Seller", "A", 50000, 8)]
    _, live = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False})
    assert live["lastPurchase"]["bought"] == 21600
    assert live["lastPurchase"]["spent"] == 21600 * 8
    # a dry-run plan replaces the visible status, but the real purchase survives
    _, plan = _run(monkeypatch, tmp_path, resources, [_offer("Seller", "A", 50000, 9)],
                   {"dryRun": True})
    assert plan["dryRun"] is True and plan["avgPrice"] == 9
    assert plan["lastPurchase"] == live["lastPurchase"]
    # so does a pass with nothing to buy
    _, idle = _run(monkeypatch, tmp_path, {"A": _city(300, 300 * 100)}, offers, {"dryRun": False})
    assert idle["deficit"] == 0 and idle["lastPurchase"] == live["lastPurchase"]


def test_failed_live_pass_keeps_the_previous_purchase(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    offers = [_offer("Seller", "A", 50000, 8)]
    _, live = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False})
    refused = json.dumps([["provideFeedback", [{"type": 11, "text": "A oferta já não existe"}]]])
    _, failed = _run(monkeypatch, tmp_path, resources, offers, {"dryRun": False}, answer=refused)
    assert failed["bought"] == 0 and failed["lastPurchase"] == live["lastPurchase"]


def test_no_purchase_yet_has_no_last_purchase(monkeypatch, tmp_path):
    resources = {"A": _city(300, 0)}
    _, plan = _run(monkeypatch, tmp_path, resources, [_offer("Seller", "A", 50000, 8)], {"dryRun": True})
    assert "lastPurchase" not in plan


def test_status_notes_follow_log_lang(monkeypatch):
    """#64: the card shows these notes as-is. With LOG_LANG=pt they must stay exactly the
    texts the buyer wrote before the change."""
    import empire_utils as eu
    pt = {"wine_buy_note_no_deficit": "sem défice — nada a comprar",
          "wine_buy_note_no_market": "sem entreposto comercial",
          "wine_buy_blocked_gold_floor": "ouro no piso",
          "wine_buy_blocked_no_ships": "sem navios livres",
          "wine_buy_note_dry": "plano (dry-run)",
          "wine_buy_note_done": "compra executada",
          "wine_buy_note_no_offers": "sem ofertas dentro do tecto de preço",
          "wine_buy_note_nothing": "nada comprado"}
    monkeypatch.setattr(eu, "LOG_LANG", "pt")
    for key, text in pt.items():
        assert eu.lm(key) == text, key
    assert (eu.lm("wine_buy_note_unconfirmed", note="nada comprado", n=2)
            == "nada comprado (2 compra(s) não confirmada(s) pelo jogo)")
    monkeypatch.setattr(eu, "LOG_LANG", "en")
    assert (eu.lm("wine_buy_note_unconfirmed", note="purchase done", n=1)
            == "purchase done (1 purchase(s) not confirmed by the game)")
