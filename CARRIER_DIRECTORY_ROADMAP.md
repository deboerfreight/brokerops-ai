# BrokerOps AI — Carrier Directory Service

## Roadmap & Implementation Prompt for Claude Code

---

## Project Overview

This is a **standalone microservice** (`brokerops-ai-carrierdirectory`) that builds and manages a carrier database for deBoer Freight. It is separate from the email/load ingestion service (`brokerops-ai-email`) but communicates with it through shared Google Sheets.

**What this service does:**
1. Searches FMCSA for carriers by area, lane, and equipment type
2. Scores and ranks carriers by authority, insurance, safety, and fleet size
3. Finds carrier contact emails automatically (SAFER scrape → Google → Apollo.io)
4. Runs automated outreach sequences via Gmail (Sasha Dorsey voice)
5. Processes carrier responses and updates the database
6. Matches incoming loads to qualified carriers
7. Flags carriers without emails for future AI phone outreach

**What this service does NOT do:**
- Process inbound load emails (that's the email service)
- Parse load details from customer emails (that's the email service)
- Send customer-facing replies (that's Sasha's customer voice in the email service)

---

## Architecture

### Two-Service Model

```
┌─────────────────────────────┐     ┌──────────────────────────────────┐
│  brokerops-ai-email         │     │  brokerops-ai-carrierdirectory   │
│  (Cloud Run Service 1)      │     │  (Cloud Run Service 2)           │
│                             │     │                                  │
│  Gmail polling              │     │  FMCSA search + scoring          │
│  Email classification       │     │  Email enrichment pipeline       │
│  Gemini load parsing        │     │  Carrier outreach (Sasha)        │
│  Sasha customer replies     │     │  Response processing             │
│  Equipment intelligence     │     │  Load-to-carrier matching        │
│                             │     │                                  │
│  OWNS: Load_Master Sheet    │     │  OWNS: Carrier_Directory Sheet   │
│  Writes: Load_Status =      │────►│  Reads: Load_Master for          │
│    READY_FOR_SOURCING       │     │    READY_FOR_SOURCING loads       │
│                             │◄────│  Writes back: RFQ_Count,         │
│  Reads: RFQ_Count,          │     │    Assigned_Carrier_MC            │
│    Assigned_Carrier_MC      │     │                                  │
└─────────────────────────────┘     └──────────────────────────────────┘
         │                                       │
         └───────────┐           ┌───────────────┘
                     ▼           ▼
              ┌─────────────────────────┐
              │  Gmail (shared account)  │
              │  sales@deboerfreight.com │
              └─────────────────────────┘
```

### Communication: Sheets as Message Bus

The two services communicate through Google Sheets — no direct API calls, no Pub/Sub.

**Email service → Carrier service:**
- Email service writes `Load_Status = READY_FOR_SOURCING` to Load_Master when a load is complete
- Carrier service polls Load_Master on its own cycle, reads rows with that status

**Carrier service → Email service:**
- Carrier service writes `RFQ_Count` and `Assigned_Carrier_MC` back to Load_Master
- Email service can read these to show status to customers if needed

### Spreadsheets

**Load_Master Spreadsheet** (owned by email service — READ ONLY for carrier service):
- Spreadsheet ID will be provided as env var `LOAD_MASTER_SHEET_ID`
- Carrier service reads: Load_ID, Origin_City, Origin_State, Destination_City, Destination_State, Equipment_Type, Weight_Lbs, Commodity, Load_Status
- Carrier service writes: RFQ_Count, Assigned_Carrier_MC (limited cross-write to specific columns only)

**Carrier_Directory Spreadsheet** (owned by this service):
- New spreadsheet — create it during setup
- Tabs: Carrier_Master, Rate_Quotes, Outreach_Log, Matching_Log

---

## GCP Configuration

- **GCP Project:** wide-decoder-489023-p1
- **Region:** us-central1
- **Service Name:** brokerops-ai-carrierdirectory
- **GitHub Repo:** deboerfreight/brokerops-ai-carrierdirectory
- **Gemini API Key:** stored in Secret Manager as `brokerops-gemini-api-key` (shared with email service)
- **Service Account:** use default compute SA (606214695489-compute@developer.gserviceaccount.com)
- **Gmail Account:** sales@deboerfreight.com (shared with email service)
- **deBoer Freight MC#:** 1712065

### Environment Variables

```
GCP_PROJECT_ID=wide-decoder-489023-p1
FMCSA_API_KEY=3ef8fb54340dab1a471a2936c7f2f894d84498cc
APOLLO_API_KEY=<get from Apollo.io Settings → API Keys>
CARRIER_DIRECTORY_SHEET_ID=<created during setup>
LOAD_MASTER_SHEET_ID=<from email service — Derek will provide>
DEBOER_MC_NUMBER=1712065
```

### Deploy Command

```
gcloud run deploy brokerops-ai-carrierdirectory \
  --source . \
  --region us-central1 \
  --project wide-decoder-489023-p1 \
  --update-env-vars=GCP_PROJECT_ID=wide-decoder-489023-p1
```

IMPORTANT: Always use `--update-env-vars` (not `--set-env-vars`) to avoid wiping existing env vars.

---

## Milestone 1 — FMCSA Carrier Search & Scoring (Day 1)

### Goal
Search for carriers by city/state/radius and equipment type. Score them. Write results to Carrier_Master sheet.

### FMCSA Census API

- **Registration:** Already registered. Webkey: `3ef8fb54340dab1a471a2936c7f2f894d84498cc`
- **Base URL:** `https://mobile.fmcsa.dot.gov/qc/services/carriers`
- **Key endpoints:**
  - Search by state: `/name?webKey={key}&stateAbbrev={state}`
  - Search by name: `/name?webKey={key}&name={name}`
  - Carrier details: `/{DOT_NUMBER}?webKey={key}`
- **Rate limits:** Be respectful — cache results, add delays between bulk requests

### Carrier Scoring Model (0-100 points)

| Criteria | Weight | Rules |
|---|---|---|
| Operating Authority | 25 pts | Must be ACTIVE + AUTHORIZED. Age: <18mo = 0, 18-36mo = 15, 36+ = 25 |
| Insurance — Liability | 20 pts | Must have min $1M. $1M = 15 pts, $2M+ = 20 pts |
| Insurance — Cargo | 10 pts | Must have min $100K. $100K = 7 pts, $250K+ = 10 pts |
| Safety Rating | 20 pts | Satisfactory = 20, Conditional = 10, Unsatisfactory = REJECT. No rating = 12. Vehicle OOS >30% = -10. Driver OOS >20% = -5 |
| Fleet Size | 15 pts | 1-5 = 5, 6-20 = 10, 21-50 = 13, 51+ = 15 |
| Complaint History | 10 pts | 0 = 10, 1-2 = 7, 3-5 = 3, 6+ = 0 |

**Hard disqualifiers (auto-reject, do not insert into sheet):**
- Authority status ≠ ACTIVE
- Insurance below minimums ($1M liability, $100K cargo)
- Safety rating = Unsatisfactory
- Active out-of-service order

### Equipment Specialty Detection

From FMCSA cargo codes and operation classification:
- Map to: DRY_VAN, FLATBED, REEFER, CONESTOGA, BOX_TRUCK, SPRINTER, HOTSHOT
- Store as comma-separated in `Equipment_Types`
- Flag specialties: reefer specialist, oversize/heavy haul, hazmat endorsed

### Carrier_Master Sheet — Columns

```
MC_Number, DOT_Number, Legal_Name, DBA, Contact_Name, Contact_Email,
Contact_Email_Source, Contact_Phone, Website, City, State, Zip,
Authority_Status, Authority_Date, Authority_Age_Months,
Insurance_Liability, Insurance_Cargo, Insurance_Verified,
Safety_Rating, Vehicle_OOS_Rate, Driver_OOS_Rate,
Power_Units, Driver_Count, Equipment_Types, Specialties, Lanes_Served,
Broker_Friendly, COI_On_File, Carrier_Score, Outreach_Method,
Last_Contacted, Outreach_Status, Outreach_Sequence_Step,
Rate_Competitiveness, Notes, Created_Date, Last_Updated
```

### Files to Create

- `app/config.py` — Settings from env vars
- `app/fmcsa.py` — FMCSA API client, scoring engine
- `app/sheets.py` — Carrier_Master CRUD, Rate_Quotes CRUD, cross-sheet reads
- `app/workflows/carrier_search.py` — Search, score, insert pipeline
- `app/main.py` — FastAPI app with endpoints
- `requirements.txt`, `Dockerfile`, `cloudbuild.yaml`

### API Endpoints

- `POST /carriers/search` — body: `{city, state, radius_miles, equipment_type, limit}`
- `POST /carriers/search-lane` — body: `{origin_city, origin_state, dest_city, dest_state, equipment_type}`
- `GET /carriers/{mc_number}` — single carrier profile
- `GET /health` — health check

### Deliverable
Search "reefer carriers near Miami FL, 50 mile radius, limit 10" → see scored results in Carrier_Master sheet with all fields populated (except Contact_Email — that's Milestone 2).

---

## Milestone 2 — Email Enrichment Pipeline (Day 1-2)

### Goal
Automatically find carrier email addresses using a 3-step waterfall. No email = no outreach, so this is critical.

### Waterfall Order (stop at first success)

**Step 1 — SAFER Website Scrape:**
- FMCSA SAFER pages link to carrier websites
- URL: `https://safer.fmcsa.dot.gov/query.asp?searchtype=ANY&query_type=queryCarrierSnapshot&query_param=USDOT&query_string={dot_number}`
- Scrape the page for the carrier's website URL
- If website found, fetch homepage and extract email addresses
- Look for: `mailto:` links, contact page links, email regex patterns
- Email regex: `[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}`
- Prioritize: dispatch@ > freight@ > loads@ > operations@ > info@ > generic
- Filter out: noreply@, no-reply@, support@, abuse@, webmaster@
- Store website URL in Carrier_Master regardless of email result
- **IMPORTANT:** Add 1-2 second delays between SAFER requests. Don't hammer their server.

**Step 2 — Google Custom Search:**
- Use Google Custom Search API (free 100 queries/day)
- Or SerpAPI as alternative — do NOT scrape Google directly
- Query: `"{Legal_Name}" "{City}" "{State}" email trucking contact`
- Parse top 3-5 results for email addresses
- Cross-reference email domain with carrier name to reduce false positives
- Prioritize results from freight directories (DAT, Truckstop, 123Loadboard)

**Step 3 — Apollo.io API (fallback):**
- Free tier: 250 email credits/month — track usage, stop when near limit
- API docs: https://apolloio.github.io/apollo-api-docs/
- Organization Search: find company by name + location
- People Search: find contacts with dispatch/operations titles
- Title priority: Dispatcher, Operations Manager, Fleet Manager, Owner/Operator, Logistics Coordinator
- Store Apollo person ID for future lookups
- Log every API call for credit tracking

**Step 4 — Flag for phone outreach:**
- If all three sources fail: `Contact_Email = "PHONE_ONLY"`
- Set `Outreach_Status = "NEEDS_PHONE_CONTACT"`
- Set `Outreach_Method = "PHONE"`
- These get handled by AI calling in a future phase

### Files to Create

- `app/email_enrichment.py` — waterfall pipeline with all four steps
  - `enrich_carrier_email(carrier)` — main orchestrator
  - `_scrape_safer_website(dot_number)` — get website URL from SAFER
  - `_scrape_website_for_email(url)` — extract emails from carrier website
  - `_google_search_email(legal_name, city, state)` — Google Custom Search
  - `_apollo_lookup(legal_name, city, state)` — Apollo.io lookup
  - `_pick_best_email(emails)` — rank and select best email

### Integration

Update `app/workflows/carrier_search.py`:
- After inserting a carrier, run `enrich_carrier_email()` if Contact_Email is empty
- Don't block on failure — carrier gets inserted regardless, email is a bonus
- Log: `"Enriched MC#123456 email via SAFER_WEBSITE: dispatch@carrier.com"`
- Update `Contact_Email_Source` field: SAFER_WEBSITE, GOOGLE, APOLLO, MANUAL, PHONE_ONLY

### API Endpoints

- `POST /carriers/{mc_number}/enrich` — manually trigger enrichment for one carrier
- `POST /carriers/enrich-all` — run enrichment on all carriers with empty emails (with rate limiting)

### Deliverable
Search carriers near Miami → carriers populate in sheet → emails automatically found and populated for 50-80% of carriers. Remaining flagged as PHONE_ONLY.

---

## Milestone 3 — Automated Outreach Sequence (Day 2-3)

### Goal
Sasha Dorsey sends a 3-email sequence to carriers with emails. Track every touchpoint. Advance the sequence on each poll cycle.

### Sasha's Carrier Voice

Sasha's tone to carriers is **professional, direct, and value-forward**. Different from her customer-facing voice (which is more casual). Lead with what's in it for the carrier.

### Email Sequence

**Email 1 — Initial Outreach (Day 0, when carrier is first found with email):**
```
Subject: Freight opportunities — deBoer Freight (MC#1712065)

Hi [Contact_Name or "there"],

Sasha Dorsey from deBoer Freight. We move [relevant equipment type] freight in the [region] area and I'm looking for reliable carriers to work with.

What we offer:
  • Consistent freight — not just one-off loads
  • Quick pay options available
  • Easy to work with — straightforward booking, no runaround

If you're interested, just reply with your preferred lanes and equipment, and I'll start matching you with loads.

Sasha Dorsey
Sales Associate
deBoer Freight
MC#1712065
```

**Email 2 — Follow-up #1 (3 days after Email 1, no response):**
```
Subject: Re: Freight opportunities — deBoer Freight (MC#1712065)

Hey [Contact_Name or "there"], just following up. We've got freight moving through your area and want to make sure you're on our list. Reply with your lanes and I'll get loads in front of you.

Sasha Dorsey
Sales Associate
deBoer Freight
```

**Email 3 — Final Touch (7 days after Email 1, no response):**
```
Subject: Re: Freight opportunities — deBoer Freight (MC#1712065)

Last note from me — if you're ever looking for freight in the [region] area, we're here. Just reply anytime and I'll get you set up.

Sasha Dorsey
Sales Associate
deBoer Freight
```

**After Email 3 + 7 more days with no response → mark as UNRESPONSIVE.**

### Outreach_Status Flow

```
NEW → CONTACTED (Email 1 sent)
CONTACTED → FOLLOW_UP_1 (Email 2 sent, 3+ days after Email 1)
FOLLOW_UP_1 → FOLLOW_UP_2 (Email 3 sent, 7+ days after Email 1)
FOLLOW_UP_2 → UNRESPONSIVE (14+ days after Email 1, no reply)

At any point: carrier replies → RESPONDED
After qualification: RESPONDED → QUALIFIED or DECLINED
```

### Outreach_Log Sheet — Columns

```
Log_ID, MC_Number, Carrier_Name, Email_Sent_To, Email_Subject,
Sequence_Step, Sent_Date, Gmail_Message_ID, Gmail_Thread_ID,
Delivery_Status, Notes
```

### Implementation

Create `app/workflows/carrier_outreach.py`:
- `run_outreach_cycle()` — called on each poll, processes all carriers due for next step
  1. Get carriers WHERE Outreach_Status = NEW AND Contact_Email != PHONE_ONLY → send Email 1
  2. Get carriers WHERE Outreach_Status = CONTACTED AND Last_Contacted <= (now - 3 days) → send Email 2
  3. Get carriers WHERE Outreach_Status = FOLLOW_UP_1 AND Last_Contacted <= (now - 4 days) → send Email 3
  4. Get carriers WHERE Outreach_Status = FOLLOW_UP_2 AND Last_Contacted <= (now - 7 days) → mark UNRESPONSIVE
- `send_carrier_email(carrier, step)` — compose and send via Gmail API as NEW thread (not reply_to_thread)
- `build_outreach_email(carrier, step)` — generate email body from templates
- Rate limit: max 20 outreach emails per poll cycle to avoid Gmail sending limits
- Log every send to Outreach_Log sheet

### Gmail Integration

Need a `send_new_email()` function (not reply_to_thread) for outreach:
- Sends a new email to a carrier (not replying to an existing thread)
- Returns message_id and thread_id for tracking
- Email 2 and 3 should reply in the SAME thread as Email 1 (use stored thread_id from Outreach_Log)

### API Endpoints

- `POST /outreach/run` — manually trigger one outreach cycle
- `GET /outreach/stats` — return counts by status (how many contacted, responded, etc.)

### Deliverable
After carrier search + enrichment, carriers with emails automatically receive Email 1. Three days later, non-responders get Email 2. Seven days later, Email 3. All tracked in Outreach_Log.

---

## Milestone 4 — Carrier Response Processing (Day 3-4)

### Goal
When a carrier replies to an outreach email, parse their response with Gemini, extract useful data, and update Carrier_Master.

### What to Extract from Carrier Replies

Carriers typically reply with some combination of:
- Lanes they run: "We run ATL to MIA and ATL to DFW"
- Equipment types: "We have 15 reefers and 5 dry vans"
- Rate preferences: "Our rate for that lane is $2.50/mile"
- Availability: "We can take loads starting next week"
- Decline: "Not interested" / "We don't work with brokers"
- Questions: "What kind of freight?" / "What's your volume?"

### Gemini Parsing

Use Gemini to parse carrier responses into structured data:

```
{
  "intent": "INTERESTED" | "DECLINED" | "QUESTION" | "RATE_QUOTE",
  "lanes_served": ["ATL-MIA", "ATL-DFW"],
  "equipment_types": ["REEFER", "DRY_VAN"],
  "rate_per_mile": "2.50",
  "flat_rates": [{"lane": "ATL-MIA", "rate": "1800"}],
  "available_date": "2026-03-10",
  "fleet_size_mentioned": "15 reefers, 5 dry vans",
  "special_capabilities": ["temperature controlled", "team drivers"],
  "broker_friendly": "YES" | "NO",
  "notes": "any other relevant info"
}
```

### Response Handling by Intent

- **INTERESTED:** Update `Outreach_Status = RESPONDED`, `Broker_Friendly = YES`, populate Lanes_Served, add rates to Rate_Quotes sheet. Sasha replies: "Great to hear! I'll start matching you with loads on those lanes."
- **DECLINED:** Update `Outreach_Status = DECLINED`, `Broker_Friendly = NO`. Sasha replies: "No problem — if anything changes, we're here. Thanks for letting me know."
- **QUESTION:** Sasha replies with relevant info. Don't change status yet. Flag for Derek's review if question is complex.
- **RATE_QUOTE:** Extract rates, insert into Rate_Quotes sheet. Update `Outreach_Status = RESPONDED`. Sasha confirms receipt.

### Gmail Integration

Update inbox scanning to detect carrier replies:
- Check if incoming email thread_id matches any Outreach_Log Gmail_Thread_ID
- If match → route to carrier response processor instead of load ingestion
- Label as `OPS/CARRIER_REPLY`

### Rate_Quotes Sheet — Columns

```
Quote_ID, MC_Number, Carrier_Name, Lane_Origin_City, Lane_Origin_State,
Lane_Dest_City, Lane_Dest_State, Equipment_Type, Rate_Per_Mile, Flat_Rate,
Date_Quoted, Valid_Until, Source, Notes, Created_Date
```

**Source values:** OUTREACH_RESPONSE, RFQ_REPLY, HISTORICAL, MANUAL

### Files to Create/Update

- `app/workflows/carrier_responses.py` — response parsing and handling
- Update `app/workflows/inbox_scanner.py` (or create new) — detect carrier replies
- Update `app/sheets.py` — Rate_Quotes CRUD

### API Endpoints

- `POST /responses/process` — manually trigger response processing
- `GET /rates/{lane}` — get rates for a specific lane (e.g., GET /rates/FL-GA?equipment=REEFER)

### Deliverable
Carrier replies are automatically detected, parsed, and update the database. Rates are extracted and stored. Sasha replies appropriately based on intent.

---

## Milestone 5 — Load-to-Carrier Matching (Day 4-5)

### Goal
When a new load is ready for sourcing, automatically find the best carrier matches from the database.

### Matching Logic

`find_carriers_for_load(load)`:
1. Read load details: origin, destination, equipment, weight, commodity
2. Query Carrier_Master for matches:
   - Equipment_Types contains the required equipment
   - Carrier is in origin state OR destination state OR Lanes_Served includes the lane
   - Outreach_Status IN (QUALIFIED, RESPONDED) — only carriers we've talked to
   - Carrier_Score >= 60
   - Broker_Friendly != "NO"
3. Sort by:
   - Carriers with rate quotes for this lane (cheapest first)
   - Then by Carrier_Score (highest first)
   - Then by Rate_Competitiveness
4. Return top 5-10 matches

### Matching_Log Sheet — Columns

```
Match_ID, Load_ID, MC_Number, Carrier_Name, Match_Score, Match_Reason,
Equipment_Match, Lane_Match, Rate_Quoted, RFQ_Sent, RFQ_Sent_Date,
Carrier_Response, Status, Created_Date
```

### Cross-Sheet Communication

- Read Load_Master (email service's sheet) for loads with `Load_Status = READY_FOR_SOURCING`
- Write matches to Matching_Log (carrier service's sheet)
- Write back to Load_Master: `RFQ_Count` = number of carriers matched
- **Do NOT auto-send RFQs yet** — just populate matches for Derek to review
- Phase 3 will add auto-RFQ sending

### Poll Job Integration

Add to the poll cycle (runs every 5 minutes):
1. Run outreach cycle (Milestone 3)
2. Process carrier responses (Milestone 4)
3. Check for new loads needing sourcing → run matching
4. Update Load_Master with match counts

### API Endpoints

- `POST /matching/run` — manually trigger matching for all ready loads
- `GET /matching/load/{load_id}` — get matched carriers for a specific load
- `POST /jobs/poll` — main poll endpoint that runs everything

### Deliverable
When a load hits READY_FOR_SOURCING in the email service's sheet, the carrier service finds matches and logs them. Derek can see which carriers are recommended for each load.

---

## Milestone 6 — Deploy & End-to-End Test (Day 5)

### Goal
Full cycle working: load comes in via email → email service processes it → carrier service finds matches.

### Test Sequence

1. **Carrier search test:** Search reefer carriers near Miami, verify 10 populate in Carrier_Master with scores
2. **Enrichment test:** Verify emails were found for majority of carriers
3. **Outreach test:** Verify Email 1 sent to carriers with emails, check Outreach_Log
4. **Response test:** Reply to an outreach email as a fake carrier, verify response processing
5. **Matching test:** Send a load email to sales@deboerfreight.com, wait for email service to process, verify carrier service matches carriers to the load
6. **Cross-sheet test:** Confirm Load_Master shows RFQ_Count updated by carrier service

### Deployment Checklist

- [ ] All env vars set on Cloud Run (use --update-env-vars)
- [ ] Carrier_Directory spreadsheet created with all 4 tabs
- [ ] Service account has read access to Load_Master spreadsheet
- [ ] Gmail API credentials work for sending outreach emails
- [ ] Cloud Scheduler set up for /jobs/poll endpoint (every 5 minutes)
- [ ] Health check endpoint returns 200

### Known Risks

- **Gmail sending limits:** Google Workspace allows ~2,000 emails/day. With 20 per poll cycle × 288 cycles/day = 5,760 potential. Cap at 10 per cycle to stay safe.
- **FMCSA rate limits:** Cache aggressively. Don't re-search the same area within 24 hours.
- **Apollo credit burns:** 250/month is tight. Log every call. Skip Apollo if SAFER or Google found an email.
- **Stale data:** FMCSA insurance and authority can change. Re-verify carriers monthly.

---

## AI Calling Foundation (Phase 3 Prep — Not Built Yet)

For carriers flagged as PHONE_ONLY, create a placeholder:

- `app/workflows/carrier_calling.py` — stub file with docstring and empty functions
- `run_phone_outreach_cycle()` — logs "Phone outreach not yet implemented"
- `process_call_result(mc_number, result)` — stub
- Add `Outreach_Method` field to Carrier_Master: EMAIL, PHONE, BOTH
- Carriers with `PHONE_ONLY` get `Outreach_Method = "PHONE"`

**Phase 3 will use Bland.ai or Twilio for:**
- AI voice calls with Sasha Dorsey voice
- Call script: introduce deBoer Freight, ask if they work with brokers, collect email + lanes + equipment
- Call outcomes: ANSWERED, VOICEMAIL, NO_ANSWER, DECLINED, INTERESTED
- Voicemail drop with callback
- Auto-update Carrier_Master with call results

---

## Tech Stack

- **Framework:** FastAPI (match email service)
- **Runtime:** Python 3.11+ on Google Cloud Run
- **AI:** Google Gemini 2.5 Flash (API key auth via Secret Manager)
- **Data:** Google Sheets API v4 (two spreadsheets)
- **Email:** Gmail API (shared account with email service)
- **External APIs:** FMCSA Census API, Apollo.io, Google Custom Search (or SerpAPI)
- **Deploy:** Cloud Build → Artifact Registry → Cloud Run

## Important Rules

- **Sasha's carrier sign-off is always:**
  ```
  Sasha Dorsey
  Sales Associate
  deBoer Freight
  MC#1712065
  ```
  (MC# included in Email 1 only, dropped from follow-ups)
- **deBoer Freight** — lowercase d, capital B, one word Freight. Never "De Boer" or "DeBoer" or "Deboer".
- **Always use `--update-env-vars`** when deploying to avoid wiping env vars.
- **Cache FMCSA responses** — don't re-query the same carrier within 24 hours.
- **Rate limit outreach** — max 10 emails per poll cycle.
- **Log everything** — every FMCSA call, every enrichment attempt, every email sent, every response parsed.
- **Don't modify the email service's code.** This is a separate repo. Only interact via sheets and Gmail.
