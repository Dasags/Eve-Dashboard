import asyncio
import hmac
import math
import os
import re
import secrets
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BeforeValidator
from starlette.middleware.sessions import SessionMiddleware

from app.services import storage
from app.services.assets import assemble_assets, blueprint_locations, blueprint_records, blueprint_types
from app.services.eve import SCOPE_NAMES, ESIClient, authorization_url, exchange_code
from app.services.incursions import get_incursions
from app.services.killfeed import get_kills
from app.services.map_data import get_map_data
from app.services.market import quote as get_market_quote
from app.services.market import sell_prices as get_sell_prices
from app.services.market import resolve_type_ids
from app.services.market import adjusted_prices as get_adjusted_prices, hub_prices
from app.services import reactions as reaction_service
from app.services.market import adjusted_prices as get_adjusted_prices
from app.services.market import station_order_prices
from app.services.refinery import apply_prices as apply_refinery_prices, calculate as calculate_refinery, parse_inventory
from app.services.invention import DECRYPTORS, apply_invention, plan_invention
from app.services.fitting import (
    CHARGE_CATEGORY_ID,
    MODULE_CATEGORY_ID,
    SHIP_CATEGORY_ID,
    SUBSYSTEM_CATEGORY_ID,
    catalog_item as fitting_catalog_item,
    fitting_details,
)
from app.services.fitting_sde import build_market_tree, fits_hull, hull_profile, load_fitting_sde
from app.services.production import apply_market_and_stock, create_plan, skill_time_factor
from app.services.colonies import SCOPE as PLANET_SCOPE, factory_rings, load_colonies, storage_fill
from app.services.planetary import add_location_prices, analyze as analyze_planetary, create_plan as create_planetary_plan, product_catalog
from app.services.sde import as_int, field, invention_recipes, load_reprocessing_materials, load_sde, manufacturing_recipes, planetary_recipes, type_catalog

APP_NAME = os.getenv("APP_NAME", "EVE-World")
MODULE_DETAILS = {
    "dashboard": ("Char-Dashboard", "Charakter, Corporation, Allianz und MOTD."),
    "skills": ("Skills", "Skill-Warteschlange und Skill-Übersicht."),
    "wallet": ("Wallet", "Kontostand, Journal und Wallet-Verteilung."),
    "assets": ("Assets", "Gegenstände und Schiffe mit Standort und Marktvergleich."),
    "bpo-bib": ("BPO-Bib", "Eigene Blueprint-Originale und Kopien, ME/TE sowie freigegebene Blueprints."),
    "industry": ("Industry", "Produktionskosten, Materialbedarf und Lagerbestand."),
    "refinery": ("Refinery", "Erze, Eis und andere Gegenstände aufbereiten und Jita-Preise vergleichen."),
    "reaction-browser": ("Reaction Browser", "Profitabilität aller Reaktionsformeln an einem Handelsknoten."),
    "incursions": ("Incursion", "Aktuelle Sansha-Incursions aus öffentlichen ESI-Daten."),
    "marketwatcher": ("Marketwatcher", "Item-Listen und regionale Marktpreise."),
    "planetary-industry": ("Planetary Industry", "PI-Produktionsketten und Standortpreise."),
    "fitting": ("Fitting-Tool", "Schiffs-Fittings und Flottenzusammenstellungen."),
}
OIDC_ISSUER = os.getenv("OIDC_ISSUER", "").rstrip("/")
OIDC_CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.getenv("OIDC_CLIENT_SECRET", "")

app = FastAPI(title=APP_NAME)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET") or secrets.token_urlsafe(64),
    same_site="lax",
    https_only=os.getenv("COOKIE_SECURE", "true").lower() == "true",
)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def format_isk(value: float | int) -> str:
    return f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def format_duration(seconds: float | int) -> str:
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    return f"{days}d {hours}h {minutes}m" if days else f"{hours}h {minutes}m"


templates.env.filters["isk"] = format_isk
templates.env.filters["duration"] = format_duration


async def resolve_names(esi: ESIClient, ids: set[int]) -> dict[int, str]:
    result: dict[int, str] = {}

    async def resolve(chunk: list[int]) -> None:
        try:
            response = await esi.post("/universe/names/", json=chunk)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {400, 404}:
                raise
            if len(chunk) > 1:
                middle = len(chunk) // 2
                await resolve(chunk[:middle])
                await resolve(chunk[middle:])
            return
        result.update({item["id"]: item["name"] for item in response})

    values = sorted(item for item in ids if isinstance(item, int) and item > 0)
    for offset in range(0, len(values), 500):
        await resolve(values[offset : offset + 500])
    return result


async def paginated_list(
    esi: ESIClient,
    path: str,
    params: dict | None = None,
    max_pages: int = 100,
) -> list[dict]:
    request_params = dict(params or {})
    first = await esi.request("GET", path, params={**request_params, "page": 1})
    try:
        pages = int(first.headers.get("X-Pages", "1"))
    except ValueError as exc:
        raise RuntimeError("ESI lieferte eine ungültige Seitenanzahl.") from exc
    if not 1 <= pages <= max_pages:
        raise RuntimeError(f"ESI lieferte mehr als {max_pages} Seiten.")
    entries = first.json()
    semaphore = asyncio.Semaphore(10)

    async def get_page(page: int) -> list[dict]:
        async with semaphore:
            return await esi.get(path, params={**request_params, "page": page})

    if pages > 1:
        results = await asyncio.gather(*(get_page(page) for page in range(2, pages + 1)))
        for result in results:
            entries.extend(result)
    return entries


def current_account(request: Request) -> int | None:
    value = request.session.get("account_id")
    return value if isinstance(value, int) else None


def require_account(request: Request) -> tuple[int, int]:
    account_id = current_account(request)
    character_id = request.session.get("character_id")
    if account_id is None or not isinstance(character_id, int):
        raise HTTPException(401, "Bitte zuerst mit EVE Online anmelden.")
    if not storage.character_belongs_to(character_id, account_id):
        request.session.clear()
        raise HTTPException(401, "Die Anmeldung ist nicht mehr gültig.")
    return account_id, character_id


def require_admin(request: Request) -> None:
    if not request.session.get("is_admin"):
        raise HTTPException(401, "Bitte als Administrator anmelden.")


def require_module(request: Request, name: str) -> None:
    if not storage.module_allowed(current_account(request), name):
        raise HTTPException(404, "Dieses Modul ist für dich nicht freigeschaltet.")


def render(request: Request, page: str, **context):
    account_id = current_account(request)
    character_id = request.session.get("character_id")
    characters = storage.list_characters(account_id) if account_id else []
    selected_character = next(
        (character for character in characters if character["id"] == character_id), None
    )
    granted_modules = storage.account_module_names(account_id)
    modules = [
        {**item, "enabled": item["enabled"] or item["name"] in granted_modules}
        for item in storage.list_modules()
    ]
    primary_names = (
        "wallet",
        "bpo-bib",
        "assets",
        "skills",
        "planetary-industry",
        "fitting",
        "industry",
        "refinery",
        "reaction-browser",
        "marketwatcher",
        "incursions",
    )
    enabled_modules = {item["name"]: item for item in modules if item["enabled"]}
    return templates.TemplateResponse(
        request,
        page,
        {
            "app_name": APP_NAME,
            "nav_primary": [
                enabled_modules[name] for name in primary_names if name in enabled_modules
            ],
            "nav_rest": sorted(
                (
                    item
                    for item in enabled_modules.values()
                    if item["name"] != "dashboard" and item["name"] not in primary_names
                ),
                key=lambda item: item["name"],
            ),
            "dashboard_enabled": "dashboard" in enabled_modules,
            "active_character": selected_character,
            "characters": characters,
            **context,
        },
    )


@app.get("/")
async def index(request: Request):
    killfeed_error = None
    try:
        kills = await get_kills(
            regions=[
                value.strip()
                for value in storage.get_setting("killfeed_regions").split(",")
                if value.strip()
            ],
            limit=int(storage.get_setting("killfeed_count", "15")),
        )
    except (httpx.HTTPError, ValueError, asyncio.TimeoutError):
        kills = []
        killfeed_error = "Killfeed momentan nicht erreichbar."
    characters = []
    account_id = current_account(request)
    if account_id is not None:
        characters = await asyncio.gather(
            *[overview_character(info) for info in storage.list_characters(account_id)]
        )
        skill_ids = {
            entry["skill_id"]
            for character in characters
            for entry in character["queue"]
            if entry.get("skill_id")
        }
        if skill_ids:
            try:
                async with ESIClient() as esi:
                    skill_names = await resolve_names(esi, skill_ids)
                for character in characters:
                    if character["queue"]:
                        character["current_skill"] = skill_names.get(
                            character["queue"][0]["skill_id"],
                            f"Skill {character['queue'][0]['skill_id']}",
                        )
            except httpx.HTTPError:
                for character in characters:
                    if character["queue"]:
                        character["current_skill"] = (
                            f"Skill {character['queue'][0]['skill_id']} (Name nicht verfügbar)"
                        )
    return render(
        request,
        "index.html",
        kills=kills,
        killfeed_error=killfeed_error,
        regions=storage.get_setting("killfeed_regions").split(","),
        overview_characters=characters,
    )


async def overview_character(info: dict) -> dict:
    character_id = info["id"]
    profile = {
        **info,
        "corporation": None,
        "wallet_balance": None,
        "wallet_status": "Scope fehlt",
        "queue": [],
        "current_skill": None,
        "skill_status": "Scope fehlt",
        "profile_status": None,
    }
    try:
        async with ESIClient() as esi:
            character_data = await esi.get(f"/characters/{character_id}/")
            corporation_id = character_data.get("corporation_id")
            if corporation_id:
                corporation = await esi.get(f"/corporations/{corporation_id}/")
                profile["corporation"] = corporation
    except httpx.HTTPError:
        profile["profile_status"] = "Corporation über ESI nicht erreichbar"

    wallet_scope = "esi-wallet.read_character_wallet.v1" in info["scopes"]
    queue_scope = "esi-skills.read_skillqueue.v1" in info["scopes"]
    if not wallet_scope and not queue_scope:
        return profile
    try:
        async with ESIClient(character_id) as esi:
            calls = []
            if wallet_scope:
                calls.append(("wallet", f"/characters/{character_id}/wallet/"))
            if queue_scope:
                calls.append(("queue", f"/characters/{character_id}/skillqueue/"))

            async def scoped_get(path: str):
                try:
                    return await esi.get(path), None
                except (httpx.HTTPError, PermissionError) as exc:
                    return None, exc

            values = await asyncio.gather(*(scoped_get(path) for _, path in calls))
        for (name, _), (value, error) in zip(calls, values, strict=True):
            if error:
                if name == "wallet":
                    profile["wallet_status"] = "Wallet momentan nicht erreichbar"
                else:
                    profile["skill_status"] = "Skillqueue momentan nicht erreichbar"
                continue
            if name == "wallet":
                profile["wallet_balance"] = float(value)
                profile["wallet_status"] = None
            else:
                profile["queue"] = value
                profile["current_skill"] = (
                    value[0].get("skill_id") if value else None
                )
                profile["skill_status"] = None if value else "Skillqueue pausiert"
    except (httpx.HTTPError, PermissionError):
        if (
            wallet_scope
            and profile["wallet_status"] != "Wallet momentan nicht erreichbar"
        ):
            profile["wallet_status"] = "Wallet momentan nicht erreichbar"
        if (
            queue_scope
            and profile["skill_status"] != "Skillqueue momentan nicht erreichbar"
        ):
            profile["skill_status"] = "Skillqueue momentan nicht erreichbar"
    return profile


@app.get("/map")
def map_page(request: Request):
    return render(request, "map.html")


@app.get("/auth/login")
def login(request: Request, add_alt: bool = False):
    if not os.getenv("SESSION_SECRET"):
        raise HTTPException(503, "SESSION_SECRET muss vor dem EVE-Login gesetzt werden.")
    if add_alt:
        account_id = current_account(request)
        if account_id is None:
            raise HTTPException(401, "Bitte zuerst mit dem Hauptcharakter anmelden.")
        request.session["pending_account_id"] = account_id
    elif current_account(request):
        raise HTTPException(400, "Du bist bereits angemeldet. Nutze „Alt hinzufügen“.")
    state = secrets.token_urlsafe(32)
    request.session["oauth_state"] = state
    try:
        target = authorization_url(state)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    return RedirectResponse(target, status_code=302)


@app.get("/auth/callback")
async def auth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    expected_state = request.session.pop("oauth_state", None)
    if not state or not expected_state or not hmac.compare_digest(state, expected_state):
        request.session.pop("pending_account_id", None)
        raise HTTPException(400, "Ungültige oder abgelaufene EVE-SSO-Anmeldung.")
    if error:
        request.session.pop("pending_account_id", None)
        raise HTTPException(400, f"EVE-SSO-Anmeldung abgebrochen: {error}")
    if not code:
        raise HTTPException(400, "EVE SSO hat keinen Autorisierungscode zurückgegeben.")

    try:
        identity, token = await exchange_code(code)
        character_id = identity["CharacterID"]
        character_name = identity["CharacterName"]
        if not isinstance(character_id, int) or not isinstance(character_name, str):
            raise ValueError("Ungültige Charakterdaten von EVE SSO.")
        account_id = storage.save_character(
            character_id,
            character_name,
            token,
            request.session.get("pending_account_id"),
        )
    except (httpx.HTTPError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        request.session.pop("pending_account_id", None)
        raise HTTPException(502, "EVE-SSO-Anmeldung fehlgeschlagen. Konfiguration und Callback prüfen.") from exc

    request.session.clear()
    request.session["account_id"] = account_id
    request.session["character_id"] = character_id
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/auth/chars")
def characters_page(request: Request):
    account_id, _ = require_account(request)
    return render(request, "characters.html", account_id=account_id, required_scopes=SCOPE_NAMES)


@app.post("/auth/chars/select")
def select_character(
    request: Request, character_id: int = Form(...), next: str = Form("/dashboard")
):
    account_id, _ = require_account(request)
    if not storage.character_belongs_to(character_id, account_id):
        raise HTTPException(404, "Charakter gehört nicht zu diesem Konto.")
    request.session["character_id"] = character_id
    target = next if next in {"/", "/wallet", "/wallet/distribution", "/skills", "/assets", "/bpo-bib", "/industry", "/planetary-industry"} else "/dashboard"
    return RedirectResponse(target, status_code=303)


@app.post("/auth/chars/remove")
def remove_alt(request: Request, character_id: int = Form(...)):
    account_id, current_id = require_account(request)
    if not storage.remove_character(character_id, account_id):
        raise HTTPException(400, "Der Hauptcharakter kann hier nicht entfernt werden.")
    if current_id == character_id:
        characters = storage.list_characters(account_id)
        request.session["character_id"] = characters[0]["id"] if characters else None
    return RedirectResponse("/auth/chars", status_code=303)


@app.post("/auth/chars/delete-account")
def delete_account(request: Request):
    account_id, _ = require_account(request)
    storage.delete_account(account_id)
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.post("/auth/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/dashboard")
async def dashboard(request: Request):
    account_id, character_id = require_account(request)
    require_module(request, "dashboard")
    async def profile(info: dict) -> dict:
        char_id = info["id"]
        async with ESIClient() as esi:
            character_data = await esi.get(f"/characters/{char_id}/")
            corporation_id = character_data.get("corporation_id")
            corporation_data = (
                await esi.get(f"/corporations/{corporation_id}/") if corporation_id else None
            )
            if corporation_data:
                corporation_data["corporation_id"] = corporation_id
            alliance_id = corporation_data.get("alliance_id") if corporation_data else None
            alliance_data = (
                await esi.get(f"/alliances/{alliance_id}/") if alliance_id else None
            )
            if alliance_data:
                alliance_data["alliance_id"] = alliance_id
            ceo_id = corporation_data.get("ceo_id") if corporation_data else None
            ceo = await esi.get(f"/characters/{ceo_id}/") if ceo_id else None
        token_data = storage.get_character(char_id)
        queue_data = []
        total_skill_points = None
        wallet_balance = None
        wallet_status = "scope_missing"
        if (
            "esi-skills.read_skillqueue.v1" in token_data["scopes"]
            or "esi-skills.read_skills.v1" in token_data["scopes"]
        ):
            async with ESIClient(char_id) as authenticated_esi:
                if "esi-skills.read_skillqueue.v1" in token_data["scopes"]:
                    queue_data = await authenticated_esi.get(f"/characters/{char_id}/skillqueue/")
                if "esi-skills.read_skills.v1" in token_data["scopes"]:
                    skills_data = await authenticated_esi.get(f"/characters/{char_id}/skills/")
                    total_skill_points = skills_data.get("total_sp", 0)
        if "esi-wallet.read_character_wallet.v1" in token_data["scopes"]:
            try:
                async with ESIClient(char_id) as wallet_esi:
                    balance = await wallet_esi.get(f"/characters/{char_id}/wallet/")
                if isinstance(balance, bool) or not isinstance(balance, (int, float)) or not math.isfinite(balance):
                    raise ValueError("Ungültiger Wallet-Kontostand von ESI.")
                wallet_balance = balance
                wallet_status = "available"
            except (httpx.HTTPError, LookupError, PermissionError, RuntimeError, ValueError):
                wallet_status = "unavailable"
        return {
            "id": char_id,
            "name": info["name"],
            "is_main": info["is_main"],
            "character": character_data,
            "corporation": corporation_data,
            "alliance": alliance_data,
            "ceo": ceo,
            "queue": queue_data,
            "total_skill_points": total_skill_points,
            "wallet_balance": wallet_balance,
            "wallet_status": wallet_status,
        }

    try:
        profiles = await asyncio.gather(*[profile(info) for info in storage.list_characters(account_id)])
        selected = next(profile for profile in profiles if profile["id"] == character_id)
        skill_ids = list(
            {
                entry["skill_id"]
                for character_profile in profiles
                for entry in character_profile["queue"]
            }
        )
        if skill_ids:
            async with ESIClient() as esi:
                skill_names_by_id = await resolve_names(esi, set(skill_ids))
            for character_profile in profiles:
                for entry in character_profile["queue"]:
                    entry["skill_name"] = skill_names_by_id.get(
                        entry["skill_id"], f"Skill {entry['skill_id']}"
                    )
    except (httpx.HTTPError, LookupError, StopIteration) as exc:
        raise HTTPException(502, "Charakterdaten sind momentan nicht über ESI erreichbar.") from exc
    return render(
        request,
        "dashboard.html",
        character=selected["character"],
        character_id=character_id,
        selected_profile=selected,
        corporation=selected["corporation"],
        alliance=selected["alliance"],
        ceo=selected["ceo"],
        queue=selected["queue"],
        profiles=profiles,
        motd=storage.get_setting("motd"),
    )


@app.get("/skills")
async def skills_page(request: Request):
    _, character_id = require_account(request)
    require_module(request, "skills")
    character_token = storage.get_character(character_id)
    required = {"esi-skills.read_skills.v1", "esi-skills.read_skillqueue.v1"}
    if not required.issubset(set(character_token["scopes"])):
        return render(
            request,
            "skills.html",
            skills=None,
            queue=[],
            skill_groups=[],
            needs_scopes=True,
        )
    try:
        async with ESIClient(character_id) as esi:
            skills_result, queue = await asyncio.gather(
                esi.get(f"/characters/{character_id}/skills/"),
                esi.get(f"/characters/{character_id}/skillqueue/"),
            )
        skills = skills_result.get("skills", [])
        type_ids = list(
            {skill["skill_id"] for skill in skills}
            | {entry["skill_id"] for entry in queue}
        )
        type_data: dict[int, dict] = {}
        semaphore = asyncio.Semaphore(15)

        async def get_type(type_id: int) -> tuple[int, dict]:
            async with semaphore:
                async with ESIClient() as esi:
                    return type_id, await esi.get(f"/universe/types/{type_id}/")

        type_data.update(await asyncio.gather(*(get_type(type_id) for type_id in type_ids)))
        group_ids = sorted({item["group_id"] for item in type_data.values()})
        async def get_group(group_id: int) -> tuple[int, dict]:
            async with semaphore:
                async with ESIClient() as esi:
                    return group_id, await esi.get(f"/universe/groups/{group_id}/")
        groups_by_id = dict(await asyncio.gather(*(get_group(group_id) for group_id in group_ids)))
        trained = {skill["skill_id"]: skill for skill in skills}
        grouped: dict[int, dict] = {}
        for type_id, item in type_data.items():
            group_id = item["group_id"]
            group = grouped.setdefault(
                group_id,
                {"name": groups_by_id[group_id]["name"], "skills": []},
            )
            group["skills"].append(
                {
                    "id": type_id,
                    "name": item["name"],
                    "level": trained.get(type_id, {}).get("trained_skill_level", 0),
                    "points": trained.get(type_id, {}).get("skillpoints_in_skill", 0),
                }
            )
        skill_groups = sorted(grouped.values(), key=lambda item: item["name"].casefold())
        for group in skill_groups:
            group["skills"].sort(key=lambda item: item["name"].casefold())
        skill_names = {type_id: item["name"] for type_id, item in type_data.items()}
        for entry in queue:
            entry["skill_name"] = skill_names.get(entry["skill_id"], f"Skill {entry['skill_id']}")
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Skilldaten sind momentan nicht über ESI erreichbar.") from exc
    return render(
        request,
        "skills.html",
        skills=skills_result,
        queue=queue,
        skill_groups=skill_groups,
        needs_scopes=False,
        total_sp=skills_result.get("total_sp", 0),
    )


@app.get("/wallet")
async def wallet_page(request: Request, view: str = "journal"):
    account_id, character_id = require_account(request)
    require_module(request, "wallet")
    scopes = storage.get_character(character_id)["scopes"]
    if "esi-wallet.read_character_wallet.v1" not in scopes:
        return render(
            request,
            "wallet.html",
            needs_scopes=True,
            view=view,
            wallet=None,
            journal=[],
            transactions=[],
        )
    try:
        async with ESIClient(character_id) as esi:
            balance, journal, transactions = await asyncio.gather(
                esi.get(f"/characters/{character_id}/wallet/"),
                paginated_list(esi, f"/characters/{character_id}/wallet/journal/"),
                esi.get(f"/characters/{character_id}/wallet/transactions/"),
            )
            related_ids = {
                item.get("first_party_id") for item in journal if item.get("first_party_id")
            } | {
                item.get("second_party_id") for item in journal if item.get("second_party_id")
            } | {
                item.get("type_id") for item in transactions if item.get("type_id")
            } | {
                item.get("location_id") for item in transactions if item.get("location_id")
            }
            names = {}
            name_lookup_warning = None
            try:
                names = await resolve_names(esi, related_ids)
            except httpx.HTTPStatusError as exc:
                name_lookup_warning = (
                    f"Wallet-Daten wurden geladen, aber ESI konnte Namen nicht auflösen "
                    f"(HTTP {exc.response.status_code}, {exc.request.url.path}). "
                    "Einträge werden mit IDs angezeigt."
                )
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text.strip().replace("\n", " ")[:240]
        endpoint = exc.request.url.path
        if exc.response.status_code == 403:
            wallet_error = (
                f"EVE hat den Zugriff verweigert (403) bei {endpoint}. Prüfe auf der "
                "Charaktere-Seite den Scope esi-wallet.read_character_wallet.v1."
            )
        elif exc.response.status_code == 401:
            wallet_error = (
                f"EVE hat die Anmeldung abgelehnt (401) bei {endpoint}. "
                "Bitte den Charakter erneut über EVE SSO autorisieren."
            )
        else:
            wallet_error = (
                f"ESI-Fehler HTTP {exc.response.status_code} bei {endpoint}."
                + (f" Antwort: {detail}" if detail else "")
            )
        return render(
            request,
            "wallet.html",
            needs_scopes=False,
            wallet_error=wallet_error,
            view=view,
            wallet=None,
            journal=[],
            transactions=[],
        )
    except (httpx.HTTPError, RuntimeError):
        return render(
            request,
            "wallet.html",
            needs_scopes=False,
            wallet_error="Wallet-Daten sind momentan nicht über ESI erreichbar. Bitte später erneut versuchen.",
            view=view,
            wallet=None,
            journal=[],
            transactions=[],
        )

    since = datetime.now(timezone.utc) - timedelta(days=30)
    recent = []
    for entry in journal:
        try:
            entry_date = datetime.fromisoformat(entry["date"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if entry_date >= since:
            recent.append(entry)
    income = sum(max(float(item.get("amount", 0)), 0) for item in recent)
    expenses = sum(abs(min(float(item.get("amount", 0)), 0)) for item in recent)
    for entry in journal:
        entry["first_party_name"] = names.get(entry.get("first_party_id"), "Unbekannt")
        entry["second_party_name"] = names.get(entry.get("second_party_id"), "Unbekannt")
        entry["amount"] = float(entry.get("amount", 0))
    for item in transactions:
        item["type_name"] = names.get(item.get("type_id"), str(item.get("type_id", "Unbekannt")))
        item["location_name"] = names.get(
            item.get("location_id"), str(item.get("location_id", "Unbekannt"))
        )
    return render(
        request,
        "wallet.html",
        needs_scopes=False,
        view=view if view in {"journal", "transactions"} else "journal",
        wallet=float(balance),
        journal=journal[:100],
        transactions=transactions[:100],
        income_30=income,
        expenses_30=expenses,
        net_30=income - expenses,
        name_lookup_warning=name_lookup_warning,
    )


@app.get("/wallet/distribution")
async def wallet_distribution(request: Request):
    account_id, character_id = require_account(request)
    require_module(request, "wallet")
    plan = storage.wallet_plan(account_id, character_id)
    wallet_balance = None
    if "esi-wallet.read_character_wallet.v1" in storage.get_character(character_id)["scopes"]:
        try:
            async with ESIClient(character_id) as esi:
                wallet_balance = float(await esi.get(f"/characters/{character_id}/wallet/"))
        except httpx.HTTPError:
            wallet_balance = None
    total_income = sum(entry["amount"] for entry in plan["entries"] if entry["kind"] == "income")
    total_expenses = sum(entry["amount"] for entry in plan["entries"] if entry["kind"] == "expense")
    total_pool = plan["start_balance"] + total_income
    percentages = sum(label["percentage"] for label in plan["labels"])
    spent_by_label = {
        label["id"]: sum(
            entry["amount"]
            for entry in plan["entries"]
            if entry["kind"] == "expense" and entry["label_id"] == label["id"]
        )
        for label in plan["labels"]
    }
    allocations = [
        {
            **label,
            "allocated": total_pool * label["percentage"] / 100,
            "spent": spent_by_label[label["id"]],
            "remaining": total_pool * label["percentage"] / 100 - spent_by_label[label["id"]],
        }
        for label in plan["labels"]
    ]
    return render(
        request,
        "wallet_distribution.html",
        needs_scopes=wallet_balance is None,
        plan=plan,
        wallet_balance=wallet_balance,
        current_balance=total_pool - total_expenses,
        overview=storage.wallet_overview(account_id),
        total_income=total_income,
        total_pool=total_pool,
        total_expenses=total_expenses,
        allocations=allocations,
        unallocated=max(0, 100 - percentages),
    )


@app.post("/wallet/plan/start")
async def save_wallet_plan_start(request: Request, amount: str | None = Form(None)):
    account_id, character_id = require_account(request)
    require_module(request, "wallet")
    if amount and amount.strip():
        try:
            balance = float(amount.strip().replace(",", "."))
        except ValueError as exc:
            raise HTTPException(400, "Start-Kontostand ist ungültig.") from exc
        if not math.isfinite(balance) or abs(balance) > 1e15:
            raise HTTPException(400, "Start-Kontostand ist ungültig.")
    else:
        if "esi-wallet.read_character_wallet.v1" not in storage.get_character(character_id)["scopes"]:
            raise HTTPException(403, "Wallet-ESI-Scope fehlt.")
        try:
            async with ESIClient(character_id) as esi:
                balance = float(await esi.get(f"/characters/{character_id}/wallet/"))
        except httpx.HTTPError as exc:
            raise HTTPException(502, "Wallet-Saldo ist momentan nicht über ESI erreichbar.") from exc
    storage.save_wallet_start(account_id, character_id, balance)
    return RedirectResponse("/wallet/distribution", status_code=303)


@app.post("/wallet/plan/labels")
def create_wallet_label(
    request: Request,
    name: str = Form(...),
    percentage: float = Form(...),
):
    account_id, character_id = require_account(request)
    require_module(request, "wallet")
    if (
        not name.strip()
        or len(name) > 80
        or not math.isfinite(percentage)
        or not 0 <= percentage <= 100
    ):
        raise HTTPException(400, "Beschriftung oder Prozentwert ist ungültig.")
    plan = storage.wallet_plan(account_id, character_id)
    total = sum(label["percentage"] for label in plan["labels"]) + percentage
    if total > 100:
        raise HTTPException(400, "Die Summe der Beschriftungen darf 100 % nicht überschreiten.")
    try:
        storage.add_wallet_label(account_id, character_id, name.strip(), percentage)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Diese Beschriftung ist bereits vorhanden.") from exc
    return RedirectResponse("/wallet/distribution", status_code=303)


@app.post("/wallet/plan/labels/{label_id}/delete")
def delete_wallet_label(request: Request, label_id: int):
    account_id, character_id = require_account(request)
    require_module(request, "wallet")
    if not storage.remove_wallet_label(account_id, character_id, label_id):
        raise HTTPException(404, "Beschriftung nicht gefunden.")
    return RedirectResponse("/wallet/distribution", status_code=303)


@app.post("/wallet/plan/entries")
def create_wallet_entry(
    request: Request,
    kind: str = Form(...),
    description: str = Form(...),
    amount: float = Form(...),
    entry_date: str | None = Form(None),
    label_id: int | None = Form(None),
    corp_tax: str | None = Form(None),
    corp_tax_percent: float | None = Form(None),
):
    account_id, character_id = require_account(request)
    require_module(request, "wallet")
    if kind not in {"income", "expense"} or not description.strip() or len(description) > 120:
        raise HTTPException(400, "Eintragstyp oder Beschreibung ist ungültig.")
    if not math.isfinite(amount) or amount <= 0 or amount > 1e15:
        raise HTTPException(400, "Betrag muss größer als 0 sein.")
    entry_date = (entry_date or "").strip() or date.today().isoformat()
    description = description.strip()
    if kind == "income" and corp_tax:
        if (
            corp_tax_percent is None
            or not math.isfinite(corp_tax_percent)
            or not 0 <= corp_tax_percent < 100
        ):
            raise HTTPException(400, "Corp-Steuer muss zwischen 0 und unter 100 % liegen.")
        amount = round(amount * (1 - corp_tax_percent / 100), 2)
        if amount <= 0:
            raise HTTPException(400, "Betrag nach Corp-Steuer muss größer als 0 sein.")
        description = f"{description[:90]} (nach {corp_tax_percent:g} % Corp-Steuer)"
    try:
        date.fromisoformat(entry_date)
        storage.add_wallet_entry(
            account_id,
            character_id,
            kind,
            label_id if kind == "expense" else None,
            description,
            amount,
            entry_date,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return RedirectResponse("/wallet/distribution", status_code=303)


@app.post("/wallet/plan/entries/{entry_id}/delete")
def delete_wallet_entry(request: Request, entry_id: int):
    account_id, character_id = require_account(request)
    require_module(request, "wallet")
    if not storage.remove_wallet_entry(account_id, character_id, entry_id):
        raise HTTPException(404, "Wallet-Eintrag nicht gefunden.")
    return RedirectResponse("/wallet/distribution", status_code=303)


def marketwatcher_context(account_id: int, watchlist_id: int | None):
    lists = storage.list_watchlists(account_id)
    if watchlist_id is None or not any(item["id"] == watchlist_id for item in lists):
        watchlist_id = lists[0]["id"]
    watchlist = storage.get_watchlist(account_id, watchlist_id)
    if watchlist is None:
        raise HTTPException(404, "Liste nicht gefunden.")
    locations = storage.list_locations()
    return lists, watchlist, locations


async def refresh_marketwatcher(watchlist: dict, locations: list[dict]) -> None:
    selected_locations = [
        location
        for location in locations
        if location["id"] in watchlist["location_ids"]
    ]
    semaphore = asyncio.Semaphore(5)

    async def update(item: dict, location: dict) -> None:
        async with semaphore:
            result = await get_market_quote(location, item["type_id"])
        storage.record_prices(
            watchlist["id"],
            item["type_id"],
            location["id"],
            result["lowest_sell"],
            result["highest_buy"],
        )

    await asyncio.gather(
        *[
            update(item, location)
            for item in watchlist["items"]
            for location in selected_locations
        ]
    )


@app.get("/fitting")
async def fitting_page(request: Request):
    require_account(request)
    require_module(request, "fitting")
    return render(request, "fitting.html")


@app.get("/api/fitting/catalog")
async def fitting_catalog_api(
    request: Request,
    q: str = Query("", max_length=80),
    category: str = Query("ships"),
    group_id: int = Query(0, ge=0),
):
    require_account(request)
    require_module(request, "fitting")
    if category not in {"ships", "modules", "charges"}:
        raise HTTPException(422, "Unbekannte Katalogkategorie.")
    category_ids = (
        {SHIP_CATEGORY_ID}
        if category == "ships"
        else ({MODULE_CATEGORY_ID, SUBSYSTEM_CATEGORY_ID} if category == "modules" else {CHARGE_CATEGORY_ID})
    )
    data = await load_sde()
    group_rows = {
        as_int(row, "groupID", "group_id"): row
        for row in data["invGroups"]
    }
    query = q.strip().casefold()
    items = []
    for row in data["invTypes"]:
        type_id = as_int(row, "typeID", "type_id")
        if not type_id or field(row, "published").casefold() not in {"1", "true"}:
            continue
        group = group_rows.get(as_int(row, "groupID", "group_id"), {})
        if as_int(group, "categoryID", "category_id") not in category_ids:
            continue
        if group_id and as_int(row, "groupID", "group_id") != group_id:
            continue
        item = fitting_catalog_item(
            type_id, row, {as_int(group, "groupID", "group_id"): field(group, "groupName", "group_name")}
        )
        if query and query not in item["name"].casefold():
            continue
        items.append(item)
    items.sort(key=lambda item: item["name"].casefold())
    return {"items": items[:1000], "truncated": len(items) > 1000}


@app.get("/api/fitting/groups")
async def fitting_groups_api(request: Request, category: str = Query(...)):
    require_account(request)
    require_module(request, "fitting")
    category_ids = {
        "ships": {SHIP_CATEGORY_ID},
        "modules": {MODULE_CATEGORY_ID, SUBSYSTEM_CATEGORY_ID},
        "charges": {CHARGE_CATEGORY_ID},
    }
    if category not in category_ids:
        raise HTTPException(422, "Unbekannte Katalogkategorie.")
    data = await load_sde()
    groups = [
        {"id": as_int(row, "groupID", "group_id"), "name": field(row, "groupName", "group_name")}
        for row in data["invGroups"]
        if as_int(row, "categoryID", "category_id") in category_ids[category]
    ]
    return {"groups": sorted(groups, key=lambda group: group["name"].casefold())}


@app.get("/api/fitting/tree")
async def fitting_tree_api(
    request: Request,
    category: str = Query("ships"),
    hull_id: int = Query(0, ge=0),
):
    require_account(request)
    require_module(request, "fitting")
    if category not in {"ships", "modules", "charges"}:
        raise HTTPException(422, "Unbekannte Katalogkategorie.")
    category_ids = {
        "ships": {SHIP_CATEGORY_ID},
        "modules": {MODULE_CATEGORY_ID, SUBSYSTEM_CATEGORY_ID},
        "charges": {CHARGE_CATEGORY_ID},
    }[category]
    data = await load_sde()
    try:
        extra = await load_fitting_sde()
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise HTTPException(502, "Marktgruppen-/Dogma-Daten sind momentan nicht erreichbar.") from exc
    group_rows = {as_int(row, "groupID", "group_id"): row for row in data["invGroups"]}
    hull = None
    if hull_id and category == "modules":
        hull_row = next((row for row in data["invTypes"] if as_int(row, "typeID", "type_id") == hull_id), None)
        hull_group = group_rows.get(as_int(hull_row or {}, "groupID", "group_id"), {})
        if not hull_row or as_int(hull_group, "categoryID", "category_id") != SHIP_CATEGORY_ID:
            raise HTTPException(422, "Unbekannter Rumpf.")
        hull = hull_profile(hull_id, as_int(hull_row, "groupID", "group_id"), extra["attributes"].get(hull_id, {}))
    items = []
    for row in data["invTypes"]:
        type_id = as_int(row, "typeID", "type_id")
        if not type_id or field(row, "published").casefold() not in {"1", "true"}:
            continue
        group = group_rows.get(as_int(row, "groupID", "group_id"), {})
        if as_int(group, "categoryID", "category_id") not in category_ids:
            continue
        if hull and not fits_hull(extra["attributes"].get(type_id, {}), extra["effects"].get(type_id, set()), hull):
            continue
        item = fitting_catalog_item(
            type_id, row, {as_int(group, "groupID", "group_id"): field(group, "groupName", "group_name")}
        )
        item["market_group"] = as_int(row, "marketGroupID", "market_group_id") or None
        items.append(item)
    return {"groups": build_market_tree(items, extra["market_groups"]), "total": len(items), "filtered": bool(hull)}


@app.get("/api/fitting/type/{type_id}")
async def fitting_type_api(request: Request, type_id: int, category: str = Query(...)):
    require_account(request)
    require_module(request, "fitting")
    if category not in {"ship", "module", "charge"}:
        raise HTTPException(422, "Unbekannte Fit-Kategorie.")
    data = await load_sde()
    groups = {
        as_int(row, "groupID", "group_id"): as_int(row, "categoryID", "category_id")
        for row in data["invGroups"]
    }
    row = next(
        (item for item in data["invTypes"] if as_int(item, "typeID", "type_id") == type_id),
        None,
    )
    expected = {
        "ship": {SHIP_CATEGORY_ID},
        "module": {MODULE_CATEGORY_ID, SUBSYSTEM_CATEGORY_ID},
        "charge": {CHARGE_CATEGORY_ID},
    }[category]
    if not row or field(row, "published").casefold() not in {"1", "true"}:
        raise HTTPException(404, "Typ ist nicht im aktuellen SDE-Katalog.")
    if groups.get(as_int(row, "groupID", "group_id")) not in expected:
        raise HTTPException(422, "Der Typ gehört nicht zu dieser Kategorie.")
    try:
        async with ESIClient() as esi:
            details = await esi.get(f"/universe/types/{type_id}/")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(404, "ESI kennt diesen Typ nicht.") from exc
        raise HTTPException(502, f"ESI lieferte HTTP {exc.response.status_code}.") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "ESI-Typdaten sind momentan nicht erreichbar.") from exc
    return fitting_details(type_id, details, category)


@app.get("/marketwatcher")
async def marketwatcher_page(request: Request, watchlist_id: int | None = None):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    lists, watchlist, locations = marketwatcher_context(account_id, watchlist_id)
    prices = storage.watchlist_prices(watchlist["id"])
    by_item: dict[int, dict[int, dict]] = {}
    for row in prices:
        by_item.setdefault(row["item_id"], {})[row["location_pk"]] = row
    latest = max((row["sampled_at"] for row in prices if row["sampled_at"]), default=None)
    return render(
        request,
        "marketwatcher.html",
        watchlists=lists,
        watchlist=watchlist,
        locations=locations,
        prices=by_item,
        last_updated=latest,
    )


@app.post("/marketwatcher/lists")
def create_marketwatcher_list(request: Request, name: str = Form(...)):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    name = name.strip()
    if not name or len(name) > 60:
        raise HTTPException(400, "Listenname muss zwischen 1 und 60 Zeichen lang sein.")
    try:
        list_id = storage.create_watchlist(account_id, name)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Eine Liste mit diesem Namen existiert bereits.") from exc
    return RedirectResponse(f"/marketwatcher?watchlist_id={list_id}", status_code=303)


@app.post("/marketwatcher/lists/{watchlist_id}/delete")
def remove_marketwatcher_list(request: Request, watchlist_id: int):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    if not storage.delete_watchlist(account_id, watchlist_id):
        raise HTTPException(404, "Liste nicht gefunden.")
    return RedirectResponse("/marketwatcher", status_code=303)


@app.post("/marketwatcher/locations")
def select_marketwatcher_locations(
    request: Request,
    watchlist_id: int = Form(...),
    location_ids: list[int] = Form([]),
):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    if not storage.get_watchlist(account_id, watchlist_id):
        raise HTTPException(404, "Liste nicht gefunden.")
    try:
        storage.set_watchlist_locations(watchlist_id, location_ids)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return RedirectResponse(f"/marketwatcher?watchlist_id={watchlist_id}", status_code=303)


@app.post("/marketwatcher/items")
async def add_marketwatcher_item(
    request: Request,
    watchlist_id: int = Form(...),
    name: str = Form(...),
    quantity: int = Form(1),
):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    if not storage.get_watchlist(account_id, watchlist_id):
        raise HTTPException(404, "Liste nicht gefunden.")
    if not name.strip() or len(name) > 120 or not 1 <= quantity <= 1_000_000:
        raise HTTPException(400, "Itemname oder Menge ist ungültig.")
    try:
        types = await resolve_type_ids([name.strip()])
    except httpx.HTTPError as exc:
        raise HTTPException(502, "EVE-Item konnte momentan nicht über ESI gesucht werden.") from exc
    type_id = types.get(name.strip())
    if type_id is None:
        raise HTTPException(404, f"Kein EVE-Item mit dem exakten Namen „{name.strip()}“ gefunden.")
    storage.add_watchlist_item(watchlist_id, type_id, name.strip(), quantity)
    return RedirectResponse(f"/marketwatcher?watchlist_id={watchlist_id}", status_code=303)


@app.post("/marketwatcher/import")
async def import_marketwatcher_fitting(
    request: Request,
    watchlist_id: int = Form(...),
    fitting: str = Form(...),
):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    if not storage.get_watchlist(account_id, watchlist_id):
        raise HTTPException(404, "Liste nicht gefunden.")
    if len(fitting) > 100_000:
        raise HTTPException(413, "Das EFT-Fitting ist zu groß.")
    counts: Counter[str] = Counter()
    for line in fitting.splitlines():
        value = line.strip()
        if (
            not value
            or value.startswith(("[", "#"))
            or value.casefold() in {"drones in bay", "cargo", "cargo bay", "fighters"}
        ):
            continue
        quantity = 1
        match = re.search(r"\s+[x×]\s*(\d+)$", value, re.IGNORECASE)
        if match:
            quantity = int(match.group(1))
            value = value[: match.start()].strip()
        if not 1 <= quantity <= 1_000_000:
            raise HTTPException(400, "Eine EFT-Itemmenge liegt außerhalb des erlaubten Bereichs.")
        item_names = [part.strip() for part in value.split(",", 1)]
        for index, item_name in enumerate(item_names):
            if item_name and not item_name.isdecimal():
                counts[item_name] += quantity if index == len(item_names) - 1 else 1
    if not counts or len(counts) > 100:
        raise HTTPException(400, "Das EFT-Fitting enthält keine oder zu viele Items.")
    try:
        type_ids = await resolve_type_ids(list(counts))
    except httpx.HTTPError as exc:
        raise HTTPException(502, "EFT-Items konnten momentan nicht über ESI gesucht werden.") from exc
    missing = [name for name in counts if name not in type_ids]
    if missing:
        raise HTTPException(422, f"Nicht in EVE gefunden: {', '.join(missing[:10])}")
    for name, quantity in counts.items():
        storage.add_watchlist_item(watchlist_id, type_ids[name], name, quantity)
    return RedirectResponse(f"/marketwatcher?watchlist_id={watchlist_id}", status_code=303)


@app.post("/marketwatcher/items/{item_id}/delete")
def delete_marketwatcher_item(request: Request, item_id: int, watchlist_id: int = Form(...)):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    if not storage.get_watchlist(account_id, watchlist_id):
        raise HTTPException(404, "Liste nicht gefunden.")
    if not storage.remove_watchlist_item(watchlist_id, item_id):
        raise HTTPException(404, "Item nicht gefunden.")
    return RedirectResponse(f"/marketwatcher?watchlist_id={watchlist_id}", status_code=303)


@app.post("/marketwatcher/refresh")
async def refresh_marketwatcher_route(
    request: Request,
    watchlist_id: int = Form(...),
):
    account_id, _ = require_account(request)
    require_module(request, "marketwatcher")
    _, watchlist, locations = marketwatcher_context(account_id, watchlist_id)
    try:
        await refresh_marketwatcher(watchlist, locations)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Mindestens ein Marktstandort konnte nicht abgefragt werden.") from exc
    except ValueError as exc:
        raise HTTPException(502, "Marktdaten konnten nicht vollständig gelesen werden.") from exc
    return RedirectResponse(f"/marketwatcher?watchlist_id={watchlist_id}", status_code=303)


def empty_filter_as_none(value: object) -> object:
    return None if value == "" else value


OptionalAssetFilter = Annotated[
    int | None, Query(gt=0), BeforeValidator(empty_filter_as_none)
]


@app.get("/bpo-bib")
async def bpo_bib_page(
    request: Request,
    q: str = Query("", max_length=100),
    group: str = Query("", max_length=100),
    tab: str = Query("own"),
):
    account_id, character_id = require_account(request)
    require_module(request, "bpo-bib")
    character = storage.get_character(character_id)
    own = []
    inventory_error = None
    location_warning = None
    has_blueprint_scope = "esi-characters.read_blueprints.v1" in character["scopes"]
    if has_blueprint_scope:
        try:
            inventory, sde_data = await asyncio.gather(
                _character_blueprints(character_id),
                load_sde(),
            )
            own_records = blueprint_records(inventory, sde_data)
            asset_inventory = []
            if own_records and "esi-assets.read_assets.v1" in character["scopes"]:
                try:
                    asset_inventory = await _character_assets(character_id)
                except (httpx.HTTPError, RuntimeError, ValueError):
                    location_warning = (
                        "Blueprint-Orte konnten geladen werden, Containerdetails sind momentan "
                        "nicht über ESI erreichbar."
                    )
            elif own_records:
                location_warning = (
                    "Für Container-Namen wird zusätzlich esi-assets.read_assets.v1 benötigt. "
                    "Aktuell werden die direkt verfügbaren Standorte angezeigt."
                )
            asset_by_id = {int(item["item_id"]): item for item in asset_inventory}
            container_type_ids = set()
            container_item_ids = set()
            root_ids = set()
            for record in own_records:
                asset = asset_by_id.get(int(record["item_id"]))
                parent_id = asset.get("location_id") if asset else record.get("location_id")
                seen = {int(record["item_id"])}
                while parent_id is not None and int(parent_id) in asset_by_id:
                    parent_id = int(parent_id)
                    if parent_id in seen:
                        break
                    seen.add(parent_id)
                    parent = asset_by_id[parent_id]
                    container_item_ids.add(parent_id)
                    container_type_ids.add(int(parent["type_id"]))
                    parent_id = parent.get("location_id")
                if parent_id is not None:
                    root_ids.add(int(parent_id))
            location_names = {
                int(item["location_id"]): item["name"]
                for item in storage.list_locations()
            }
            names = {}
            container_names = {}
            try:
                async with ESIClient(character_id) as esi:
                    names = await resolve_names(
                        esi, container_type_ids | {item for item in root_ids if item < 1_000_000_000_000}
                    )
                    for offset in range(0, len(container_item_ids), 1000):
                        chunk = sorted(container_item_ids)[offset : offset + 1000]
                        resolved = await esi.post(
                            f"/characters/{character_id}/assets/names/",
                            json=chunk,
                        )
                        container_names.update(
                            {int(item["item_id"]): item["name"] for item in resolved}
                        )
                    for location_id, name in names.items():
                        if location_id in root_ids:
                            location_names[location_id] = name
                    if "esi-universe.read_structures.v1" in character["scopes"]:
                        semaphore = asyncio.Semaphore(5)

                        async def resolve_structure(location_id: int) -> tuple[int, str | None]:
                            try:
                                async with semaphore:
                                    data = await esi.get(f"/universe/structures/{location_id}/")
                                return location_id, data.get("name")
                            except httpx.HTTPStatusError as exc:
                                if exc.response.status_code in {403, 404}:
                                    return location_id, None
                                raise

                        structures = await asyncio.gather(
                            *(
                                resolve_structure(location_id)
                                for location_id in root_ids
                                if location_id >= 1_000_000_000_000
                                and location_id not in location_names
                            )
                        )
                        location_names.update(
                            {location_id: name for location_id, name in structures if name}
                        )
            except (httpx.HTTPError, RuntimeError, ValueError):
                if not location_warning:
                    location_warning = "Einige Blueprint-Standorte konnten nicht über ESI aufgelöst werden."
            own_records = blueprint_locations(
                own_records, asset_inventory, names, location_names, container_names
            )
            storage.sync_blueprint_library(character_id, own_records)
            own = storage.blueprint_library(character_id)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError) as exc:
            inventory_error = (
                "Der eigene Blueprint-Bestand konnte nicht aktualisiert werden. "
                "Die zuletzt gespeicherten Freigaben bleiben sichtbar."
            )
            own = storage.blueprint_library(character_id)
    else:
        own = storage.blueprint_library(character_id)

    all_shared = storage.shared_blueprint_library()
    shared = [item for item in all_shared if item["account_id"] != account_id]
    search = q.strip().casefold()
    selected_group = group.strip()

    def matches(item: dict) -> bool:
        search_match = not search or search in item["type_name"].casefold()
        if search and item.get("character_name"):
            search_match = search_match or search in item["character_name"].casefold()
        return search_match and (not selected_group or item["group_name"] == selected_group)

    own = [item for item in own if matches(item)]
    shared = [item for item in shared if matches(item)]
    groups = sorted(
        {item["group_name"] for item in storage.blueprint_library(character_id)}
        | {item["group_name"] for item in all_shared},
        key=str.casefold,
    )
    return render(
        request,
        "bpo_bib.html",
        own=own,
        shared=shared,
        groups=groups,
        selected_group=selected_group,
        selected_tab=tab if tab in {"own", "shared"} else "own",
        q=q.strip(),
        has_blueprint_scope=has_blueprint_scope,
        inventory_error=inventory_error,
        location_warning=location_warning,
    )


async def _character_assets(character_id: int) -> list[dict]:
    async with ESIClient(character_id) as esi:
        return await paginated_list(esi, f"/characters/{character_id}/assets/")


async def _character_blueprints(character_id: int) -> list[dict]:
    async with ESIClient(character_id) as esi:
        return await paginated_list(esi, f"/characters/{character_id}/blueprints/")


@app.post("/bpo-bib/share")
async def update_blueprint_share(
    request: Request,
    item_id: int = Form(...),
    action: str = Form(...),
):
    _, character_id = require_account(request)
    require_module(request, "bpo-bib")
    if action not in {"share", "unshare"} or item_id <= 0:
        raise HTTPException(400, "Ungültige Freigabe-Aktion.")
    character = storage.get_character(character_id)
    if "esi-characters.read_blueprints.v1" not in character["scopes"]:
        raise HTTPException(403, "Für die Blueprint-Bibliothek wird esi-characters.read_blueprints.v1 benötigt.")
    try:
        inventory, sde_data = await asyncio.gather(
            _character_blueprints(character_id),
            load_sde(),
        )
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(502, "Blueprint-Bestand konnte nicht geprüft werden.") from exc
    records = blueprint_records(inventory, sde_data)
    storage.sync_blueprint_library(character_id, records)
    if not any(item["item_id"] == item_id for item in records):
        raise HTTPException(404, "Blueprint gehört nicht mehr zu diesem Charakter.")
    if not storage.set_blueprint_shared(character_id, item_id, action == "share"):
        raise HTTPException(404, "Blueprint nicht gefunden.")
    return RedirectResponse("/bpo-bib", status_code=303)


@app.get("/assets")
async def assets_page(
    request: Request,
    q: str = Query("", max_length=100),
    station: OptionalAssetFilter = None,
    market: OptionalAssetFilter = None,
    page: int = Query(1, ge=1),
):
    _, character_id = require_account(request)
    require_module(request, "assets")
    character = storage.get_character(character_id)
    locations = storage.list_locations()
    home_markets = [location for location in locations if not location["is_default"]]
    chosen_market = next((location for location in home_markets if location["id"] == market), None)
    if market is not None and chosen_market is None:
        raise HTTPException(400, "Marktstandort nicht gefunden.")
    context = {
        "needs_scopes": "esi-assets.read_assets.v1" not in character["scopes"],
        "home_markets": home_markets,
        "market": market,
        "q": q.strip(),
        "station": station,
        "stations": [],
        "assets": [],
        "current_page": 1,
        "pages": 1,
        "count": 0,
    }
    if context["needs_scopes"]:
        return render(request, "assets.html", **context)
    try:
        async with ESIClient(character_id) as esi:
            inventory = await paginated_list(esi, f"/characters/{character_id}/assets/")
            item_ids = {item["item_id"] for item in inventory}
            root_ids = {
                item["location_id"]
                for item in inventory
                if item["location_id"] not in item_ids
            }
            public_ids = {item["type_id"] for item in inventory}
            public_ids.update(identifier for identifier in root_ids if identifier < 1_000_000_000_000)
            names = await resolve_names(esi, public_ids)
            location_names = {
                identifier: names[identifier] for identifier in root_ids if identifier in names
            }
            location_names.update(
                {location["location_id"]: location["name"] for location in locations}
            )
            semaphore = asyncio.Semaphore(5)

            async def resolve_structure(identifier: int) -> tuple[int, str | None]:
                if "esi-universe.read_structures.v1" not in character["scopes"]:
                    return identifier, None
                try:
                    async with semaphore:
                        structure = await esi.get(f"/universe/structures/{identifier}/")
                    return identifier, structure.get("name")
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in {403, 404}:
                        return identifier, None
                    raise

            unresolved_structures = [
                identifier for identifier in root_ids
                if identifier >= 1_000_000_000_000 and identifier not in location_names
            ]
            for identifier, name in await asyncio.gather(
                *(resolve_structure(identifier) for identifier in unresolved_structures)
            ):
                if name:
                    location_names[identifier] = name
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        raise HTTPException(502, "Assets konnten nicht über ESI geladen werden.") from exc

    rows = assemble_assets(inventory, names, location_names)
    stations = {row["location_id"]: row["location_name"] for row in rows}
    filtered = [
        row for row in rows
        if (station is None or row["location_id"] == station)
        and (not q.strip() or q.strip().casefold() in row["name"].casefold())
    ]
    filtered.sort(key=lambda row: (row["name"].casefold(), row["location_name"].casefold(), row["item_id"]))
    pages = max(1, (len(filtered) + 19) // 20)
    page = min(page, pages)
    visible = filtered[(page - 1) * 20:page * 20]
    type_ids = {row["type_id"] for row in visible if not row["is_blueprint_copy"]}
    if type_ids:
        async with ESIClient() as esi:
            blueprint_categories = await blueprint_types(esi, type_ids)
        for row in visible:
            if not row["is_blueprint_copy"]:
                row["is_blueprint_original"] = blueprint_categories.get(row["type_id"])
    context.update(
        stations=sorted(stations.items(), key=lambda item: item[1].casefold()),
        assets=visible,
        current_page=page,
        pages=pages,
        count=len(filtered),
    )
    return render(request, "assets.html", **context)


@app.get("/assets/prices")
async def assets_prices(
    request: Request,
    type_ids: str = Query(..., max_length=240),
    market: int | None = Query(None, gt=0),
):
    require_account(request)
    require_module(request, "assets")
    try:
        ids = list(dict.fromkeys(int(value) for value in type_ids.split(",")))
        if not ids or len(ids) > 20 or any(identifier <= 0 for identifier in ids):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(400, "Ungültige Gegenstands-IDs.") from exc
    locations = storage.list_locations()
    jita = next((location for location in locations if location["is_default"]), None)
    home = next(
        (location for location in locations if location["id"] == market and not location["is_default"]),
        None,
    )
    if jita is None or (market is not None and home is None):
        raise HTTPException(400, "Marktstandort nicht gefunden.")
    async def prices_for(location: dict) -> dict[int, dict]:
        try:
            return await get_sell_prices(location, ids)
        except (httpx.HTTPError, ValueError, RuntimeError, PermissionError) as exc:
            return {
                type_id: {"lowest_sell": None, "error": str(exc) or "Marktdaten nicht erreichbar"}
                for type_id in ids
            }

    results = await asyncio.gather(
        *(prices_for(location) for location in ([jita, home] if home else [jita]))
    )
    return {
        str(type_id): {
            "jita": results[0][type_id],
            "home": results[1][type_id] if home else None,
        }
        for type_id in ids
    }


async def account_assets(account_id: int) -> tuple[dict[int, int], list[str]]:
    characters = storage.list_characters(account_id)
    stock: dict[int, int] = {}
    missing: list[str] = []
    for character in characters:
        if "esi-assets.read_assets.v1" not in character["scopes"]:
            missing.append(character["name"])
            continue
        async with ESIClient(character["id"]) as esi:
            response = await esi.request(
                "GET",
                f"/characters/{character['id']}/assets/",
                params={"page": 1},
            )
            assets = response.json()
            try:
                pages = max(1, int(response.headers.get("X-Pages", "1")))
            except ValueError as exc:
                raise ValueError("ESI lieferte eine ungültige Asset-Seitenanzahl.") from exc
            if pages > 50:
                raise ValueError("Der Assetbestand enthält mehr als 50 ESI-Seiten.")
            if pages > 1:
                others = await asyncio.gather(
                    *[
                        esi.get(
                            f"/characters/{character['id']}/assets/",
                            params={"page": page},
                        )
                        for page in range(2, pages + 1)
                    ]
                )
                for page in others:
                    assets.extend(page)
        for asset in assets:
            stock[asset["type_id"]] = stock.get(asset["type_id"], 0) + int(
                asset.get("quantity", 0)
            )
    return stock, missing


async def character_skill_levels(character_id: int) -> dict[int, int] | None:
    character = storage.get_character(character_id)
    if not character or "esi-skills.read_skills.v1" not in character["scopes"]:
        return None
    async with ESIClient(character_id) as esi:
        data = await esi.get(f"/characters/{character_id}/skills/")
    return {
        item["skill_id"]: int(item.get("active_skill_level", 0))
        for item in data.get("skills", [])
    }


@app.get("/industry")
def industry_page(request: Request):
    require_account(request)
    require_module(request, "industry")
    return render(
        request,
        "industry.html",
        result=None,
        form_data={},
        error=None,
        stock_warning=None,
        skill_note=None,
        decryptors=list(DECRYPTORS),
    )


REACTION_DEFAULTS = {
    "runs": "1", "hub": "jita", "material_bonus": "0", "system_cost_index": "5",
    "facility_tax": "0.25", "reactions_skill": "5", "input_side": "sell", "output_side": "sell",
}


def _bounded_number(raw: str, label: str, low: float, high: float) -> float:
    try:
        value = float(str(raw).strip().replace(",", "."))
    except ValueError as exc:
        raise ValueError(f"Bitte eine gültige Zahl für {label} eingeben.") from exc
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{label} muss zwischen {low:g} und {high:g} liegen.")
    return value


@app.get("/reaction-browser")
async def reaction_browser(request: Request):
    require_account(request)
    require_module(request, "reaction-browser")
    form = {key: request.query_params.get(key, default)[:20] for key, default in REACTION_DEFAULTS.items()}
    rows, error, price_note = None, None, None
    if request.query_params.get("calculate"):
        try:
            if form["hub"] not in reaction_service.HUBS:
                raise ValueError("Unbekannter Handelsknoten.")
            if form["input_side"] not in reaction_service.PRICE_SIDES or form["output_side"] not in reaction_service.PRICE_SIDES:
                raise ValueError("Unbekannte Preisbasis.")
            runs = int(_bounded_number(form["runs"], "Läufe", 1, 10000))
            material_bonus = _bounded_number(form["material_bonus"], "Material-Bonus", 0, 10)
            system_cost_index = _bounded_number(form["system_cost_index"], "Systemkostenindex", 0, 100)
            facility_tax = _bounded_number(form["facility_tax"], "Anlagensteuer", 0, 50)
            skill = int(_bounded_number(form["reactions_skill"], "Reactions-Skill", 0, 5))
            recipes, (types, groups) = await asyncio.gather(manufacturing_recipes(), type_catalog())
            reactions = reaction_service.build_reactions(recipes, types, groups)
            type_ids = sorted({r["product_id"] for r in reactions} | {m["type_id"] for r in reactions for m in r["materials"]})
            hub = reaction_service.HUBS[form["hub"]]
            (prices, price_note), adjusted = await asyncio.gather(
                hub_prices(hub, type_ids), get_adjusted_prices(set(type_ids))
            )
            rows = reaction_service.calculate(
                reactions, prices, adjusted,
                runs=runs, material_bonus=material_bonus, system_cost_index=system_cost_index,
                facility_tax=facility_tax, time_factor=skill_time_factor(9, {45746: skill}),
                input_side=form["input_side"], output_side=form["output_side"],
            )
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            error = str(exc) or "SDE- oder Marktdaten sind momentan nicht erreichbar."
    return render(
        request, "reaction_browser.html", form=form, rows=rows, error=error, price_note=price_note,
        hubs=reaction_service.HUBS,
    )


@app.get("/refinery")
def refinery_page(request: Request):
    require_account(request)
    require_module(request, "refinery")
    return render(request, "refinery.html", inventory="", yield_percent="70", result=None, error=None)


@app.post("/refinery/calculate")
async def refinery_calculate(request: Request, inventory: str = Form(""), yield_percent: str = Form("70")):
    require_account(request)
    require_module(request, "refinery")
    result, error = None, None
    try:
        if len(yield_percent) > 20:
            raise ValueError("Die Refinery-Ausbeute ist zu lang.")
        try:
            percentage = Decimal(yield_percent.strip().replace(",", "."))
        except InvalidOperation as exc:
            raise ValueError("Bitte eine gültige Refinery-Ausbeute eingeben.") from exc
        if not percentage.is_finite() or not 0 <= percentage <= 100:
            raise ValueError("Die Refinery-Ausbeute muss zwischen 0 und 100 % liegen.")
        entries, errors = parse_inventory(inventory)
        if not entries:
            raise ValueError("Bitte mindestens eine gültige Zeile mit Name und Menge einfügen. " + " ".join(errors))
        sde, materials = await asyncio.gather(load_sde(), load_reprocessing_materials())
        result = calculate_refinery(entries, sde["invTypes"], materials, percentage)
        result["errors"] = errors + result["errors"]
        ids = sorted({row["type_id"] for row in result["inputs"] + result["outputs"] if row.get("processed", row["quantity"]) > 0})
        try:
            prices = await station_order_prices(
                {"kind": "station", "region_id": 10000002, "location_id": 60003760}, ids
            ) if ids else {}
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            prices = {}
            result["market_error"] = str(exc) or "Jita-Marktdaten sind nicht erreichbar."
        apply_refinery_prices(result, prices)
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
        error = str(exc) or "SDE- oder Marktdaten sind momentan nicht erreichbar."
    return render(request, "refinery.html", inventory=inventory, yield_percent=yield_percent, result=result, error=error)


@app.post("/industry/calculate")
async def calculate_industry(
    request: Request,
    product_name: str = Form(...),
    runs: int = Form(1),
    production_type: str = Form("manufacturing"),
    product_me: float = Form(0),
    product_te: float = Form(0),
    component_me: float = Form(0),
    component_te: float = Form(0),
    structure_material_bonus: float = Form(0),
    structure_time_bonus: float = Form(0),
    rig_material_bonus: float = Form(0),
    rig_time_bonus: float = Form(0),
    system_cost_index: float = Form(0),
    cost_bonus: float = Form(0),
    tax_rate: float = Form(0.25),
    security: str = Form("high"),
    build_components: bool = Form(False),
    include_stock: bool = Form(False),
    skill_mode: str = Form("character"),
    invention: bool = Form(False),
    decryptor: str = Form(""),
):
    account_id, character_id = require_account(request)
    require_module(request, "industry")
    form_data = {
        "product_name": product_name,
        "runs": runs,
        "production_type": production_type,
        "product_me": product_me,
        "product_te": product_te,
        "component_me": component_me,
        "component_te": component_te,
        "structure_material_bonus": structure_material_bonus,
        "structure_time_bonus": structure_time_bonus,
        "rig_material_bonus": rig_material_bonus,
        "rig_time_bonus": rig_time_bonus,
        "system_cost_index": system_cost_index,
        "cost_bonus": cost_bonus,
        "tax_rate": tax_rate,
        "security": security,
        "build_components": build_components,
        "include_stock": include_stock,
        "skill_mode": skill_mode,
        "invention": invention,
        "decryptor": decryptor,
    }
    percentages = (
        product_me,
        product_te,
        component_me,
        component_te,
        structure_material_bonus,
        structure_time_bonus,
        rig_material_bonus,
        rig_time_bonus,
        system_cost_index,
        cost_bonus,
        tax_rate,
    )
    if not product_name.strip() or len(product_name) > 120 or not 1 <= runs <= 10000:
        raise HTTPException(400, "Produkt oder Laufanzahl ist ungültig.")
    if not all(math.isfinite(value) for value in percentages):
        raise HTTPException(400, "Bonus- und Kostenwerte müssen gültige Zahlen sein.")
    if any(value < 0 or value > 100 for value in percentages):
        raise HTTPException(400, "Prozentwerte müssen zwischen 0 und 100 liegen.")
    if skill_mode not in {"character", "max", "none"} or (
        decryptor and decryptor not in DECRYPTORS
    ):
        raise HTTPException(400, "Skill-Modus oder Decryptor ist ungültig.")
    if production_type not in {"manufacturing", "reaction"} or security not in {
        "high",
        "low",
        "null",
    }:
        raise HTTPException(400, "Produktionsart oder Sicherheitsklasse ist ungültig.")
    try:
        ids = await resolve_type_ids([product_name.strip()])
        product_id = ids.get(product_name.strip())
        if product_id is None:
            raise HTTPException(404, "EVE-Produkt mit diesem exakten Namen wurde nicht gefunden.")
        types, group_names = await type_catalog()
        recipes = await manufacturing_recipes()
        activity_id = 9 if production_type == "reaction" else 1
        if not any(item["activity_id"] == activity_id for item in recipes.get(product_id, [])):
            raise HTTPException(404, "Für dieses Produkt wurde kein passendes SDE-Rezept gefunden.")
        security_factor = {"high": 0.5, "low": 0.75, "null": 1.0}[security]
        skill_note = None
        if skill_mode == "max":
            levels = {skill_id: 5 for skill_id in types}
        elif skill_mode == "none":
            levels = {}
        else:
            levels = await character_skill_levels(character_id)
            if levels is None:
                levels = {}
                skill_note = (
                    "Dem gewählten Charakter fehlt esi-skills.read_skills.v1; "
                    "Skills werden als Level 0 angenommen."
                )
        invention_plan = None
        if invention:
            if activity_id != 1:
                raise HTTPException(400, "Erfindung ist nur bei Herstellung möglich.")
            blueprint_ids = {
                item["blueprint_id"]
                for item in recipes[product_id]
                if item["activity_id"] == 1
            }
            options = await invention_recipes()
            option = next(
                (
                    options[blueprint_id][0]
                    for blueprint_id in sorted(blueprint_ids)
                    if blueprint_id in options
                ),
                None,
            )
            if option is None:
                raise HTTPException(404, "Für dieses Produkt gibt es keine Erfindung (kein T2-Blueprint).")
            invention_plan = plan_invention(option, levels, decryptor, types)
            product_me, product_te = invention_plan["me"], invention_plan["te"]
            form_data["product_me"], form_data["product_te"] = product_me, product_te
        result = create_plan(
            product_id,
            runs,
            recipes,
            types,
            group_names,
            activity_id,
            build_components,
            product_me,
            product_te,
            component_me,
            component_te,
            structure_material_bonus,
            structure_time_bonus,
            rig_material_bonus,
            rig_time_bonus,
            security_factor,
            system_cost_index,
            cost_bonus,
            tax_rate,
            {},
            skill_time_factor(activity_id, levels),
        )
        result["skill_time_factor"] = skill_time_factor(activity_id, levels)
        jita = next(item for item in storage.list_locations() if item["is_default"])
        price_type_ids = {item["type_id"] for item in result["materials"]}
        price_type_ids.add(product_id)
        decryptor_id = None
        if invention_plan:
            if decryptor:
                decryptor_id = next(
                    (
                        type_id
                        for type_id, row in types.items()
                        if field(row, "typeName") == decryptor
                    ),
                    None,
                )
                if decryptor_id is None:
                    raise ValueError("Decryptor nicht in der SDE gefunden.")
                price_type_ids.add(decryptor_id)
            price_type_ids.update(item["type_id"] for item in invention_plan["materials"])
        adjusted_type_ids = price_type_ids | {
            item["type_id"] for item in result["eiv_items"]
        }
        adjusted = await get_adjusted_prices(adjusted_type_ids)
        for item in result["eiv_items"]:
            item["adjusted_price"] = adjusted.get(item["type_id"])
        if all(item["adjusted_price"] is not None for item in result["eiv_items"]):
            eiv = sum(
                item["quantity"] * item["adjusted_price"]
                for item in result["eiv_items"]
            )
            result["job_cost"] = eiv * (
                system_cost_index / 100 * (1 - cost_bonus / 100)
                + tax_rate / 100
                + 0.04
            )
        semaphore = asyncio.Semaphore(8)

        async def priced(type_id: int):
            async with semaphore:
                return type_id, await get_market_quote(jita, type_id)

        quotes = dict(
            await asyncio.gather(*(priced(type_id) for type_id in price_type_ids))
        )
        stock, missing_stock_scopes = ({}, [])
        if include_stock:
            stock, missing_stock_scopes = await account_assets(account_id)
        result = apply_market_and_stock(result, quotes, stock, adjusted)
        if invention_plan:
            product_recipe = next(
                item for item in recipes[product_id] if item["activity_id"] == 1
            )
            names = {
                type_id: field(row, "typeName", default=f"Item {type_id}")
                for type_id, row in types.items()
                if type_id in price_type_ids
            }
            result = apply_invention(
                result,
                invention_plan,
                names,
                quotes,
                adjusted,
                product_recipe["materials"],
                decryptor_id,
                system_cost_index,
                cost_bonus,
                tax_rate,
            )
        result["steps"].sort(key=lambda step: step["depth"])
        result["sequential_seconds"] = int(result["sequential_seconds"])
        result["critical_seconds"] = int(result["critical_seconds"])
    except HTTPException:
        raise
    except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
        raise HTTPException(
            502,
            "Produktionsplan konnte nicht berechnet werden. SDE-/ESI-Erreichbarkeit und Datensatz prüfen.",
        ) from exc
    stock_warning = (
        "Asset-Scope fehlt bei: " + ", ".join(missing_stock_scopes)
        if missing_stock_scopes
        else None
    )
    return render(
        request,
        "industry.html",
        result=result,
        form_data=form_data,
        error=None,
        stock_warning=stock_warning,
        skill_note=skill_note,
        decryptors=list(DECRYPTORS),
    )


async def pi_products() -> list[dict]:
    try:
        types, _ = await type_catalog()
        return product_catalog(await planetary_recipes(), types)
    except (httpx.HTTPError, OSError, ValueError, KeyError):
        return []


async def colony_overview(character_id: int) -> dict:
    character = storage.get_character(character_id)
    info = {"has_scope": PLANET_SCOPE in character["scopes"], "colonies": [], "error": None}
    if not info["has_scope"]:
        return info
    try:
        async with ESIClient(character_id) as esi:
            colonies = await load_colonies(esi, character_id)

            async def safe(call, default):
                try:
                    return await call
                except (httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError):
                    return default

            ids = {c["system_id"] for c in colonies if c["system_id"]}
            ids |= {e["product_type_id"] for c in colonies for e in c["extractors"] if e["product_type_id"]}

            async def planet(pid: int) -> tuple[int, str]:
                data = await safe(esi.get(f"/universe/planets/{pid}/"), {})
                return pid, data.get("name", f"Planet {pid}")

            async def schematic(sid: int) -> tuple[int, str, int | None]:
                data = await safe(esi.get(f"/universe/schematics/{sid}/"), {})
                return sid, data.get("schematic_name", f"Schema {sid}"), data.get("cycle_time")

            schematic_ids = {sid for c in colonies for sid in c["factories"]}
            type_ids = {p["type_id"] for c in colonies for p in c.get("storage_pins", []) if p["type_id"]}
            type_ids |= {tid for c in colonies for p in c.get("storage_pins", []) for tid in p["contents"]}

            async def type_info(tid: int) -> tuple[int, dict]:
                return tid, await safe(esi.get(f"/universe/types/{tid}/"), {})
            names, planet_names, schematic_pairs, type_pairs = await asyncio.gather(
                safe(resolve_names(esi, ids), {}),
                asyncio.gather(*(planet(c["planet_id"]) for c in colonies)),
                asyncio.gather(*(schematic(sid) for sid in schematic_ids)),
                asyncio.gather(*(type_info(tid) for tid in type_ids)),
            )
            type_data = dict(type_pairs)
            names.update(dict(planet_names))
            schematic_names = {sid: name for sid, name, _ in schematic_pairs}
            cycle_times = {sid: cycle for sid, _, cycle in schematic_pairs if cycle}
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        info["error"] = (
            "ESI verweigert den Zugriff (HTTP 403). Der Token enthält den Planeten-Scope nicht – bitte den Charakter neu anmelden und die Berechtigung bestätigen."
            if status in {401, 403}
            else f"ESI-Fehler beim Laden der Kolonien (HTTP {status})."
        )
        return info
    except (httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError) as exc:
        info["error"] = f"Die Kolonien konnten nicht aus ESI geladen werden ({type(exc).__name__}: {exc})."
        return info
    for colony in colonies:
        colony["planet_name"] = names.get(colony["planet_id"], f"Planet {colony['planet_id']}")
        colony["system_name"] = names.get(colony["system_id"], "")
        for extractor in colony["extractors"]:
            extractor["product"] = names.get(extractor["product_type_id"], "Unbekannt")
        colony["factory_rings"] = factory_rings(colony, cycle_times, schematic_names)
        colony["storage"] = storage_fill(colony, type_data)
        colony["factory_list"] = [
            {"name": schematic_names.get(sid, f"Schema {sid}"), "count": count}
            for sid, count in colony["factories"].items()
        ]
    info["colonies"] = colonies
    return info


@app.get("/planetary-industry")
async def planetary_industry_page(request: Request, tab: str = Query("colonies"), planet: int = Query(0)):
    _, character_id = require_account(request)
    require_module(request, "planetary-industry")
    locations = storage.list_locations()
    selected_tab = tab if tab in {"colonies", "calc"} else "colonies"
    overview = await colony_overview(character_id) if selected_tab == "colonies" else {"has_scope": True, "colonies": [], "error": None}
    colonies = overview["colonies"]
    focus = next((c for c in colonies if c["planet_id"] == planet), colonies[0] if colonies else None)
    return render(
        request,
        "planetary_industry.html",
        selected_tab=selected_tab,
        overview=overview,
        focus=focus,
        result=None,
        form_data={
            "location_ids": [
                location["id"] for location in locations if location["is_default"]
            ]
        },
        error=None,
        locations=locations,
        products=await pi_products(),
    )


@app.post("/planetary-industry/calculate")
async def calculate_planetary_industry(
    request: Request,
    product_name: str = Form(...),
    quantity: int = Form(1),
    buy_level: int = Form(1),
    location_ids: list[int] = Form([]),
):
    require_account(request)
    require_module(request, "planetary-industry")
    form_data = {
        "product_name": product_name,
        "quantity": quantity,
        "buy_level": buy_level,
        "location_ids": location_ids,
    }
    if not product_name.strip() or len(product_name) > 120 or not 1 <= quantity <= 1_000_000:
        raise HTTPException(400, "PI-Produkt oder Menge ist ungültig.")
    if not 0 <= buy_level <= 3:
        raise HTTPException(400, "Einkaufsstufe muss zwischen P0 und P3 liegen.")
    locations = storage.list_locations()
    selected_ids = set(location_ids)
    if not selected_ids:
        selected_ids = {next(item["id"] for item in locations if item["is_default"])}
    form_data["location_ids"] = sorted(selected_ids)
    selected_locations = [
        location for location in locations if location["id"] in selected_ids
    ]
    if len(selected_locations) != len(selected_ids):
        raise HTTPException(400, "Mindestens ein gewählter Standort wurde nicht gefunden.")
    try:
        ids = await resolve_type_ids([product_name.strip()])
        product_id = ids.get(product_name.strip())
        if product_id is None:
            raise HTTPException(404, "PI-Produkt mit diesem exakten Namen wurde nicht gefunden.")
        types, group_names = await type_catalog()
        recipes = await planetary_recipes()
        if product_id not in recipes:
            raise HTTPException(404, "Für dieses Produkt wurde kein PI-Schema gefunden.")
        plan = create_planetary_plan(
            product_id,
            quantity,
            buy_level,
            recipes,
            types,
            group_names,
        )
        raw_plan = create_planetary_plan(
            product_id, quantity, 0, recipes, types, group_names
        )
        type_ids = {item["type_id"] for item in plan["tree"]}
        type_ids |= {item["type_id"] for item in raw_plan["tree"]}
        type_ids.add(product_id)
        semaphore = asyncio.Semaphore(8)

        async def quote_at(location: dict, type_id: int) -> tuple[int, dict]:
            async with semaphore:
                return type_id, await get_market_quote(location, type_id)

        location_results = []
        for location in selected_locations:
            quotes = dict(
                await asyncio.gather(
                    *(quote_at(location, type_id) for type_id in type_ids)
                )
            )
            summary = add_location_prices(plan, quotes)
            location_results.append(
                {
                    "location": location,
                    "summary": summary,
                    "quotes": quotes,
                }
            )
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
        raise HTTPException(
            502,
            "PI-Produktionskette konnte nicht berechnet werden. SDE-/ESI-Erreichbarkeit und Datensatz prüfen.",
        ) from exc
    return render(
        request,
        "planetary_industry.html",
        selected_tab="calc",
        overview={"has_scope": True, "colonies": [], "error": None},
        focus=None,
        result={
            "plan": plan,
            "locations": location_results,
            "analysis": analyze_planetary(plan, location_results, recipes, raw_plan),
        },
        form_data=form_data,
        error=None,
        locations=locations,
        products=await pi_products(),
    )


@app.get("/admin/login")
def admin_login_page(request: Request):
    if request.session.get("is_admin"):
        return RedirectResponse("/admin", status_code=303)
    return render(
        request,
        "admin_login.html",
        error=None,
        oidc_enabled=bool(OIDC_ISSUER and OIDC_CLIENT_ID and OIDC_CLIENT_SECRET),
    )


@app.get("/admin/oidc/login")
async def admin_oidc_login(request: Request):
    if not OIDC_ISSUER or not OIDC_CLIENT_ID or not OIDC_CLIENT_SECRET:
        raise HTTPException(503, "Authentik/OIDC ist nicht vollständig konfiguriert.")
    if not OIDC_ISSUER.startswith("https://"):
        raise HTTPException(503, "OIDC_ISSUER muss HTTPS verwenden.")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(f"{OIDC_ISSUER}/.well-known/openid-configuration")
            response.raise_for_status()
            discovery = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Authentik-OIDC-Konfiguration konnte nicht geladen werden.") from exc
    if discovery.get("issuer", "").rstrip("/") != OIDC_ISSUER:
        raise HTTPException(502, "Authentik hat einen abweichenden OIDC-Issuer gemeldet.")
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    request.session["oidc_state"] = state
    request.session["oidc_nonce"] = nonce
    redirect_uri = f"{os.getenv('PUBLIC_URL', '').rstrip('/')}/admin/oidc/callback"
    query = urlencode(
        {
            "response_type": "code",
            "client_id": OIDC_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "scope": "openid profile",
            "state": state,
            "nonce": nonce,
        }
    )
    return RedirectResponse(f"{discovery['authorization_endpoint']}?{query}", status_code=302)


@app.get("/admin/oidc/callback")
async def admin_oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    expected_state = request.session.pop("oidc_state", None)
    expected_nonce = request.session.pop("oidc_nonce", None)
    if not state or not expected_state or not hmac.compare_digest(state, expected_state):
        raise HTTPException(400, "Ungültige oder abgelaufene OIDC-Anmeldung.")
    if error or not code:
        raise HTTPException(400, "Authentik hat die Anmeldung abgebrochen.")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            discovery_response = await client.get(
                f"{OIDC_ISSUER}/.well-known/openid-configuration"
            )
            discovery_response.raise_for_status()
            discovery = discovery_response.json()
            token_response = await client.post(
                discovery["token_endpoint"],
                auth=(OIDC_CLIENT_ID, OIDC_CLIENT_SECRET),
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": f"{os.getenv('PUBLIC_URL', '').rstrip('/')}/admin/oidc/callback",
                },
            )
            token_response.raise_for_status()
            id_token = token_response.json()["id_token"]
            jwks_response = await client.get(discovery["jwks_uri"])
            jwks_response.raise_for_status()
            jwks = jwks_response.json()["keys"]
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") not in {"RS256", "ES256"}:
            raise jwt.InvalidTokenError("Unsupported signing algorithm")
        key_data = next(key for key in jwks if key.get("kid") == header.get("kid"))
        signing_key = jwt.PyJWK.from_dict(key_data).key
        claims = jwt.decode(
            id_token,
            signing_key,
            algorithms=["RS256", "ES256"],
            audience=OIDC_CLIENT_ID,
            issuer=discovery["issuer"],
        )
    except (httpx.HTTPError, KeyError, ValueError, StopIteration, jwt.PyJWTError) as exc:
        raise HTTPException(502, "Authentik-OIDC-Anmeldung konnte nicht verifiziert werden.") from exc
    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not expected_nonce or not hmac.compare_digest(nonce, expected_nonce):
        raise HTTPException(403, "Authentik-OIDC-Nonce stimmt nicht überein.")
    required_group = os.getenv("OIDC_ADMIN_GROUP")
    groups = claims.get("groups", [])
    if required_group and (not isinstance(groups, list) or required_group not in groups):
        raise HTTPException(403, "Dein Authentik-Konto ist nicht in der Admin-Gruppe.")
    request.session["is_admin"] = True
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/login")
def admin_login(request: Request, password: str = Form(...)):
    expected = os.getenv("ADMIN_PASSWORD", "")
    if not expected or expected == "bitte-aendern" or not hmac.compare_digest(password, expected):
        return render(
            request,
            "admin_login.html",
            error="Anmeldung fehlgeschlagen.",
            oidc_enabled=bool(OIDC_ISSUER and OIDC_CLIENT_ID and OIDC_CLIENT_SECRET),
        )
    request.session["is_admin"] = True
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/logout")
def admin_logout(request: Request):
    request.session.pop("is_admin", None)
    return RedirectResponse("/", status_code=303)


@app.get("/admin")
def admin(request: Request):
    require_admin(request)
    settings = {
        key: storage.get_setting(key)
        for key in ("motd", "map_height", "map_width", "killfeed_regions", "killfeed_count")
    }
    return render(
        request,
        "admin.html",
        settings=settings,
        module_details=MODULE_DETAILS,
        locations=storage.list_locations(),
        modules=storage.list_modules(),
        account_access=storage.list_accounts_with_modules(),
        error=request.query_params.get("error"),
    )


@app.post("/admin/settings")
def update_settings(
    request: Request,
    motd: str = Form(""),
    map_height: int = Form(420),
    map_width: int = Form(100),
    killfeed_regions: str = Form(""),
    killfeed_count: int = Form(15),
):
    require_admin(request)
    if len(motd) > 1000 or not 250 <= map_height <= 1200 or not 40 <= map_width <= 100:
        raise HTTPException(400, "Einstellung außerhalb des erlaubten Wertebereichs.")
    if not 5 <= killfeed_count <= 50:
        raise HTTPException(400, "Die Anzahl der Killfeed-Einträge muss zwischen 5 und 50 liegen.")
    for key, value in {
        "motd": motd.strip(),
        "map_height": str(map_height),
        "map_width": str(map_width),
        "killfeed_regions": ",".join(
            item.strip() for item in killfeed_regions.split(",") if item.strip()
        ),
        "killfeed_count": str(killfeed_count),
    }.items():
        storage.set_setting(key, value)
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/modules")
def update_modules(request: Request, enabled: list[str] = Form([])):
    require_admin(request)
    unknown = set(enabled) - set(MODULE_DETAILS)
    if unknown:
        raise HTTPException(400, "Unbekanntes Modul.")
    for name in MODULE_DETAILS:
        storage.set_module(name, name in enabled)
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/accounts/{account_id}/modules")
def update_account_modules(
    request: Request, account_id: int, modules: list[str] = Form([])
):
    require_admin(request)
    if set(modules) - set(MODULE_DETAILS):
        raise HTTPException(400, "Unbekanntes Modul.")
    if not storage.set_account_modules(account_id, set(modules)):
        raise HTTPException(404, "Account nicht gefunden.")
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/locations")
async def create_location(
    request: Request,
    name: str = Form(...),
    location_id: str = Form(...),
    kind: str = Form(...),
    character_id: str = Form(""),
):
    require_admin(request)
    if kind not in {"station", "structure"} or not name.strip():
        raise HTTPException(400, "Standortdaten sind ungültig.")
    identifier = location_id.strip()
    if identifier.isdecimal():
        resolved_id = int(identifier)
    elif kind == "station":
        try:
            async with ESIClient() as esi:
                matches = await esi.post("/universe/ids/", json=[identifier])
        except httpx.HTTPError as exc:
            raise HTTPException(502, "Stationsname konnte nicht über ESI aufgelöst werden.") from exc
        candidates = [
            item
            for item in matches.get("stations", [])
            if item["name"].casefold() == identifier.casefold()
        ]
        if len(candidates) != 1:
            raise HTTPException(404, "NPC-Station mit diesem exakten Namen wurde nicht gefunden.")
        resolved_id = candidates[0]["id"]
    else:
        raise HTTPException(400, "Eine Structure muss mit ihrer numerischen ID eingetragen werden.")
    if resolved_id < 1:
        raise HTTPException(400, "Stations-/Structure-ID ist ungültig.")
    if kind == "station":
        character_id = ""
    elif not character_id.strip().isdigit() or not storage.get_character(int(character_id)):
        raise HTTPException(400, "Für eine Structure muss ein angemeldeter Charakter gewählt werden.")
    try:
        storage.add_location(
            name.strip(), resolved_id, kind, int(character_id) if character_id else None
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Diese Stations-/Structure-ID ist bereits eingetragen.") from exc
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/locations/{location_pk}/delete")
def remove_location(request: Request, location_pk: int):
    require_admin(request)
    if not storage.delete_location(location_pk):
        raise HTTPException(404, "Standort nicht gefunden.")
    return RedirectResponse("/admin", status_code=303)


@app.get("/api/kills")
async def kills(
    regions: str | None = None,
    limit: int | None = Query(None, ge=5, le=50),
    system_id: int | None = Query(None, ge=30000000, le=32000000),
):
    selected_regions = (
        [value.strip() for value in regions.split(",") if value.strip()]
        if regions is not None
        else [
            value.strip()
            for value in storage.get_setting("killfeed_regions").split(",")
            if value.strip()
        ]
    )
    try:
        return await get_kills(
            regions=selected_regions,
            limit=limit or int(storage.get_setting("killfeed_count", "15")),
            system_id=system_id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Killfeed momentan nicht erreichbar.") from exc


@app.get("/api/map")
async def map_api():
    try:
        return await get_map_data()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Kartendaten momentan nicht erreichbar.") from exc


@app.get("/incursions")
async def incursions_page(request: Request):
    require_module(request, "incursions")
    try:
        data = await get_incursions()
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Incursion-Daten sind momentan nicht über ESI erreichbar.") from exc
    return render(request, "incursions.html", incursions=data)


@app.get("/api/incursions")
async def incursions_api():
    require_module(request, "incursions")
    try:
        return await get_incursions()
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Incursion-Daten sind momentan nicht über ESI erreichbar.") from exc


@app.get("/health")
def health():
    return {"status": "ok"}
