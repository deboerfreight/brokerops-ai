"""
Workflow: Carrier Search & Scoring

Search FMCSA for carriers, score them, and persist to Carrier_Master.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Any, Optional

from app.fmcsa import (
    search_carriers as fmcsa_search,
    get_carrier_details,
    get_carrier_by_mc,
    score_carrier,
    detect_equipment_types,
    detect_specialties,
)
from app.sheets import (
    get_carrier_v2,
    get_carrier_v2_by_dot,
    get_all_carriers_v2,
    insert_carrier_v2,
    update_carrier_v2,
    ensure_carrier_master_tab,
)

_tab_ensured = False

logger = logging.getLogger("brokerops.workflows.carrier_search")


def _carrier_to_sheet_row(carrier: dict[str, Any], score_result: dict[str, Any]) -> dict[str, Any]:
    """Convert an FMCSA carrier + score into a Carrier_Master row dict."""
    equip_types = detect_equipment_types(carrier)
    specialties = detect_specialties(carrier)
    today = date.today().isoformat()

    return {
        "MC_Number": carrier.get("MC_Number", ""),
        "DOT_Number": carrier.get("DOT_Number", ""),
        "Legal_Name": carrier.get("Legal_Name", ""),
        "DBA": carrier.get("DBA", ""),
        "Contact_Name": "",
        "Contact_Email": "",
        "Contact_Phone": carrier.get("Phone", ""),
        "City": carrier.get("City", ""),
        "State": carrier.get("State", ""),
        "Zip": carrier.get("Zip", ""),
        "Authority_Status": carrier.get("Authority_Status", ""),
        "Authority_Date": carrier.get("Authority_Date", ""),
        "Authority_Age_Months": str(_authority_age_months(carrier.get("Authority_Date", ""))),
        "Insurance_Liability": str(carrier.get("Insurance_Liability", 0)),
        "Insurance_Cargo": str(carrier.get("Insurance_Cargo", 0)),
        "Insurance_Verified": "",
        "Safety_Rating": carrier.get("Safety_Rating", ""),
        "Vehicle_OOS_Rate": str(carrier.get("Vehicle_OOS_Rate", 0)),
        "Driver_OOS_Rate": str(carrier.get("Driver_OOS_Rate", 0)),
        "Power_Units": str(carrier.get("Power_Units", 0)),
        "Driver_Count": str(carrier.get("Driver_Count", 0)),
        "Equipment_Types": ",".join(equip_types),
        "Specialties": ",".join(specialties),
        "Lanes_Served": "",
        "Broker_Friendly": "",
        "COI_On_File": "",
        "Carrier_Score": str(score_result["score"]),
        "Last_Contacted": "",
        "Outreach_Status": "NEW",
        "Outreach_Sequence_Step": "0",
        "Rate_Competitiveness": "",
        "Notes": "",
        "Created_Date": today,
        "Last_Updated": today,
    }


def _authority_age_months(date_str: str) -> int:
    from datetime import datetime
    if not date_str:
        return 0
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%d-%b-%Y"):
        try:
            auth = datetime.strptime(date_str, fmt).date()
            today = date.today()
            return (today.year - auth.year) * 12 + (today.month - auth.month)
        except ValueError:
            continue
    return 0


def search_and_score(
    city: str,
    state: str,
    radius_miles: int = 50,
    equipment_type: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    Search FMCSA for carriers, filter, score, persist to Carrier_Master.

    Returns top N carriers sorted by score (highest first).
    """
    global _tab_ensured
    if not _tab_ensured:
        try:
            ensure_carrier_master_tab()
            _tab_ensured = True
        except Exception as e:
            logger.warning("Could not ensure Carrier_Master tab: %s", e)

    raw_carriers = fmcsa_search(city, state, radius_miles, equipment_type, limit=limit * 3)
    logger.info("FMCSA returned %d raw carriers for %s, %s", len(raw_carriers), city, state)

    # Load all existing carriers once to avoid per-carrier Sheets reads
    all_existing = get_all_carriers_v2()
    existing_by_mc: dict[str, dict] = {}
    existing_by_dot: dict[str, dict] = {}
    for c in all_existing:
        mc_key = c.get("MC_Number", "").strip()
        dot_key = c.get("DOT_Number", "").strip()
        if mc_key:
            existing_by_mc[mc_key] = c
        if dot_key:
            existing_by_dot[dot_key] = c
    logger.info("Loaded %d existing carriers from Carrier_Master", len(all_existing))

    scored: list[dict[str, Any]] = []

    for carrier in raw_carriers:
        result = score_carrier(carrier)

        if result["disqualified"]:
            logger.debug("Disqualified %s: %s",
                         carrier.get("DOT_Number"), result["disqualify_reasons"])
            continue

        mc = carrier.get("MC_Number", "")
        dot = carrier.get("DOT_Number", "")
        row = _carrier_to_sheet_row(carrier, result)

        # Check if carrier already exists via in-memory lookup
        existing = None
        if mc:
            existing = existing_by_mc.get(mc)
        if not existing and dot:
            existing = existing_by_dot.get(dot)

        if existing:
            # Update score and FMCSA data, preserve outreach fields
            updates = {
                "Carrier_Score": str(result["score"]),
                "Authority_Status": row["Authority_Status"],
                "Insurance_Liability": row["Insurance_Liability"],
                "Insurance_Cargo": row["Insurance_Cargo"],
                "Safety_Rating": row["Safety_Rating"],
                "Vehicle_OOS_Rate": row["Vehicle_OOS_Rate"],
                "Driver_OOS_Rate": row["Driver_OOS_Rate"],
                "Power_Units": row["Power_Units"],
                "Driver_Count": row["Driver_Count"],
                "Equipment_Types": row["Equipment_Types"],
                "Specialties": row["Specialties"],
            }
            if row.get("Contact_Phone"):
                updates["Contact_Phone"] = row["Contact_Phone"]
            update_carrier_v2(existing["MC_Number"], updates)
            logger.info("Updated existing carrier %s (score: %d)", mc or dot, result["score"])
            # Merge existing data for the response
            row.update({k: existing[k] for k in (
                "Outreach_Status", "Last_Contacted", "Lanes_Served",
                "Contact_Name", "Contact_Email", "Notes",
            ) if existing.get(k)})
        else:
            # Insert new carrier
            try:
                insert_carrier_v2(row)
                logger.info("Inserted new carrier %s (score: %d)", mc or dot, result["score"])
            except Exception as e:
                logger.error("Failed to insert carrier %s: %s", mc or dot, e)

        scored.append({
            **row,
            "score_breakdown": result["breakdown"],
        })

    # Sort by score descending
    scored.sort(key=lambda c: int(c.get("Carrier_Score", "0") or "0"), reverse=True)
    return scored[:limit]


def search_by_lane(
    origin_city: str,
    origin_state: str,
    dest_city: str,
    dest_state: str,
    equipment_type: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    Search for carriers that serve a specific lane (origin -> destination).

    Searches both ends and prefers carriers appearing in both results.
    """
    origin_results = search_and_score(
        origin_city, origin_state,
        equipment_type=equipment_type, limit=limit * 2,
    )
    dest_results = search_and_score(
        dest_city, dest_state,
        equipment_type=equipment_type, limit=limit * 2,
    )

    # Index by MC or DOT for merging
    def _key(c: dict) -> str:
        return c.get("MC_Number") or c.get("DOT_Number", "")

    origin_keys = {_key(c) for c in origin_results}
    dest_keys = {_key(c) for c in dest_results}
    both_keys = origin_keys & dest_keys

    # Build merged list: carriers in both searches first, then the rest
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []

    # Carriers near both origin and destination (likely run this lane)
    all_by_key = {_key(c): c for c in origin_results + dest_results}
    for key in both_keys:
        if key and key not in seen:
            carrier = all_by_key[key]
            carrier["lane_match"] = "BOTH"
            merged.append(carrier)
            seen.add(key)

    # Remaining carriers from origin
    for c in origin_results:
        key = _key(c)
        if key and key not in seen:
            c["lane_match"] = "ORIGIN"
            merged.append(c)
            seen.add(key)

    # Remaining carriers from destination
    for c in dest_results:
        key = _key(c)
        if key and key not in seen:
            c["lane_match"] = "DESTINATION"
            merged.append(c)
            seen.add(key)

    # Sort: BOTH first, then by score
    lane_priority = {"BOTH": 0, "ORIGIN": 1, "DESTINATION": 2}
    merged.sort(key=lambda c: (
        lane_priority.get(c.get("lane_match", ""), 9),
        -int(c.get("Carrier_Score", "0") or "0"),
    ))

    return merged[:limit]


def get_carrier_profile(mc_number: str) -> dict[str, Any] | None:
    """
    Get a carrier profile: check Carrier_Master first, fall back to FMCSA live lookup.
    """
    # Check local sheet first
    existing = get_carrier_v2(mc_number)
    if existing:
        return existing

    # Live FMCSA lookup
    carrier = get_carrier_by_mc(mc_number)
    if not carrier:
        return None

    result = score_carrier(carrier)
    row = _carrier_to_sheet_row(carrier, result)

    if not result["disqualified"]:
        try:
            insert_carrier_v2(row)
        except Exception as e:
            logger.warning("Could not persist carrier %s: %s", mc_number, e)

    row["score_breakdown"] = result.get("breakdown", {})
    row["disqualified"] = result["disqualified"]
    row["disqualify_reasons"] = result.get("disqualify_reasons", [])
    return row
