import asyncio
import time

import httpx

from app.services import storage
from app.services.eve import ESIClient

JITA_REGION_ID = 10000002
_adjusted_prices: dict[int, float] = {}
_adjusted_at = 0.0
_adjusted_lock = asyncio.Lock()


async def adjusted_prices(type_ids: set[int]) -> dict[int, float]:
    global _adjusted_at, _adjusted_prices
    if not _adjusted_prices or time.monotonic() - _adjusted_at > 3600:
        async with _adjusted_lock:
            if not _adjusted_prices or time.monotonic() - _adjusted_at > 3600:
                async with ESIClient() as esi:
                    rows = await esi.get("/markets/prices/")
                _adjusted_prices = {
                    row["type_id"]: float(row["adjusted_price"])
                    for row in rows
                    if row.get("adjusted_price") is not None
                }
                _adjusted_at = time.monotonic()
    return {type_id: _adjusted_prices[type_id] for type_id in type_ids if type_id in _adjusted_prices}


async def _paginated_orders(
    esi: ESIClient,
    path: str,
    params: dict,
) -> list[dict]:
    first = await esi.request("GET", path, params={**params, "page": 1})
    orders = first.json()
    try:
        page_count = max(1, int(first.headers.get("X-Pages", "1")))
    except ValueError as exc:
        raise ValueError("Der Marktstandort lieferte eine ungültige ESI-Seitenanzahl.") from exc
    if page_count > 100:
        raise ValueError("Der Marktstandort enthält mehr als 100 ESI-Seiten.")
    pages = page_count
    if pages > 1:
        responses = await asyncio.gather(
            *[
                esi.get(path, params={**params, "page": page})
                for page in range(2, pages + 1)
            ]
        )
        for page in responses:
            orders.extend(page)
    return orders


async def _resolve_region(location: dict) -> int:
    if location.get("region_id"):
        return int(location["region_id"])
    character_id = location.get("character_id") if location["kind"] == "structure" else None
    async with ESIClient(character_id) as esi:
        if location["kind"] == "station":
            address = await esi.get(f"/universe/stations/{location['location_id']}/")
        else:
            address = await esi.get(f"/universe/structures/{location['location_id']}/")
        system = await esi.get(f"/universe/systems/{address['solar_system_id']}/")
        constellation = await esi.get(
            f"/universe/constellations/{system['constellation_id']}/"
        )
    region_id = int(constellation["region_id"])
    storage.set_location_region(location["id"], region_id)
    return region_id


async def quote(location: dict, type_id: int) -> dict:
    character_id = location.get("character_id") if location["kind"] == "structure" else None
    if location["kind"] == "structure":
        if not character_id:
            raise PermissionError("Für diese Structure ist kein Abfrage-Charakter festgelegt.")
        token = storage.get_character(character_id)
        if not token or "esi-markets.structure_markets.v1" not in token["scopes"]:
            raise PermissionError("Dem Structure-Charakter fehlt esi-markets.structure_markets.v1.")
    region_id = await _resolve_region(location)
    async with ESIClient(character_id) as esi:
        if location["kind"] == "structure":
            orders = await _paginated_orders(
                esi,
                f"/markets/structures/{location['location_id']}/",
                {},
            )
        else:
            orders = await _paginated_orders(
                esi,
                f"/markets/{region_id}/orders/",
                {"order_type": "all", "type_id": type_id},
            )
            orders = [
                order
                for order in orders
                if order["location_id"] == location["location_id"]
            ]
        sell_prices = [
            float(order["price"])
            for order in orders
            if order["type_id"] == type_id and not order["is_buy_order"]
        ]
        buy_prices = [
            float(order["price"])
            for order in orders
            if order["type_id"] == type_id and order["is_buy_order"]
        ]
        history = await esi.get(
            f"/markets/{region_id}/history/",
            params={"type_id": type_id},
        )
    history = sorted(history, key=lambda row: row["date"], reverse=True)
    change = None
    if len(history) > 1 and history[1].get("average"):
        change = (
            float(history[0]["average"]) - float(history[1]["average"])
        ) / float(history[1]["average"]) * 100
    return {
        "lowest_sell": min(sell_prices) if sell_prices else None,
        "highest_buy": max(buy_prices) if buy_prices else None,
        "change_24h": change,
        "region_id": region_id,
    }


async def sell_prices(location: dict, type_ids: list[int]) -> dict[int, dict]:
    """Fetch station orders per type, or a structure's complete order book once."""
    character_id = location.get("character_id") if location["kind"] == "structure" else None
    if location["kind"] == "structure":
        if not character_id:
            raise PermissionError("Für diese Structure ist kein Abfrage-Charakter festgelegt.")
        character = storage.get_character(character_id)
        if not character or "esi-markets.structure_markets.v1" not in character["scopes"]:
            raise PermissionError("Dem Structure-Charakter fehlt esi-markets.structure_markets.v1.")
    region_id = await _resolve_region(location) if location["kind"] == "station" else None
    async with ESIClient(character_id) as esi:
        if location["kind"] == "structure":
            orders = await _paginated_orders(esi, f"/markets/structures/{location['location_id']}/", {})
            prices: dict[int, list[float]] = {type_id: [] for type_id in type_ids}
            for order in orders:
                if order["type_id"] in prices and not order["is_buy_order"]:
                    prices[order["type_id"]].append(float(order["price"]))
            return {
                type_id: {"lowest_sell": min(values) if values else None, "error": None}
                for type_id, values in prices.items()
            }

        semaphore = asyncio.Semaphore(3)

        async def station_price(type_id: int) -> tuple[int, dict]:
            try:
                async with semaphore:
                    orders = await _paginated_orders(
                        esi, f"/markets/{region_id}/orders/", {"order_type": "sell", "type_id": type_id}
                    )
                prices = [
                    float(order["price"]) for order in orders
                    if order["location_id"] == location["location_id"]
                    and order["type_id"] == type_id and not order["is_buy_order"]
                ]
                return type_id, {"lowest_sell": min(prices) if prices else None, "error": None}
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                return type_id, {"lowest_sell": None, "error": str(exc) or "Marktdaten nicht erreichbar"}

        return dict(await asyncio.gather(*(station_price(type_id) for type_id in type_ids)))


async def station_order_prices(location: dict, type_ids: list[int]) -> dict[int, dict]:
    """Fetch best buy and sell orders at one NPC station."""
    if location["kind"] != "station":
        raise ValueError("Für den Preisvergleich wird eine NPC-Station benötigt.")
    region_id = await _resolve_region(location)
    semaphore = asyncio.Semaphore(3)
    async with ESIClient() as esi:
        async def station_price(type_id: int) -> tuple[int, dict]:
            try:
                async with semaphore:
                    orders = await _paginated_orders(
                        esi, f"/markets/{region_id}/orders/", {"order_type": "all", "type_id": type_id}
                    )
                relevant = [row for row in orders if row["type_id"] == type_id and row["location_id"] == location["location_id"]]
                buy = [float(row["price"]) for row in relevant if row["is_buy_order"]]
                sell = [float(row["price"]) for row in relevant if not row["is_buy_order"]]
                return type_id, {"highest_buy": max(buy) if buy else None, "lowest_sell": min(sell) if sell else None, "error": None}
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                return type_id, {"highest_buy": None, "lowest_sell": None, "error": str(exc) or "Marktdaten nicht erreichbar"}

        return dict(await asyncio.gather(*(station_price(type_id) for type_id in type_ids)))


async def resolve_type_ids(names: list[str]) -> dict[str, int]:
    cleaned = list(dict.fromkeys(name.strip() for name in names if name.strip()))
    if not cleaned:
        return {}
    async with ESIClient() as esi:
        result = await esi.post("/universe/ids/", json=cleaned)
    types = result.get("inventory_types", [])
    by_name = {item["name"].casefold(): item["id"] for item in types}
    return {name: by_name[name.casefold()] for name in cleaned if name.casefold() in by_name}


FUZZWORK_AGGREGATES = "https://market.fuzzwork.co.uk/aggregates/"
_hub_cache: dict[tuple[int, int], tuple[float, dict]] = {}
HUB_CACHE_SECONDS = 600


def _positive(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


async def _fuzzwork_station_prices(station_id: int, type_ids: list[int]) -> dict[int, dict]:
    result: dict[int, dict] = {}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "EVE-World dashboard"}) as client:
        for start in range(0, len(type_ids), 200):
            chunk = type_ids[start:start + 200]
            response = await client.get(
                FUZZWORK_AGGREGATES,
                params={"station": station_id, "types": ",".join(map(str, chunk))},
            )
            response.raise_for_status()
            data = response.json()
            for type_id in chunk:
                row = data.get(str(type_id)) or {}
                result[type_id] = {
                    "highest_buy": _positive((row.get("buy") or {}).get("max")),
                    "lowest_sell": _positive((row.get("sell") or {}).get("min")),
                    "error": None,
                }
    return result


async def hub_prices(hub: dict, type_ids: list[int]) -> tuple[dict[int, dict], str | None]:
    """Beste Buy-/Sell-Preise vieler Typen an einer NPC-Station, gebündelt und 10 Minuten gecacht.

    Primär über die Fuzzwork-Marktaggregate (eine Anfrage je 200 Typen), bei Fehlern über ESI.
    Gibt zusätzlich einen Hinweis zurück, falls der Rückfall genutzt wurde.
    """
    station_id = int(hub["location_id"])
    now = time.monotonic()
    prices: dict[int, dict] = {}
    missing = []
    for type_id in dict.fromkeys(type_ids):
        cached = _hub_cache.get((station_id, type_id))
        if cached and now - cached[0] < HUB_CACHE_SECONDS:
            prices[type_id] = cached[1]
        else:
            missing.append(type_id)
    note = None
    if missing:
        try:
            fresh = await _fuzzwork_station_prices(station_id, missing)
        except (httpx.HTTPError, ValueError) as exc:
            note = f"Fuzzwork-Marktdaten nicht erreichbar ({exc.__class__.__name__}); Preise direkt über ESI geladen."
            fresh = await station_order_prices(
                {"kind": "station", "region_id": hub["region_id"], "location_id": station_id}, missing
            )
        for type_id, quote_ in fresh.items():
            if not quote_.get("error"):
                _hub_cache[(station_id, type_id)] = (now, quote_)
            prices[type_id] = quote_
    return prices, note
