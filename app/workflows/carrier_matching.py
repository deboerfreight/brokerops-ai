"""
Workflow: Load-to-Carrier Matching

Finds qualified carriers for a load based on equipment, location,
score, and outreach status. Foundation for Phase 3 auto-RFQ.
"""
from __future__ import annotations

import logging
from typing import Any

from app.sheets import (
    get_load,
    get_all_carriers_v2,
    update_load_field,
)

logger = logging.getLogger("brokerops.workflows.carrier_matching")


def find_carriers_for_load(load_id: str, max_results: int = 10) -> list[dict[str, str]]:
    """
    Find best carrier matches for a load.

    Criteria:
      - Equipment type matches
      - Carrier serves origin or destination area (by state or Lanes_Served)
      - Outreach_Status in (QUALIFIED, RESPONDED)
      - Carrier_Score >= 60
      - Broker_Friendly != NO

    Returns sorted list (score desc, then rate competitiveness).
    Also updates the load's Internal_Notes with matched carrier MCs.
    """
    load = get_load(load_id)
    if not load:
        logger.warning("Load %s not found", load_id)
        return []

    equip = (load.get("Equipment_Type") or "").upper()
    origin_state = (load.get("Origin_State") or "").upper()
    dest_state = (load.get("Destination_State") or "").upper()

    all_carriers = get_all_carriers_v2()
    candidates: list[dict[str, str]] = []

    for c in all_carriers:
        # Must be responded/qualified
        status = c.get("Outreach_Status", "")
        if status not in ("QUALIFIED", "RESPONDED"):
            continue

        # Score threshold
        try:
            score = int(c.get("Carrier_Score", "0") or "0")
        except ValueError:
            score = 0
        if score < 60:
            continue

        # Not blacklisted
        if c.get("Broker_Friendly", "").upper() == "NO":
            continue

        # Equipment match
        carrier_equip = (c.get("Equipment_Types") or "").upper()
        if equip and equip not in carrier_equip:
            continue

        # Location match: carrier state, or lanes_served mentions origin/dest state
        carrier_state = (c.get("State") or "").upper()
        lanes = (c.get("Lanes_Served") or "").upper()

        state_match = False
        if carrier_state in (origin_state, dest_state):
            state_match = True
        if origin_state and origin_state in lanes:
            state_match = True
        if dest_state and dest_state in lanes:
            state_match = True
        if not state_match and (origin_state or dest_state):
            continue

        candidates.append(c)

    # Sort: score desc, then rate competitiveness (lower = better)
    def _sort_key(c: dict) -> tuple:
        score = int(c.get("Carrier_Score", "0") or "0")
        rate = c.get("Rate_Competitiveness", "")
        try:
            rate_val = float(rate) if rate else 999
        except ValueError:
            rate_val = 999
        return (-score, rate_val)

    candidates.sort(key=_sort_key)
    matches = candidates[:max_results]

    # Update load's Internal_Notes with matched carriers
    if matches:
        mc_list = [c.get("MC_Number", "?") for c in matches]
        match_note = f"Matched carriers: {', '.join(mc_list)}"
        existing_notes = load.get("Internal_Notes", "")
        # Avoid duplicating match notes
        if "Matched carriers:" not in existing_notes:
            new_notes = f"{existing_notes} | {match_note}" if existing_notes else match_note
            try:
                update_load_field(load_id, "Internal_Notes", new_notes)
            except Exception as e:
                logger.warning("Could not update Internal_Notes for %s: %s", load_id, e)

    logger.info("Found %d carrier matches for load %s (from %d total)",
                len(matches), load_id, len(all_carriers))
    return matches
