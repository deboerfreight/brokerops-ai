"""
Workflow: Carrier Outreach

Automated email outreach sequence to qualified carriers (Sasha Dorsey voice).

Sequence:
  Email 1 (Day 0): Initial outreach — NEW -> CONTACTED
  Email 2 (Day 3): Follow-up #1    — CONTACTED -> FOLLOW_UP_1
  Email 3 (Day 7): Final touch      — FOLLOW_UP_1 -> FOLLOW_UP_2
  Day 14+: No response              — FOLLOW_UP_2 -> UNRESPONSIVE
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from app.config import get_settings
from app.gmail import send_email
from app.sheets import (
    get_carriers_for_outreach,
    update_carrier_v2,
)

logger = logging.getLogger("brokerops.workflows.carrier_outreach")


# ── Email templates (Sasha Dorsey voice) ────────────────────────────────────

def _get_mc_display() -> str:
    mc = get_settings().DEBOER_MC_NUMBER
    return mc if mc else "XXXXXX"


def _contact_name(carrier: dict) -> str:
    return carrier.get("Contact_Name") or "there"


def _region(carrier: dict) -> str:
    city = carrier.get("City", "")
    state = carrier.get("State", "")
    if city and state:
        return f"{city}, {state}"
    return state or "your"


def _equipment_mention(carrier: dict) -> str:
    types = carrier.get("Equipment_Types", "")
    if not types:
        return "general"
    friendly = {
        "DRY_VAN": "dry van",
        "FLATBED": "flatbed",
        "REEFER": "reefer",
        "CONESTOGA": "conestoga",
        "BOX_TRUCK": "box truck",
        "SPRINTER": "sprinter",
        "HOTSHOT": "hotshot",
    }
    type_list = [t.strip() for t in types.split(",")]
    names = [friendly.get(t, t.lower()) for t in type_list[:3]]
    return " / ".join(names)


def build_outreach_email_1(carrier: dict) -> tuple[str, str]:
    """Build initial outreach email. Returns (subject, body)."""
    mc = _get_mc_display()
    name = _contact_name(carrier)
    region = _region(carrier)
    equip = _equipment_mention(carrier)

    subject = f"Freight opportunities — deBoer Freight (MC#{mc})"
    body = (
        f"Hi {name},\n\n"
        f"Sasha Dorsey from deBoer Freight. We move {equip} freight in the "
        f"{region} area and I'm looking for reliable carriers to work with.\n\n"
        f"What we offer:\n"
        f"  - Consistent freight — not just one-off loads\n"
        f"  - Quick pay options available\n"
        f"  - Easy to work with — straightforward booking, no runaround\n\n"
        f"If you're interested, just reply with your preferred lanes and "
        f"equipment, and I'll start matching you with loads.\n\n"
        f"Sasha Dorsey\n"
        f"Sales Associate\n"
        f"deBoer Freight\n"
        f"MC#{mc}"
    )
    return subject, body


def build_outreach_email_2(carrier: dict) -> tuple[str, str]:
    """Build follow-up #1 email. Returns (subject, body)."""
    mc = _get_mc_display()
    name = _contact_name(carrier)

    subject = f"Re: Freight opportunities — deBoer Freight (MC#{mc})"
    body = (
        f"Hey {name}, just following up. We've got freight moving through your "
        f"area and want to make sure you're on our list. Reply with your lanes "
        f"and I'll get loads in front of you.\n\n"
        f"Sasha Dorsey\n"
        f"Sales Associate\n"
        f"deBoer Freight"
    )
    return subject, body


def build_outreach_email_3(carrier: dict) -> tuple[str, str]:
    """Build final touch email. Returns (subject, body)."""
    mc = _get_mc_display()
    region = _region(carrier)

    subject = f"Re: Freight opportunities — deBoer Freight (MC#{mc})"
    body = (
        f"Last note from me — if you're ever looking for freight in the "
        f"{region} area, we're here. Just reply anytime and I'll get you "
        f"set up.\n\n"
        f"Sasha Dorsey\n"
        f"Sales Associate\n"
        f"deBoer Freight"
    )
    return subject, body


# ── Sending ─────────────────────────────────────────────────────────────────

def send_carrier_email(carrier: dict, template_fn) -> bool:
    """
    Send an outreach email to a carrier. Returns True on success.
    Uses send_email (new thread), not reply_to_thread.
    """
    to = carrier.get("Contact_Email", "")
    if not to:
        logger.warning("No email for carrier %s — skipping outreach",
                       carrier.get("MC_Number") or carrier.get("Legal_Name"))
        return False

    subject, body = template_fn(carrier)

    try:
        send_email(to=to, subject=subject, body_text=body)
        logger.info("Sent outreach to %s (%s): %s", to, carrier.get("MC_Number"), subject)
        return True
    except Exception as e:
        logger.error("Failed to send outreach to %s: %s", to, e)
        return False


# ── Outreach cycle ──────────────────────────────────────────────────────────

def run_outreach_cycle() -> dict[str, int]:
    """
    Run one outreach cycle:
      1. NEW carriers -> send Email 1, mark CONTACTED
      2. CONTACTED + 3 days -> send Email 2, mark FOLLOW_UP_1
      3. FOLLOW_UP_1 + 4 days -> send Email 3, mark FOLLOW_UP_2
      4. FOLLOW_UP_2 + 7 days -> mark UNRESPONSIVE

    Returns counts per stage.
    """
    queues = get_carriers_for_outreach()
    now = datetime.utcnow().isoformat()
    counts = {"email_1": 0, "email_2": 0, "email_3": 0, "unresponsive": 0, "skipped": 0}

    # Email 1 — Initial outreach
    for carrier in queues["new"]:
        mc = carrier.get("MC_Number", "")
        if send_carrier_email(carrier, build_outreach_email_1):
            update_carrier_v2(mc, {
                "Outreach_Status": "CONTACTED",
                "Outreach_Sequence_Step": "1",
                "Last_Contacted": now,
            })
            counts["email_1"] += 1
        else:
            counts["skipped"] += 1

    # Email 2 — Follow-up #1
    for carrier in queues["follow_up_1"]:
        mc = carrier.get("MC_Number", "")
        if send_carrier_email(carrier, build_outreach_email_2):
            update_carrier_v2(mc, {
                "Outreach_Status": "FOLLOW_UP_1",
                "Outreach_Sequence_Step": "2",
                "Last_Contacted": now,
            })
            counts["email_2"] += 1
        else:
            counts["skipped"] += 1

    # Email 3 — Final touch
    for carrier in queues["follow_up_2"]:
        mc = carrier.get("MC_Number", "")
        if send_carrier_email(carrier, build_outreach_email_3):
            update_carrier_v2(mc, {
                "Outreach_Status": "FOLLOW_UP_2",
                "Outreach_Sequence_Step": "3",
                "Last_Contacted": now,
            })
            counts["email_3"] += 1
        else:
            counts["skipped"] += 1

    # Mark unresponsive
    for carrier in queues["mark_unresponsive"]:
        mc = carrier.get("MC_Number", "")
        update_carrier_v2(mc, {"Outreach_Status": "UNRESPONSIVE"})
        counts["unresponsive"] += 1

    logger.info("Outreach cycle: %s", counts)
    return counts


# ── Carrier response processing ─────────────────────────────────────────────

def process_carrier_response(
    msg_id: str,
    body: str,
    from_addr: str,
    subject: str = "",
) -> dict[str, Any] | None:
    """
    Parse a carrier's reply to our outreach using Gemini.
    Updates Carrier_Master with extracted data.

    Returns parsed response data or None on failure.
    """
    from app.ai_parser import _call_gemini, _extract_json
    from app.sheets import get_all_carriers_v2

    # Find which carrier this reply is from (by email match)
    all_carriers = get_all_carriers_v2()
    carrier = None
    from_lower = from_addr.lower()
    for c in all_carriers:
        if c.get("Contact_Email", "").lower() in from_lower:
            carrier = c
            break

    if not carrier:
        # Try matching by phone or legal name in body (best effort)
        logger.warning("Could not match carrier response from %s to any carrier", from_addr)
        return None

    mc = carrier.get("MC_Number", "")

    # Parse with Gemini
    prompt = (
        "You are a freight brokerage assistant. A motor carrier has replied to our "
        "outreach email. Extract the following from their reply and return ONLY JSON:\n\n"
        '- "lanes": list of lane strings like "Dallas TX -> Houston TX" or state pairs\n'
        '- "equipment_types": list of equipment types (DRY_VAN, FLATBED, REEFER, etc.)\n'
        '- "contact_name": name of the person who replied\n'
        '- "contact_phone": phone number if provided\n'
        '- "rate_preferences": any rate info mentioned (per mile, flat rate, etc.)\n'
        '- "notes": any other relevant info\n'
        '- "interested": true or false — did they express interest in working with us?\n\n'
        "If a field cannot be determined, use empty string or empty list.\n\n"
        f"From: {from_addr}\nSubject: {subject}\n\n{body}\n\nJSON:"
    )

    try:
        raw = _call_gemini(prompt, max_tokens=512)
        parsed = _extract_json(raw)
    except Exception as e:
        logger.error("Gemini failed to parse carrier response from %s: %s", from_addr, e)
        return None

    # Update Carrier_Master
    updates: dict[str, str] = {
        "Outreach_Status": "RESPONDED",
    }

    lanes = parsed.get("lanes", [])
    if lanes:
        updates["Lanes_Served"] = "; ".join(lanes) if isinstance(lanes, list) else str(lanes)

    equip = parsed.get("equipment_types", [])
    if equip:
        updates["Equipment_Types"] = ",".join(equip) if isinstance(equip, list) else str(equip)

    contact_name = parsed.get("contact_name", "")
    if contact_name:
        updates["Contact_Name"] = contact_name

    if not carrier.get("Contact_Email"):
        # Extract just the email from the from_addr
        import re
        email_match = re.search(r'[\w.+-]+@[\w-]+\.[\w.]+', from_addr)
        if email_match:
            updates["Contact_Email"] = email_match.group(0)

    contact_phone = parsed.get("contact_phone", "")
    if contact_phone:
        updates["Contact_Phone"] = contact_phone

    notes_parts = []
    if parsed.get("rate_preferences"):
        notes_parts.append(f"Rate prefs: {parsed['rate_preferences']}")
    if parsed.get("notes"):
        notes_parts.append(parsed["notes"])
    if notes_parts:
        existing_notes = carrier.get("Notes", "")
        new_notes = " | ".join(notes_parts)
        updates["Notes"] = f"{existing_notes} | {new_notes}" if existing_notes else new_notes

    if parsed.get("interested") is False:
        updates["Outreach_Status"] = "DECLINED"

    update_carrier_v2(mc, updates)
    logger.info("Processed carrier response from %s (MC: %s): interested=%s, lanes=%s",
                from_addr, mc, parsed.get("interested"), lanes)

    return parsed
