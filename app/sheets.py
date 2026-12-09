"""
BrokerOps AI – Google Sheets helpers for Carrier_Master, Load_Master, and
the idempotency / processed-message store.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Optional

from app.config import get_settings
from app.google_auth import get_sheets_service

logger = logging.getLogger("brokerops.sheets")

# ── Generic helpers ──────────────────────────────────────────────────────────

def _svc():
    return get_sheets_service().spreadsheets()


def read_range(sheet_id: str, range_: str) -> list[list[str]]:
    resp = _svc().values().get(spreadsheetId=sheet_id, range=range_).execute()
    return resp.get("values", [])


def write_range(sheet_id: str, range_: str, values: list[list], value_input: str = "USER_ENTERED"):
    _svc().values().update(
        spreadsheetId=sheet_id,
        range=range_,
        valueInputOption=value_input,
        body={"values": values},
    ).execute()


def append_row(sheet_id: str, range_: str, row: list, value_input: str = "USER_ENTERED"):
    # Find the actual last row with data to avoid appending far below
    existing = _svc().values().get(spreadsheetId=sheet_id, range=range_).execute()
    existing_rows = existing.get("values", [])
    next_row = len(existing_rows) + 1
    # Extract tab name from range (e.g., "Loads!A:AF" -> "Loads")
    tab = range_.split("!")[0] if "!" in range_ else "Sheet1"

    # Auto-expand grid if the tab doesn't have enough rows
    _ensure_grid_rows(sheet_id, tab, next_row)

    target = f"{tab}!A{next_row}"
    _svc().values().update(
        spreadsheetId=sheet_id,
        range=target,
        valueInputOption=value_input,
        body={"values": [row]},
    ).execute()


def _ensure_grid_rows(sheet_id: str, tab_name: str, needed_row: int):
    """If the tab has fewer rows than needed, expand it automatically."""
    try:
        meta = _svc().get(spreadsheetId=sheet_id).execute()
        for sheet in meta.get("sheets", []):
            if sheet["properties"]["title"] == tab_name:
                current_rows = sheet["properties"]["gridProperties"]["rowCount"]
                if current_rows < needed_row:
                    rows_to_add = max(needed_row - current_rows, 100)
                    _svc().batchUpdate(spreadsheetId=sheet_id, body={
                        "requests": [{
                            "appendDimension": {
                                "sheetId": sheet["properties"]["sheetId"],
                                "dimension": "ROWS",
                                "length": rows_to_add,
                            }
                        }]
                    }).execute()
                    logger.info("Expanded '%s' grid by %d rows (was %d, needed %d)",
                                tab_name, rows_to_add, current_rows, needed_row)
                return
    except Exception as e:
        logger.warning("Could not check/expand grid for '%s': %s", tab_name, e)


# ── Load_Master Settings tab ────────────────────────────────────────────────

def get_next_load_id() -> str:
    """Read current year + next number from Settings tab, increment, return Load_ID."""
    settings = get_settings()
    sid = settings.LOAD_MASTER_SHEET_ID
    data = read_range(sid, "Settings!B1:B2")
    current_year = int(data[0][0])
    next_num = int(data[1][0])
    load_id = f"{current_year}-{next_num:04d}"
    # Increment counter
    write_range(sid, "Settings!B2", [[next_num + 1]])
    logger.info("Generated Load_ID=%s, next counter=%d", load_id, next_num + 1)
    return load_id


def get_broker_settings() -> dict[str, str]:
    """Read broker constants from Settings tab rows 5-9."""
    settings = get_settings()
    data = read_range(settings.LOAD_MASTER_SHEET_ID, "Settings!A5:B9")
    result = {}
    for row in data:
        if len(row) >= 2:
            result[row[0].strip()] = row[1].strip()
    return result


# ── Load_Master data tab ────────────────────────────────────────────────────

LOAD_MASTER_COLUMNS = [
    "Load_ID", "Customer_Email",
    "Pickup_Date", "Pickup_Time_Window",
    "Commodity",
    "Origin_City", "Origin_State", "Origin_Zip",
    "Pickup_Business_Name", "Pickup_Contact",
    "Delivery_Date", "Delivery_Time_Window",
    "Destination_City", "Destination_State", "Destination_Zip",
    "Delivery_Business_Name", "Delivery_Contact",
    "Equipment_Type", "Weight_Lbs", "Dimensions",
    "Special_Requirements",
    "Temp_Control_Required", "Hazmat",
    "Target_Buy_Rate", "Customer_Rate",
    "Assigned_Carrier_MC",
    "Load_Status", "Approval_Status",
    "RFQ_Count", "Created_Date", "Last_Updated", "Internal_Notes",
]


def insert_load(load: dict[str, Any]) -> None:
    """Append a new load row to Load_Master."""
    row = [load.get(c, "") for c in LOAD_MASTER_COLUMNS]
    append_row(get_settings().LOAD_MASTER_SHEET_ID, "Loads!A:AF", row)
    logger.info("Inserted load %s into Load_Master", load.get("Load_ID"))


def update_load_field(load_id: str, field: str, value: Any) -> None:
    """Update a single cell for a given Load_ID in Load_Master."""
    _update_row_field(
        get_settings().LOAD_MASTER_SHEET_ID, "Loads", LOAD_MASTER_COLUMNS,
        "Load_ID", load_id, field, value
    )


def update_load_fields(load_id: str, updates: dict[str, Any]) -> None:
    """Update multiple fields for a given Load_ID."""
    for field, value in updates.items():
        update_load_field(load_id, field, value)


def get_load(load_id: str) -> Optional[dict[str, str]]:
    """Fetch a single load row by Load_ID."""
    rows = read_range(get_settings().LOAD_MASTER_SHEET_ID, "Loads!A:AF")
    if not rows:
        return None
    headers = rows[0]
    for row in rows[1:]:
        padded = row + [""] * (len(headers) - len(row))
        if padded[0] == load_id:
            return dict(zip(headers, padded))
    return None


def get_loads_by_status(status: str) -> list[dict[str, str]]:
    """Return all loads matching a given Load_Status."""
    rows = read_range(get_settings().LOAD_MASTER_SHEET_ID, "Loads!A:AF")
    if not rows:
        return []
    headers = rows[0]
    status_idx = headers.index("Load_Status") if "Load_Status" in headers else None
    if status_idx is None:
        return []
    results = []
    for row in rows[1:]:
        padded = row + [""] * (len(headers) - len(row))
        if padded[status_idx] == status:
            results.append(dict(zip(headers, padded)))
    return results


# ── Carrier_Master ───────────────────────────────────────────────────────────

CARRIER_MASTER_COLUMNS = [
    "MC_Number", "DOT_Number", "Legal_Name", "DBA_Name",
    "Primary_Email", "Primary_Phone",
    "Equipment_Type", "Preferred_Lanes", "Max_Radius_Miles",
    "Insurance_Expiration", "Auto_Liability_Coverage", "Cargo_Coverage",
    "Authority_Status", "Authority_Verified_Date", "Authority_Source",
    "Compliance_Status",
    "W9_On_File", "Active",
    "Onboarding_Status", "Last_Load_Date", "On_Time_Score", "Claims_Count",
    "Internal_Notes",
]


def get_all_carriers() -> list[dict[str, str]]:
    rows = read_range(get_settings().CARRIER_MASTER_SHEET_ID, "Sheet1!A:W")
    if not rows:
        return []
    headers = rows[0]
    return [
        dict(zip(headers, r + [""] * (len(headers) - len(r))))
        for r in rows[1:]
    ]


def get_carrier(mc_number: str) -> Optional[dict[str, str]]:
    for c in get_all_carriers():
        if c.get("MC_Number") == mc_number:
            return c
    return None


def update_carrier_field(mc_number: str, field: str, value: Any) -> None:
    _update_row_field(
        get_settings().CARRIER_MASTER_SHEET_ID, "Sheet1", CARRIER_MASTER_COLUMNS,
        "MC_Number", mc_number, field, value
    )


def update_carrier_fields(mc_number: str, updates: dict[str, Any]) -> None:
    for field, value in updates.items():
        update_carrier_field(mc_number, field, value)


def is_carrier_dispatch_eligible(carrier: dict[str, str]) -> bool:
    """Check full dispatch-eligibility rules."""
    settings = get_settings()
    today_str = date.today().isoformat()
    try:
        ins_exp = carrier.get("Insurance_Expiration", "")
        auto_liab = int(float(carrier.get("Auto_Liability_Coverage", "0") or "0"))
        cargo = int(float(carrier.get("Cargo_Coverage", "0") or "0"))
    except (ValueError, TypeError):
        return False
    return (
        carrier.get("Authority_Status") == "ACTIVE"
        and carrier.get("Compliance_Status") == "CLEAR"
        and ins_exp >= today_str
        and auto_liab >= settings.MIN_AUTO_LIABILITY
        and cargo >= settings.MIN_CARGO_COVERAGE
        and carrier.get("W9_On_File", "").upper() in ("TRUE", "YES", "1")
        and carrier.get("Active", "").upper() in ("TRUE", "YES", "1")
    )


# ── Phase 2: Carrier_Master (outreach-oriented) ────────────────────────────

CARRIER_MASTER_V2_COLUMNS = [
    "MC_Number", "DOT_Number", "Legal_Name", "DBA",
    "Contact_Name", "Contact_Email", "Contact_Phone",
    "City", "State", "Zip",
    "Authority_Status", "Authority_Date", "Authority_Age_Months",
    "Insurance_Liability", "Insurance_Cargo", "Insurance_Verified",
    "Safety_Rating", "Vehicle_OOS_Rate", "Driver_OOS_Rate",
    "Power_Units", "Driver_Count", "Equipment_Types", "Specialties", "Lanes_Served",
    "Broker_Friendly", "COI_On_File", "Carrier_Score",
    "Last_Contacted", "Outreach_Status", "Outreach_Sequence_Step",
    "Rate_Competitiveness", "Notes", "Created_Date", "Last_Updated",
]

_CM_TAB = "Carrier_Master"
_CM_RANGE = f"{_CM_TAB}!A:AH"


def _cm_sheet_id() -> str:
    return get_settings().CARRIER_MASTER_SHEET_ID


def insert_carrier_v2(fields: dict[str, Any]) -> None:
    """Append a new carrier row to the Carrier_Master (Phase 2) tab."""
    today = date.today().isoformat()
    fields.setdefault("Created_Date", today)
    fields.setdefault("Last_Updated", today)
    fields.setdefault("Outreach_Status", "NEW")
    fields.setdefault("Outreach_Sequence_Step", "0")
    row = [str(fields.get(c, "")) for c in CARRIER_MASTER_V2_COLUMNS]
    append_row(_cm_sheet_id(), _CM_RANGE, row)
    logger.info("Inserted carrier %s into Carrier_Master", fields.get("MC_Number") or fields.get("DOT_Number"))


def update_carrier_v2(mc_number: str, updates: dict[str, Any]) -> None:
    """Update fields for an existing carrier in Carrier_Master (Phase 2) tab."""
    updates["Last_Updated"] = date.today().isoformat()
    for field, value in updates.items():
        _update_row_field(
            _cm_sheet_id(), _CM_TAB, CARRIER_MASTER_V2_COLUMNS,
            "MC_Number", mc_number, field, str(value),
        )


def get_carrier_v2(mc_number: str) -> Optional[dict[str, str]]:
    """Fetch a carrier from the Carrier_Master (Phase 2) tab by MC number."""
    rows = read_range(_cm_sheet_id(), _CM_RANGE)
    if not rows:
        return None
    headers = rows[0]
    for row in rows[1:]:
        padded = row + [""] * (len(headers) - len(row))
        if padded[0] == mc_number:  # MC_Number is column A
            return dict(zip(headers, padded))
    return None


def get_carrier_v2_by_dot(dot_number: str) -> Optional[dict[str, str]]:
    """Fetch a carrier from the Carrier_Master (Phase 2) tab by DOT number."""
    rows = read_range(_cm_sheet_id(), _CM_RANGE)
    if not rows:
        return None
    headers = rows[0]
    dot_idx = headers.index("DOT_Number") if "DOT_Number" in headers else 1
    for row in rows[1:]:
        padded = row + [""] * (len(headers) - len(row))
        if padded[dot_idx] == dot_number:
            return dict(zip(headers, padded))
    return None


def get_all_carriers_v2() -> list[dict[str, str]]:
    """Read all carriers from Carrier_Master (Phase 2) tab."""
    rows = read_range(_cm_sheet_id(), _CM_RANGE)
    if not rows:
        return []
    headers = rows[0]
    return [
        dict(zip(headers, r + [""] * (len(headers) - len(r))))
        for r in rows[1:]
        if any(cell.strip() for cell in r)  # skip blank rows
    ]


def search_carriers_in_sheet(
    state: str | None = None,
    equipment_type: str | None = None,
    min_score: int | None = None,
    outreach_status: str | None = None,
) -> list[dict[str, str]]:
    """Query Carrier_Master (Phase 2) tab with optional filters."""
    all_carriers = get_all_carriers_v2()
    results = []
    for c in all_carriers:
        if state and c.get("State", "").upper() != state.upper():
            continue
        if equipment_type and equipment_type.upper() not in c.get("Equipment_Types", "").upper():
            continue
        if min_score is not None:
            try:
                if int(c.get("Carrier_Score", "0") or "0") < min_score:
                    continue
            except ValueError:
                continue
        if outreach_status and c.get("Outreach_Status", "") != outreach_status:
            continue
        results.append(c)
    return results


def get_carriers_for_outreach() -> dict[str, list[dict[str, str]]]:
    """
    Get carriers grouped by their outreach stage, ready for next action.

    Returns dict with keys:
        "new"        — Outreach_Status=NEW, need Email 1
        "follow_up_1" — CONTACTED and Last_Contacted >= 3 days ago
        "follow_up_2" — FOLLOW_UP_1 and Last_Contacted >= 4 days ago
        "mark_unresponsive" — FOLLOW_UP_2 and Last_Contacted >= 7 days ago
    """
    from datetime import datetime, timedelta
    all_carriers = get_all_carriers_v2()
    today = datetime.utcnow()

    result: dict[str, list[dict[str, str]]] = {
        "new": [],
        "follow_up_1": [],
        "follow_up_2": [],
        "mark_unresponsive": [],
    }

    for c in all_carriers:
        status = c.get("Outreach_Status", "")
        last_contacted = c.get("Last_Contacted", "")

        if status == "NEW":
            result["new"].append(c)
            continue

        if not last_contacted:
            continue

        try:
            contacted_dt = datetime.fromisoformat(last_contacted)
        except ValueError:
            continue

        days_since = (today - contacted_dt).days

        if status == "CONTACTED" and days_since >= 3:
            result["follow_up_1"].append(c)
        elif status == "FOLLOW_UP_1" and days_since >= 4:
            result["follow_up_2"].append(c)
        elif status == "FOLLOW_UP_2" and days_since >= 7:
            result["mark_unresponsive"].append(c)

    logger.info(
        "Outreach queue: %d new, %d follow_up_1, %d follow_up_2, %d mark_unresponsive",
        len(result["new"]), len(result["follow_up_1"]),
        len(result["follow_up_2"]), len(result["mark_unresponsive"]),
    )
    return result


def ensure_carrier_master_tab() -> None:
    """Create the Carrier_Master tab with headers if it doesn't exist."""
    sid = _cm_sheet_id()
    try:
        _svc().batchUpdate(spreadsheetId=sid, body={
            "requests": [{
                "addSheet": {"properties": {"title": _CM_TAB}}
            }]
        }).execute()
        logger.info("Created Carrier_Master tab")
    except Exception:
        pass  # tab already exists

    # Write header row
    try:
        existing = read_range(sid, f"{_CM_TAB}!A1:A1")
        if not existing:
            write_range(sid, f"{_CM_TAB}!A1", [CARRIER_MASTER_V2_COLUMNS])
            logger.info("Wrote Carrier_Master header row")
    except Exception as e:
        logger.warning("Could not verify/write Carrier_Master headers: %s", e)


# ── Rate_Quotes ─────────────────────────────────────────────────────────────

RATE_QUOTES_COLUMNS = [
    "Quote_ID", "MC_Number", "Carrier_Name",
    "Lane_Origin_City", "Lane_Origin_State",
    "Lane_Dest_City", "Lane_Dest_State",
    "Equipment_Type", "Rate_Per_Mile", "Flat_Rate",
    "Date_Quoted", "Valid_Until", "Source", "Notes", "Created_Date",
]

_RQ_TAB = "Rate_Quotes"
_RQ_RANGE = f"{_RQ_TAB}!A:O"

_quote_counter = 0


def insert_rate_quote(fields: dict[str, Any]) -> None:
    """Append a rate quote row to the Rate_Quotes tab."""
    global _quote_counter
    today = date.today().isoformat()
    if not fields.get("Quote_ID"):
        _quote_counter += 1
        fields["Quote_ID"] = f"RQ-{today}-{_quote_counter:04d}"
    fields.setdefault("Created_Date", today)
    fields.setdefault("Date_Quoted", today)
    row = [str(fields.get(c, "")) for c in RATE_QUOTES_COLUMNS]
    sid = get_settings().CARRIER_MASTER_SHEET_ID
    append_row(sid, _RQ_RANGE, row)
    logger.info("Inserted rate quote %s for MC %s", fields.get("Quote_ID"), fields.get("MC_Number"))


def get_rates_for_lane(
    origin_state: str,
    dest_state: str,
    equipment_type: str | None = None,
) -> list[dict[str, str]]:
    """Fetch rate quotes matching a lane (by state pair) and optional equipment type."""
    sid = get_settings().CARRIER_MASTER_SHEET_ID
    rows = read_range(sid, _RQ_RANGE)
    if not rows:
        return []
    headers = rows[0]
    results = []
    for row in rows[1:]:
        padded = row + [""] * (len(headers) - len(row))
        rec = dict(zip(headers, padded))
        if rec.get("Lane_Origin_State", "").upper() != origin_state.upper():
            continue
        if rec.get("Lane_Dest_State", "").upper() != dest_state.upper():
            continue
        if equipment_type and rec.get("Equipment_Type", "").upper() != equipment_type.upper():
            continue
        results.append(rec)
    return results


def ensure_rate_quotes_tab() -> None:
    """Create the Rate_Quotes tab with headers if it doesn't exist."""
    sid = get_settings().CARRIER_MASTER_SHEET_ID
    try:
        _svc().batchUpdate(spreadsheetId=sid, body={
            "requests": [{
                "addSheet": {"properties": {"title": _RQ_TAB}}
            }]
        }).execute()
        logger.info("Created Rate_Quotes tab")
    except Exception:
        pass
    try:
        existing = read_range(sid, f"{_RQ_TAB}!A1:A1")
        if not existing:
            write_range(sid, f"{_RQ_TAB}!A1", [RATE_QUOTES_COLUMNS])
            logger.info("Wrote Rate_Quotes header row")
    except Exception as e:
        logger.warning("Could not verify/write Rate_Quotes headers: %s", e)


# ── Processed-message idempotency store ──────────────────────────────────────

def is_message_processed(message_id: str) -> bool:
    """Check if a Gmail message ID has already been processed."""
    settings = get_settings()
    try:
        rows = read_range(settings.LOAD_MASTER_SHEET_ID, f"{settings.PROCESSED_STORE_SHEET}!A:A")
        for row in rows:
            if row and row[0] == message_id:
                return True
    except Exception:
        # Sheet tab may not exist yet; treat as not processed
        pass
    return False


def mark_message_processed(message_id: str, context: str = "") -> None:
    """Record a message ID as processed."""
    settings = get_settings()
    try:
        append_row(
            settings.LOAD_MASTER_SHEET_ID,
            f"{settings.PROCESSED_STORE_SHEET}!A:C",
            [message_id, datetime.utcnow().isoformat(), context],
        )
    except Exception:
        # If the tab doesn't exist, create it
        _ensure_processed_tab()
        append_row(
            settings.LOAD_MASTER_SHEET_ID,
            f"{settings.PROCESSED_STORE_SHEET}!A:C",
            [message_id, datetime.utcnow().isoformat(), context],
        )


def _ensure_processed_tab():
    """Create the Processed tab if it doesn't exist."""
    settings = get_settings()
    body = {
        "requests": [{
            "addSheet": {
                "properties": {"title": settings.PROCESSED_STORE_SHEET}
            }
        }]
    }
    try:
        _svc().batchUpdate(
            spreadsheetId=settings.LOAD_MASTER_SHEET_ID, body=body
        ).execute()
    except Exception:
        pass  # already exists


# ── Internal helper ──────────────────────────────────────────────────────────

def _update_row_field(
    sheet_id: str, tab: str, columns: list[str],
    key_col: str, key_val: str, field: str, value: Any,
) -> None:
    """Find a row by key column value and update a specific field."""
    rows = read_range(sheet_id, f"{tab}!A:AZ")
    if not rows:
        return
    headers = rows[0]
    key_idx = headers.index(key_col)
    field_idx = headers.index(field)
    col_letter = chr(ord("A") + field_idx) if field_idx < 26 else f"A{chr(ord('A') + field_idx - 26)}"
    for i, row in enumerate(rows[1:], start=2):
        padded = row + [""] * (len(headers) - len(row))
        if padded[key_idx] == key_val:
            cell = f"{tab}!{col_letter}{i}"
            write_range(sheet_id, cell, [[value]])
            logger.info("Updated %s.%s for %s=%s to %s", tab, field, key_col, key_val, value)
            return
    logger.warning("Row not found: %s=%s in %s", key_col, key_val, tab)
