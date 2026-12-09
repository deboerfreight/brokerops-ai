"""
BrokerOps AI -- FMCSA Census API integration.

Provides carrier search, detail retrieval, scoring, and equipment
classification using the FMCSA QC (Query Central) web services.
"""
from __future__ import annotations

import csv
import io
import logging
import time
from datetime import date, datetime
from typing import Any, Optional

import httpx

from app.config import get_settings

logger = logging.getLogger("brokerops.fmcsa")

# ── Simple TTL cache ────────────────────────────────────────────────────────

_cache: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 3600  # 1 hour


def _cache_get(key: str) -> Any | None:
    entry = _cache.get(key)
    if entry and time.time() - entry[0] < _CACHE_TTL:
        return entry[1]
    return None


def _cache_set(key: str, value: Any) -> None:
    _cache[key] = (time.time(), value)


# ── FMCSA API helpers ──────────────────────────────────────────────────────

def _fmcsa_get(path: str, params: dict | None = None) -> dict | list | None:
    """Make a GET request to the FMCSA QC API. Returns parsed JSON or None."""
    settings = get_settings()
    if not settings.FMCSA_API_KEY:
        logger.error("FMCSA_API_KEY not configured")
        return None

    url = f"{settings.FMCSA_API_BASE_URL}{path}"
    query = {"webKey": settings.FMCSA_API_KEY}
    if params:
        query.update(params)

    try:
        resp = httpx.get(url, params=query, timeout=30.0)
        if resp.status_code != 200:
            logger.warning("FMCSA API %s returned %d: %s", path, resp.status_code, resp.text[:300])
            return None
        return resp.json()
    except Exception as e:
        logger.error("FMCSA API request failed for %s: %s", path, e)
        return None


def _extract_carrier(raw: dict) -> dict[str, Any]:
    """Normalise a raw FMCSA carrier record into our standard dict."""
    c = raw.get("carrier") or raw

    # carrierOperation can be a nested object or a string
    carrier_op = c.get("carrierOperation", "")
    if isinstance(carrier_op, dict):
        carrier_op = carrier_op.get("carrierOperationDesc", "") or carrier_op.get("carrierOperationCode", "")

    return {
        "DOT_Number": str(c.get("dotNumber", "")),
        "MC_Number": "",  # MC not in carrier object; set from docket-numbers or search context
        "Legal_Name": c.get("legalName", "") or "",
        "DBA": c.get("dbaName", "") or "",
        "Phone": c.get("phone", "") or "",
        "City": c.get("phyCity", "") or "",
        "State": c.get("phyState", "") or "",
        "Zip": c.get("phyZipcode", "") or "",
        "Authority_Status": _map_status(c.get("statusCode", "")),
        "Authority_Date": c.get("mcs150FormDate", "") or "",
        "Power_Units": int(c.get("totalPowerUnits") or 0),
        "Driver_Count": int(c.get("totalDrivers") or 0),
        "Safety_Rating": c.get("safetyRating", "") or "",
        "Safety_Rating_Date": c.get("safetyRatingDate", "") or "",
        "Vehicle_OOS_Rate": _safe_float(c.get("vehicleOosRate")),
        "Driver_OOS_Rate": _safe_float(c.get("driverOosRate")),
        "Vehicle_OOS_Inspections": int(c.get("vehicleOosInsp") or 0),
        "Driver_OOS_Inspections": int(c.get("driverOosInsp") or 0),
        "Vehicle_Inspections": int(c.get("vehicleInsp") or 0),
        "Driver_Inspections": int(c.get("driverInsp") or 0),
        "Carrier_Operation": carrier_op,
        "Cargo_Carried": "",  # requires separate /cargo-carried call
        "OOS_Order": c.get("oosDate") is not None,
        "Insurance_Liability": _safe_int(c.get("bipdInsuranceOnFile")),
        "Insurance_Cargo": _safe_int(c.get("cargoInsuranceOnFile")),
        "Insurance_Required": _safe_int(c.get("bipdInsuranceRequired")),
        "Allowed_To_Operate": c.get("allowedToOperate", "") or "",
        "Common_Authority": c.get("commonAuthorityStatus", "") or "",
        "Contract_Authority": c.get("contractAuthorityStatus", "") or "",
        "Broker_Authority": c.get("brokerAuthorityStatus", "") or "",
    }


def _map_status(code: str) -> str:
    status_map = {
        "A": "ACTIVE",
        "N": "NOT_AUTHORIZED",
        "R": "REVOKED",
        "S": "SUSPENDED",
        "C": "CONDITIONAL",
    }
    return status_map.get(str(code).upper(), code)


def _safe_float(val) -> float:
    try:
        return float(val) if val else 0.0
    except (ValueError, TypeError):
        return 0.0


def _safe_int(val) -> int:
    try:
        return int(float(val)) if val and str(val).strip() not in ("u", "n", "") else 0
    except (ValueError, TypeError):
        return 0


# ── Per-carrier enrichment ──────────────────────────────────────────────────

def _scrape_safer_phone(dot_number: str) -> str:
    """Scrape phone number from FMCSA SAFER Company Snapshot page."""
    import re
    try:
        url = f"https://safer.fmcsa.dot.gov/query.asp"
        params = {
            "searchtype": "ANY",
            "query_type": "queryCarrierSnapshot",
            "query_param": "USDOT",
            "query_string": dot_number,
        }
        resp = httpx.get(url, params=params, timeout=15.0)
        if resp.status_code != 200:
            return ""
        matches = re.findall(
            r'Phone.*?(\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4})',
            resp.text, re.DOTALL,
        )
        return matches[0].strip() if matches else ""
    except Exception as e:
        logger.debug("SAFER phone scrape failed for DOT %s: %s", dot_number, e)
        return ""


def enrich_carrier(carrier: dict[str, Any]) -> dict[str, Any]:
    """
    Enrich a carrier with data from the FMCSA detail endpoints:
      - /docket-numbers  → MC number
      - /cargo-carried   → cargo types for equipment detection
      - /authority       → authority status & type
      - SAFER snapshot   → phone number
      - Insurance values converted from thousands to dollars

    Modifies and returns the carrier dict in-place.
    """
    dot = carrier.get("DOT_Number", "")
    if not dot:
        return carrier

    cache_key = f"enriched:{dot}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # 1. Docket numbers → MC number
    if not carrier.get("MC_Number"):
        docket_data = _fmcsa_get(f"/carriers/{dot}/docket-numbers")
        if docket_data:
            dockets = docket_data.get("content") or []
            for d in dockets:
                prefix = d.get("prefix", "")
                num = d.get("docketNumber", "")
                if prefix == "MC" and num:
                    carrier["MC_Number"] = f"MC-{num}"
                    break

    # 2. Cargo carried → equipment types
    cargo_data = _fmcsa_get(f"/carriers/{dot}/cargo-carried")
    if cargo_data:
        cargo_list = cargo_data.get("content") or []
        descriptions = [c.get("cargoClassDesc", "") for c in cargo_list]
        carrier["Cargo_Carried"] = ", ".join(descriptions)

    # 3. Authority details
    auth_data = _fmcsa_get(f"/carriers/{dot}/authority")
    if auth_data:
        auth_list = auth_data.get("content") or []
        for a in auth_list:
            auth = a.get("carrierAuthority", {})
            common = auth.get("commonAuthorityStatus", "")
            contract = auth.get("contractAuthorityStatus", "")
            # If common or contract authority is Active, carrier is authorized
            if common == "A" or contract == "A":
                carrier["Authority_Status"] = "ACTIVE"
            elif common == "N" and contract == "N":
                carrier["Authority_Status"] = "NOT_AUTHORIZED"

    # 4. Phone number from SAFER snapshot
    if not carrier.get("Phone"):
        carrier["Phone"] = _scrape_safer_phone(dot)

    # 5. Insurance: FMCSA reports in thousands
    # bipdInsuranceOnFile=1000 means $1,000,000
    ins_liab = carrier.get("Insurance_Liability", 0)
    ins_cargo = carrier.get("Insurance_Cargo", 0)
    if ins_liab and ins_liab < 100_000:
        carrier["Insurance_Liability"] = ins_liab * 1000
    if ins_cargo and ins_cargo < 100_000:
        carrier["Insurance_Cargo"] = ins_cargo * 1000

    _cache_set(cache_key, carrier)
    return carrier


# ── Public API ─────────────────────────────────────────────────────────────

def search_carriers(
    city: str,
    state: str,
    radius_miles: int = 50,
    equipment_type: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """
    Search FMCSA Census API for carriers near a city/state.

    The FMCSA QC API only supports name-based search, so we search using
    the city name and common carrier keywords, then filter by state.
    """
    cache_key = f"search:{state}:{city}:{equipment_type}"
    cached = _cache_get(cache_key)
    if cached is not None:
        logger.info("Cache hit for carrier search %s, %s", city, state)
        return cached[:limit]

    # Search using city name and common trucking company keywords
    search_terms = [city, f"{city} trucking", f"{city} transport", f"{city} freight"]
    seen_dots: set[str] = set()
    carriers: list[dict[str, Any]] = []
    target_state = state.upper()

    for term in search_terms:
        if len(carriers) >= limit:
            break

        data = _fmcsa_get(f"/carriers/name/{term}", {
            "rows": str(min(limit * 2, 100)),
        })
        if not data:
            continue

        raw_list = data.get("content") if isinstance(data, dict) else data
        if not raw_list:
            continue

        for raw in raw_list:
            try:
                carrier = _extract_carrier(raw)
                dot = carrier.get("DOT_Number", "")
                # Deduplicate and filter by state
                if dot in seen_dots:
                    continue
                seen_dots.add(dot)
                if carrier.get("State", "").upper() != target_state:
                    continue
                # Enrich with MC number, cargo, authority, insurance
                carrier = enrich_carrier(carrier)
                carriers.append(carrier)
            except Exception as e:
                logger.warning("Failed to parse carrier record: %s", e)

    # Filter by equipment type if requested
    if equipment_type:
        carriers = [
            c for c in carriers
            if equipment_type.upper() in detect_equipment_types(c)
        ]

    _cache_set(cache_key, carriers)
    logger.info("FMCSA search returned %d carriers for %s, %s", len(carriers), city, state)
    return carriers[:limit]


def get_carrier_details(dot_number: str) -> dict[str, Any] | None:
    """Fetch full carrier profile from FMCSA by DOT number."""
    cache_key = f"dot:{dot_number}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    data = _fmcsa_get(f"/carriers/id/{dot_number}")
    if not data:
        return None

    # Response wraps in content -> carrier
    content = data.get("content") if isinstance(data, dict) else data
    if isinstance(content, list) and content:
        raw = content[0]
    elif isinstance(content, dict):
        raw = content
    else:
        raw = data

    carrier = enrich_carrier(_extract_carrier(raw))
    _cache_set(cache_key, carrier)
    return carrier


def get_carrier_by_mc(mc_number: str) -> dict[str, Any] | None:
    """Search FMCSA for a carrier by MC number."""
    # Strip MC- prefix if present
    mc_clean = mc_number.upper().replace("MC-", "").replace("MC", "").strip()
    cache_key = f"mc:{mc_clean}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    data = _fmcsa_get(f"/carriers/docket-number/{mc_clean}")
    if not data:
        return None

    content = data.get("content") if isinstance(data, dict) else data
    if not content:
        return None
    if isinstance(content, list) and content:
        raw = content[0]
    elif isinstance(content, dict):
        raw = content
    else:
        return None

    carrier = _extract_carrier(raw)
    carrier["MC_Number"] = mc_number if mc_number.upper().startswith("MC") else f"MC-{mc_clean}"
    carrier = enrich_carrier(carrier)
    _cache_set(cache_key, carrier)
    return carrier


# ── Carrier Scoring ────────────────────────────────────────────────────────

# Hard disqualifiers
_DISQUALIFIED = "DISQUALIFIED"


def score_carrier(carrier: dict[str, Any]) -> dict[str, Any]:
    """
    Score a carrier 0-100 based on weighted criteria.

    Returns:
        {
            "score": int (0-100 or -1 for disqualified),
            "disqualified": bool,
            "disqualify_reasons": [...],
            "breakdown": {criterion: points, ...},
        }
    """
    reasons: list[str] = []
    breakdown: dict[str, int] = {}

    # ── Hard disqualifiers ──
    authority = carrier.get("Authority_Status", "")
    if authority != "ACTIVE":
        reasons.append(f"Authority status: {authority} (must be ACTIVE)")

    ins_liability = carrier.get("Insurance_Liability", 0)
    ins_cargo = carrier.get("Insurance_Cargo", 0)
    if ins_liability < 1_000_000 and ins_liability > 0:
        reasons.append(f"Liability insurance ${ins_liability:,} below $1M minimum")
    if ins_cargo < 100_000 and ins_cargo > 0:
        reasons.append(f"Cargo insurance ${ins_cargo:,} below $100K minimum")

    safety = carrier.get("Safety_Rating", "")
    if safety.upper() == "UNSATISFACTORY":
        reasons.append("Safety rating: Unsatisfactory")

    if carrier.get("OOS_Order"):
        reasons.append("Active out-of-service order")

    if reasons:
        return {
            "score": -1,
            "disqualified": True,
            "disqualify_reasons": reasons,
            "breakdown": {},
        }

    # ── Operating Authority (25 pts) ──
    auth_date_str = carrier.get("Authority_Date", "")
    auth_age_months = _authority_age_months(auth_date_str)
    if auth_age_months < 18:
        breakdown["authority"] = 0
    elif auth_age_months < 36:
        breakdown["authority"] = 15
    else:
        breakdown["authority"] = 25

    # ── Insurance - Liability (20 pts) ──
    if ins_liability >= 2_000_000:
        breakdown["insurance_liability"] = 20
    elif ins_liability >= 1_000_000:
        breakdown["insurance_liability"] = 15
    else:
        # No insurance info available (0 could mean not reported)
        breakdown["insurance_liability"] = 10

    # ── Insurance - Cargo (10 pts) ──
    if ins_cargo >= 250_000:
        breakdown["insurance_cargo"] = 10
    elif ins_cargo >= 100_000:
        breakdown["insurance_cargo"] = 7
    else:
        breakdown["insurance_cargo"] = 5

    # ── Safety Rating (20 pts) ──
    safety_upper = safety.upper()
    if safety_upper == "SATISFACTORY":
        safety_pts = 20
    elif safety_upper == "CONDITIONAL":
        safety_pts = 10
    elif safety_upper in ("", "NONE", "NOT RATED"):
        safety_pts = 12  # neutral
    else:
        safety_pts = 12

    vehicle_oos = carrier.get("Vehicle_OOS_Rate", 0.0)
    driver_oos = carrier.get("Driver_OOS_Rate", 0.0)
    if vehicle_oos > 30:
        safety_pts = max(0, safety_pts - 10)
    if driver_oos > 20:
        safety_pts = max(0, safety_pts - 5)
    breakdown["safety"] = safety_pts

    # ── Fleet Size (15 pts) ──
    power_units = carrier.get("Power_Units", 0)
    if power_units >= 51:
        breakdown["fleet_size"] = 15
    elif power_units >= 21:
        breakdown["fleet_size"] = 13
    elif power_units >= 6:
        breakdown["fleet_size"] = 10
    elif power_units >= 1:
        breakdown["fleet_size"] = 5
    else:
        breakdown["fleet_size"] = 3

    # ── Complaint History (10 pts) ──
    # FMCSA API doesn't always include complaint count directly;
    # default to full points, deduct when we have data
    complaints = carrier.get("Complaint_Count", 0)
    if complaints == 0:
        breakdown["complaints"] = 10
    elif complaints <= 2:
        breakdown["complaints"] = 7
    elif complaints <= 5:
        breakdown["complaints"] = 3
    else:
        breakdown["complaints"] = 0

    total = sum(breakdown.values())
    return {
        "score": total,
        "disqualified": False,
        "disqualify_reasons": [],
        "breakdown": breakdown,
    }


def _authority_age_months(date_str: str) -> int:
    """Calculate authority age in months from a date string."""
    if not date_str:
        return 0
    try:
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%d-%b-%Y"):
            try:
                auth_date = datetime.strptime(date_str, fmt).date()
                today = date.today()
                return (today.year - auth_date.year) * 12 + (today.month - auth_date.month)
            except ValueError:
                continue
    except Exception:
        pass
    return 0


# ── Equipment Detection ────────────────────────────────────────────────────

# FMCSA cargo carried codes to our equipment types
_CARGO_EQUIPMENT_MAP = {
    "general freight": ["DRY_VAN"],
    "household goods": ["DRY_VAN"],
    "metal: sheets coils rolls": ["FLATBED"],
    "metal": ["FLATBED"],
    "motor vehicles": ["FLATBED"],
    "fresh produce": ["REEFER"],
    "refrigerated food": ["REEFER"],
    "beverages": ["DRY_VAN", "REEFER"],
    "paper products": ["DRY_VAN"],
    "utility": ["FLATBED"],
    "machinery, large objects": ["FLATBED"],
    "building materials": ["FLATBED"],
    "agricultural/farm supplies": ["FLATBED", "DRY_VAN"],
    "chemicals": ["DRY_VAN"],
    "commodities dry bulk": ["DRY_VAN"],
    "refrigerated": ["REEFER"],
    "frozen": ["REEFER"],
    "temperature controlled": ["REEFER"],
    "meat": ["REEFER"],
    "seafood": ["REEFER"],
    "lumber": ["FLATBED"],
    "logs, poles, beams, lumber": ["FLATBED"],
    "intermodal cont.": ["DRY_VAN", "FLATBED"],
    "oilfield equipment": ["FLATBED", "HOTSHOT"],
    "construction": ["FLATBED"],
}

# FMCSA operation classification to equipment types
_OPERATION_EQUIPMENT_MAP = {
    "A": ["DRY_VAN"],            # Interstate - property
    "B": ["DRY_VAN"],            # Intrastate - property
    "C": ["DRY_VAN", "REEFER"],  # Interstate - property (exempt)
    "X": ["DRY_VAN"],            # General
}


def detect_equipment_types(carrier: dict[str, Any]) -> list[str]:
    """
    Classify a carrier's equipment capabilities from FMCSA cargo/operation data.
    Returns a list of our equipment type codes.
    """
    types: set[str] = set()
    cargo = (carrier.get("Cargo_Carried") or "").lower()
    operation = carrier.get("Carrier_Operation") or ""

    # Match cargo descriptions
    for keyword, equip_list in _CARGO_EQUIPMENT_MAP.items():
        if keyword in cargo:
            types.update(equip_list)

    # Match operation classification
    for code, equip_list in _OPERATION_EQUIPMENT_MAP.items():
        if code in operation:
            types.update(equip_list)

    # Default to DRY_VAN if nothing detected
    if not types:
        types.add("DRY_VAN")

    return sorted(types)


def detect_specialties(carrier: dict[str, Any]) -> list[str]:
    """Detect carrier specialties from FMCSA data."""
    specialties: list[str] = []
    cargo = (carrier.get("Cargo_Carried") or "").lower()
    equip_types = detect_equipment_types(carrier)

    if "REEFER" in equip_types:
        specialties.append("reefer_specialist")
    if any(kw in cargo for kw in ("oversize", "heavy haul", "oilfield", "oversized")):
        specialties.append("oversize_specialist")
    if any(kw in cargo for kw in ("hazardous", "hazmat")):
        specialties.append("hazmat_certified")
    if carrier.get("Power_Units", 0) >= 50:
        specialties.append("large_fleet")

    return specialties


# ── Bulk Import ────────────────────────────────────────────────────────────

def bulk_import_snapshot(csv_path: str) -> list[dict[str, Any]]:
    """
    Parse an FMCSA SMS monthly snapshot CSV (Census file).
    Returns list of normalised carrier dicts.

    Expected columns include: DOT_NUMBER, LEGAL_NAME, DBA_NAME, PHY_CITY,
    PHY_STATE, PHY_ZIP, PHONE, TOT_PWR_UNITS, TOT_DRVRS, etc.
    """
    carriers: list[dict[str, Any]] = []
    try:
        with open(csv_path, "r", encoding="utf-8", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                carrier = {
                    "DOT_Number": row.get("DOT_NUMBER", ""),
                    "MC_Number": _format_mc_from_csv(row),
                    "Legal_Name": row.get("LEGAL_NAME", ""),
                    "DBA": row.get("DBA_NAME", ""),
                    "Phone": row.get("PHONE", ""),
                    "City": row.get("PHY_CITY", ""),
                    "State": row.get("PHY_STATE", ""),
                    "Zip": row.get("PHY_ZIP", ""),
                    "Authority_Status": _map_status(row.get("AUTH_FOR_HIRE", "")),
                    "Authority_Date": row.get("ADD_DATE", ""),
                    "Power_Units": int(row.get("TOT_PWR_UNITS") or 0),
                    "Driver_Count": int(row.get("TOT_DRVRS") or 0),
                    "Safety_Rating": row.get("SAFETY_RATING", ""),
                    "Vehicle_OOS_Rate": _safe_float(row.get("VEHICLE_OOS_RATE")),
                    "Driver_OOS_Rate": _safe_float(row.get("DRIVER_OOS_RATE")),
                    "Insurance_Liability": int(row.get("BIPD_INSURANCE") or 0),
                    "Insurance_Cargo": int(row.get("CARGO_INSURANCE") or 0),
                    "Cargo_Carried": row.get("CARGO_CARRIED", ""),
                    "Carrier_Operation": row.get("CARRIER_OPERATION", ""),
                    "OOS_Order": row.get("OOS_FLAG", "N") == "Y",
                }
                carriers.append(carrier)
    except FileNotFoundError:
        logger.error("Snapshot CSV not found: %s", csv_path)
    except Exception as e:
        logger.error("Failed to parse snapshot CSV: %s", e)

    logger.info("Bulk import parsed %d carriers from %s", len(carriers), csv_path)
    return carriers


def _format_mc_from_csv(row: dict) -> str:
    mc = row.get("MC_MX_FF_NUM", "") or row.get("ICC_DOCKET_NUMBER", "")
    if mc and not str(mc).upper().startswith("MC"):
        mc = f"MC-{mc}"
    return str(mc).strip()
