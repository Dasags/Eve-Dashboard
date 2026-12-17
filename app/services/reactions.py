"""Reaction Browser: Profitabilität aller Reaktionsformeln aus dem SDE berechnen."""

import math

from app.services.sde import as_int, field

REACTION_ACTIVITY_ID = 9
SCC_SURCHARGE = 0.04

# Formel-Gruppen im SDE → angezeigte Kategorie
CATEGORY_BY_GROUP = {
    "Composite Reaction Formulas": "Composite",
    "Molecular-Forged Reaction Formulas": "Composite",
    "Biochemical Reaction Formulas": "Biochemical",
    "Hybrid Reaction Formulas": "Hybrid",
}

# Große Handelsknoten (NPC-Stationen) für die Preisauswahl
HUBS = {
    "jita": {"label": "Jita 4-4 (The Forge)", "location_id": 60003760, "region_id": 10000002},
    "amarr": {"label": "Amarr VIII (Domain)", "location_id": 60008494, "region_id": 10000043},
    "dodixie": {"label": "Dodixie IX-19 (Sinq Laison)", "location_id": 60011866, "region_id": 10000032},
    "rens": {"label": "Rens VI-8 (Heimatar)", "location_id": 60004588, "region_id": 10000030},
    "hek": {"label": "Hek VIII-12 (Metropolis)", "location_id": 60005686, "region_id": 10000042},
}
PRICE_SIDES = {"sell": "lowest_sell", "buy": "highest_buy"}


def build_reactions(recipes: dict[int, list[dict]], types: dict[int, dict], groups: dict[int, str]) -> list[dict]:
    """Alle veröffentlichten Reaktionsformeln mit Kategorie und Komplexität."""
    reaction_products = {
        product_id
        for product_id, options in recipes.items()
        if any(option["activity_id"] == REACTION_ACTIVITY_ID for option in options)
    }
    reactions = []
    for product_id, options in recipes.items():
        for recipe in options:
            if recipe["activity_id"] != REACTION_ACTIVITY_ID:
                continue
            formula = types.get(recipe["blueprint_id"])
            product = types.get(product_id)
            if not formula or not product or field(formula, "published") == "0" or field(product, "published") == "0":
                continue
            group_name = groups.get(as_int(formula, "groupID"), "")
            materials = [
                {**material, "name": field(types.get(material["type_id"], {}), "typeName") or str(material["type_id"])}
                for material in recipe["materials"]
            ]
            complex_inputs = any(material["type_id"] in reaction_products for material in materials)
            reactions.append(
                {
                    "blueprint_id": recipe["blueprint_id"],
                    "product_id": product_id,
                    "name": field(product, "typeName") or str(product_id),
                    "category": CATEGORY_BY_GROUP.get(group_name, "Sonstige"),
                    "complexity": "complex" if complex_inputs else "intermediate",
                    "output_quantity": recipe["output_quantity"],
                    "time_seconds": recipe["time_seconds"],
                    "materials": materials,
                }
            )
    return sorted(reactions, key=lambda item: item["name"])


def required_quantity(base: int, runs: int, material_bonus: float) -> int:
    """EVE-Formel: mindestens 1 je Lauf, Bonus wird auf die Gesamtmenge angewendet."""
    return max(runs, math.ceil(round(base * runs * (1 - material_bonus / 100), 2)))


def calculate(
    reactions: list[dict],
    prices: dict[int, dict],
    adjusted: dict[int, float],
    *,
    runs: int,
    material_bonus: float,
    system_cost_index: float,
    facility_tax: float,
    time_factor: float,
    input_side: str,
    output_side: str,
) -> list[dict]:
    input_key, output_key = PRICE_SIDES[input_side], PRICE_SIDES[output_side]
    rows = []
    for reaction in reactions:
        missing = []
        input_cost = 0.0
        estimated_value = 0.0
        for material in reaction["materials"]:
            quantity = required_quantity(material["quantity"], runs, material_bonus)
            price = prices.get(material["type_id"], {}).get(input_key)
            if price is None:
                missing.append(material["name"])
            else:
                input_cost += price * quantity
            # Geschätzter Inputwert (EIV) nutzt ESI-adjusted-prices ohne Materialbonus
            estimated_value += adjusted.get(material["type_id"], 0.0) * material["quantity"] * runs
        output_quantity = reaction["output_quantity"] * runs
        output_price = prices.get(reaction["product_id"], {}).get(output_key)
        if output_price is None:
            missing.append(reaction["name"])
        job_cost = estimated_value * (system_cost_index / 100 + facility_tax / 100)
        scc_fee = estimated_value * SCC_SURCHARGE
        hours = reaction["time_seconds"] * runs * time_factor / 3600
        complete = not missing
        output_value = output_price * output_quantity if output_price is not None else None
        profit = output_value - input_cost - job_cost - scc_fee if complete else None
        total_cost = input_cost + job_cost + scc_fee
        rows.append(
            {
                **reaction,
                "runs": runs,
                "output_total": output_quantity,
                "input_cost": input_cost if not any(name != reaction["name"] for name in missing) else None,
                "output_value": output_value,
                "job_cost": job_cost,
                "scc_fee": scc_fee,
                "profit": profit,
                "profit_per_unit": profit / output_quantity if profit is not None and output_quantity else None,
                "margin": profit / total_cost * 100 if profit is not None and total_cost > 0 else None,
                "hours": hours,
                "profit_per_hour": profit / hours if profit is not None and hours > 0 else None,
                "missing": missing,
            }
        )
    return sorted(rows, key=lambda row: (row["profit"] is None, -(row["profit"] or 0)))
