import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SESSION_SECRET", "test-session-secret")
os.environ.setdefault("COOKIE_SECURE", "false")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="eve-dashboard-reaction-tests-"))

import httpx
from fastapi.testclient import TestClient

from app import main
from app.services import market
from app.services.reactions import build_reactions, calculate, required_quantity

# Formel 100 (einfach): 2 Rohstoffe → Zwischenprodukt 10
# Formel 200 (komplex): Zwischenprodukt 10 + Rohstoff 1 → Composite 20
# Formel 300: unveröffentlicht, muss ignoriert werden
TYPES = {
    1: {"typeID": "1", "typeName": "Raw Gas", "published": "1"},
    2: {"typeID": "2", "typeName": "Fuel Block", "published": "1"},
    10: {"typeID": "10", "typeName": "Intermediate X", "published": "1"},
    20: {"typeID": "20", "typeName": "Composite Y", "published": "1"},
    30: {"typeID": "30", "typeName": "Hidden Z", "published": "1"},
    100: {"typeID": "100", "typeName": "Intermediate X Formula", "groupID": "7", "published": "1"},
    200: {"typeID": "200", "typeName": "Composite Y Formula", "groupID": "8", "published": "1"},
    300: {"typeID": "300", "typeName": "Hidden Formula", "groupID": "8", "published": "0"},
}
GROUPS = {7: "Hybrid Reaction Formulas", 8: "Composite Reaction Formulas"}
RECIPES = {
    10: [{"blueprint_id": 100, "product_id": 10, "activity_id": 9, "output_quantity": 200, "time_seconds": 3600,
          "materials": [{"type_id": 1, "quantity": 100}, {"type_id": 2, "quantity": 5}]}],
    20: [{"blueprint_id": 200, "product_id": 20, "activity_id": 9, "output_quantity": 10, "time_seconds": 7200,
          "materials": [{"type_id": 10, "quantity": 100}, {"type_id": 1, "quantity": 50}]}],
    30: [{"blueprint_id": 300, "product_id": 30, "activity_id": 9, "output_quantity": 1, "time_seconds": 60,
          "materials": [{"type_id": 1, "quantity": 1}]}],
    # Herstellung (activity 1) darf nicht als Reaktion auftauchen
    2: [{"blueprint_id": 999, "product_id": 2, "activity_id": 1, "output_quantity": 1, "time_seconds": 60,
         "materials": [{"type_id": 1, "quantity": 1}]}],
}
PRICES = {
    1: {"lowest_sell": 10.0, "highest_buy": 8.0},
    2: {"lowest_sell": 100.0, "highest_buy": 90.0},
    10: {"lowest_sell": 20.0, "highest_buy": 15.0},
    20: {"lowest_sell": 1000.0, "highest_buy": 900.0},
}
ADJUSTED = {1: 9.0, 2: 95.0, 10: 18.0}
PARAMS = dict(runs=1, material_bonus=0, system_cost_index=5, facility_tax=1, time_factor=1.0,
              input_side="sell", output_side="sell")


class ReactionCalculationTests(unittest.TestCase):
    def setUp(self):
        self.reactions = build_reactions(RECIPES, TYPES, GROUPS)

    def test_builds_published_reactions_with_category_and_complexity(self):
        by_name = {item["name"]: item for item in self.reactions}
        self.assertEqual(set(by_name), {"Intermediate X", "Composite Y"})
        self.assertEqual(by_name["Intermediate X"]["category"], "Hybrid")
        self.assertEqual(by_name["Intermediate X"]["complexity"], "intermediate")
        self.assertEqual(by_name["Composite Y"]["category"], "Composite")
        self.assertEqual(by_name["Composite Y"]["complexity"], "complex")
        self.assertEqual(by_name["Composite Y"]["materials"][0]["name"], "Intermediate X")

    def test_required_quantity_applies_bonus_with_minimum_one_per_run(self):
        self.assertEqual(required_quantity(100, 10, 0), 1000)
        self.assertEqual(required_quantity(100, 10, 2.4), 976)
        self.assertEqual(required_quantity(1, 10, 2.4), 10)

    def test_profit_job_cost_and_sorting(self):
        rows = calculate(self.reactions, PRICES, ADJUSTED, **PARAMS)
        intermediate = next(row for row in rows if row["name"] == "Intermediate X")
        # Material: 100×10 + 5×100 = 1500; Wert: 200×20 = 4000
        # EIV: 100×9 + 5×95 = 1375 → Job 1375×6 % = 82,5; SCC 1375×4 % = 55
        self.assertEqual(intermediate["input_cost"], 1500)
        self.assertEqual(intermediate["output_value"], 4000)
        self.assertAlmostEqual(intermediate["job_cost"], 82.5)
        self.assertAlmostEqual(intermediate["scc_fee"], 55)
        self.assertAlmostEqual(intermediate["profit"], 4000 - 1500 - 82.5 - 55)
        self.assertAlmostEqual(intermediate["profit_per_unit"], intermediate["profit"] / 200)
        self.assertAlmostEqual(intermediate["profit_per_hour"], intermediate["profit"])
        self.assertEqual(rows[0]["name"], "Composite Y" if rows[0]["profit"] > intermediate["profit"] else "Intermediate X")
        self.assertGreaterEqual(rows[0]["profit"], rows[1]["profit"])

    def test_buy_side_and_skill_time(self):
        params = {**PARAMS, "input_side": "buy", "output_side": "buy", "time_factor": 0.8, "runs": 2}
        intermediate = next(row for row in calculate(self.reactions, PRICES, ADJUSTED, **params) if row["name"] == "Intermediate X")
        self.assertEqual(intermediate["input_cost"], 2 * (100 * 8 + 5 * 90))
        self.assertEqual(intermediate["output_value"], 400 * 15)
        self.assertAlmostEqual(intermediate["hours"], 1.6)

    def test_missing_prices_leave_profit_empty_and_sort_last(self):
        prices = {key: value for key, value in PRICES.items() if key != 20}
        rows = calculate(self.reactions, prices, ADJUSTED, **PARAMS)
        self.assertEqual(rows[-1]["name"], "Composite Y")
        self.assertIsNone(rows[-1]["profit"])
        self.assertIsNone(rows[-1]["margin"])
        self.assertEqual(rows[-1]["missing"], ["Composite Y"])
        self.assertIsNotNone(rows[-1]["input_cost"])


class HubPriceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        market._hub_cache.clear()

    async def test_fuzzwork_aggregates_are_parsed_and_cached(self):
        payload = {"1": {"buy": {"max": "8.5"}, "sell": {"min": "10"}}, "2": {"buy": {"max": "0"}, "sell": {"min": "0"}}}
        response = httpx.Response(200, json=payload, request=httpx.Request("GET", market.FUZZWORK_AGGREGATES))
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get.return_value = response
        hub = {"location_id": 60003760, "region_id": 10000002}
        with patch("app.services.market.httpx.AsyncClient", return_value=client):
            prices, note = await market.hub_prices(hub, [1, 2])
            again, _ = await market.hub_prices(hub, [1])
        self.assertIsNone(note)
        self.assertEqual(prices[1], {"highest_buy": 8.5, "lowest_sell": 10.0, "error": None})
        self.assertEqual(prices[2]["lowest_sell"], None)
        self.assertEqual(again[1]["lowest_sell"], 10.0)
        self.assertEqual(client.get.await_count, 1)
        self.assertEqual(client.get.await_args.kwargs["params"], {"station": 60003760, "types": "1,2"})

    async def test_falls_back_to_esi_when_fuzzwork_fails(self):
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.get.side_effect = httpx.ConnectError("down")
        fallback = AsyncMock(return_value={1: {"highest_buy": 1.0, "lowest_sell": 2.0, "error": None}})
        with patch("app.services.market.httpx.AsyncClient", return_value=client), \
                patch("app.services.market.station_order_prices", new=fallback):
            prices, note = await market.hub_prices({"location_id": 60003760, "region_id": 10000002}, [1])
        self.assertEqual(prices[1]["lowest_sell"], 2.0)
        self.assertIn("ESI", note)
        self.assertEqual(fallback.await_args.args[0]["location_id"], 60003760)


class ReactionPageTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        for item in [
            patch("app.main.require_account", return_value=(1, 123)),
            patch("app.main.require_module"),
            patch("app.main.current_account", return_value=1),
            patch("app.main.storage.list_characters", return_value=[]),
            patch("app.main.storage.list_modules", return_value=[]),
            patch("app.main.storage.account_module_names", return_value=set()),
        ]:
            item.start()
            self.addCleanup(item.stop)

    def test_form_without_calculation(self):
        response = self.client.get("/reaction-browser")
        self.assertEqual(response.status_code, 200)
        self.assertIn("REACTION-TERMINAL // PARAMETER", response.text)
        self.assertNotIn('id="rb-table"', response.text)

    def test_calculation_renders_table(self):
        with (
            patch("app.main.manufacturing_recipes", new=AsyncMock(return_value=RECIPES)),
            patch("app.main.type_catalog", new=AsyncMock(return_value=(TYPES, GROUPS))),
            patch("app.main.hub_prices", new=AsyncMock(return_value=(PRICES, None))) as prices,
            patch("app.main.get_adjusted_prices", new=AsyncMock(return_value=ADJUSTED)),
        ):
            response = self.client.get("/reaction-browser?calculate=1&hub=amarr&runs=3")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="rb-table"', response.text)
        self.assertIn("Intermediate X", response.text)
        self.assertIn("Composite Y", response.text)
        self.assertNotIn("Hidden Z", response.text)
        self.assertIn("2 von 2 Reaktionen", response.text)
        self.assertEqual(prices.await_args.args[0]["location_id"], 60008494)

    def test_invalid_input_shows_error(self):
        for query in ("runs=0", "runs=abc", "hub=nowhere", "material_bonus=50", "input_side=x"):
            response = self.client.get(f"/reaction-browser?calculate=1&{query}")
            self.assertEqual(response.status_code, 200)
            self.assertIn('class="notice error"', response.text, query)

    def test_market_failure_shows_error(self):
        with (
            patch("app.main.manufacturing_recipes", new=AsyncMock(return_value=RECIPES)),
            patch("app.main.type_catalog", new=AsyncMock(return_value=(TYPES, GROUPS))),
            patch("app.main.hub_prices", new=AsyncMock(side_effect=RuntimeError("Markt weg"))),
            patch("app.main.get_adjusted_prices", new=AsyncMock(return_value=ADJUSTED)),
        ):
            response = self.client.get("/reaction-browser?calculate=1")
        self.assertIn("Markt weg", response.text)


if __name__ == "__main__":
    unittest.main()
