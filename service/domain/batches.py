"""Batch scheduling for heat-pump surveys with promise-preserving reassignment.

Customer service schedules several live survey leads together.  Each household
keeps the existing eligibility rules (``routing.measure``) and its required
units are carried by one installer.  The batch prefers the largest number of
households and breaks a tie on the highest total recommendation score, with a
deterministic identifier signature as the final tie-break.

Reservations already issued are honoured: a confirmed booking keeps its
installer and appointment, and an unconfirmed hold may be reassigned only to a
survey no later than the original promise.  Releasing the old hold and taking
the new one happen in the same write transaction.  Confirmation and reassignment
are serialised by the single SQLite writer: a confirmation posted first keeps
the original agreement, while a reassignment posted first releases the old
order so it can no longer be confirmed.  Adoption is idempotent, so retries
never consume capacity twice, and every household's current arrangement can be
read back.
"""
from hashlib import sha256
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import installer_roster as supply, routing as ranking, survey_leads as profiles
from . import visit_receipts as feedback
from .validation import instant, integer, labels, token

SETTLE_SECONDS = 180
MAX_HOUSEHOLDS = 12
MAX_INSTALLERS = 32
PLAN_LIMIT = 3
SEARCH_BUDGET = 40_000


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS survey_batch_snapshots(
            batch_id TEXT PRIMARY KEY,
            audience TEXT NOT NULL,
            as_of INTEGER NOT NULL,
            request_ids TEXT NOT NULL,
            request_revisions TEXT NOT NULL,
            digest TEXT NOT NULL,
            plans TEXT NOT NULL,
            unplaced TEXT NOT NULL,
            exclusions TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS survey_batch_adoptions(
            adoption_id TEXT PRIMARY KEY,
            audience TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            digest TEXT NOT NULL,
            receipt TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS survey_batch_moves(
            adoption_id TEXT NOT NULL REFERENCES survey_batch_adoptions(adoption_id),
            request_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            old_commitment_id TEXT,
            new_commitment_id TEXT NOT NULL,
            mode TEXT NOT NULL,
            original_survey_at INTEGER,
            survey_at INTEGER NOT NULL,
            units INTEGER NOT NULL,
            PRIMARY KEY(adoption_id, request_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS survey_reassignments(
            reassignment_id TEXT PRIMARY KEY,
            audience TEXT NOT NULL,
            old_commitment_id TEXT NOT NULL,
            new_commitment_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            digest TEXT NOT NULL,
            receipt TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


def identifier(prefix, *parts):
    digest = sha256("\x1f".join(str(part) for part in parts).encode()).hexdigest()[:24]
    return prefix + digest


# ---------------------------------------------------------------------------
# Ledger helpers
# ---------------------------------------------------------------------------

def active_hold(db, request_id, now):
    """Newest unexpired held reservation of a household."""
    return db.execute(
        "SELECT * FROM referral_slots_ledger WHERE request_id=? AND state='held' "
        "AND expires_at>? ORDER BY created_at DESC, commitment_id DESC LIMIT 1",
        (request_id, now),
    ).fetchone()


def committed_row(db, request_id):
    return db.execute(
        "SELECT * FROM referral_slots_ledger WHERE request_id=? AND state='committed' "
        "ORDER BY updated_at DESC, commitment_id DESC LIMIT 1", (request_id,),
    ).fetchone()


def survey_of(row):
    """The appointment time this reservation currently holds."""
    if row is None:
        return None
    return stored_details(row).get("survey_at")


def promise_of(row):
    """The promise a reservation must keep: an earlier carried promise wins."""
    if row is None:
        return None
    details = stored_details(row)
    promised = details.get("promised_survey_at")
    return promised if promised is not None else details.get("survey_at")


def promise_met(hold, survey_at):
    original = promise_of(hold)
    return original is None or survey_at <= original


def current_capacity(db, item, now):
    return ranking.available_units(db, item, now)


def candidate(db, item, request, now):
    """Eligibility and scoring for one household/installer pair."""
    assessment = ranking.measure(item["spec"], request["criteria"], now)
    if isinstance(assessment, str):
        return assessment, None
    components = dict(assessment["components"])
    components["operating_history"] = feedback.adjustment(db, item, now)
    return None, {
        "item_id": item["item_id"], "item_revision": item["revision"],
        "score": sum(components.values()), "components": components,
        "details": assessment["details"],
    }


def stored_details(row):
    return json.loads(row["decision_details"])


def is_kept(hold, request, item):
    """Whether the existing hold already matches this allocation."""
    return (hold is not None and hold["state"] == "held"
            and hold["request_revision"] == request["revision"]
            and hold["item_id"] == item["item_id"]
            and hold["item_revision"] == item["revision"])


def counted(hold, item):
    """Whether the hold occupies this installer's live capacity."""
    return (hold is not None and hold["state"] == "held"
            and hold["item_revision"] == item["revision"])


# ---------------------------------------------------------------------------
# Batch planning
# ---------------------------------------------------------------------------

def live_households(db, request_ids, audience, now):
    households = []
    for request_id in request_ids:
        request = profiles.authorize(profiles.get(db, request_id), audience)
        households.append({
            "request_id": request_id,
            "request": request,
            "held": active_hold(db, request_id, now),
            "committed": committed_row(db, request_id),
        })
    return households


def batch_installers(db, households, now):
    seen = {}
    for household in households:
        for item in supply.latest(db, household["request"]["market"]):
            seen.setdefault(item["item_id"], item)
    installers = []
    for item_id in sorted(seen):
        item = seen[item_id]
        if item["status"] != "available":
            continue
        installers.append({"item": item, "free": current_capacity(db, item, now)})
    if len(installers) > MAX_INSTALLERS:
        raise ValueError("Too many installers in the batch markets")
    return installers


def usable_hold(household):
    """The household's active hold, even if issued under an older version."""
    return household["held"]


def household_options(db, household, installers, now):
    """Eligible pairs for one household and the reason when there are none.

    Each option carries the net change in per-installer units.  A kept hold
    changes nothing: it already occupies its installer's capacity.  A moved
    hold credits back the old slot when that hold still counts against the
    live capacity, then charges the household's units on the new installer.
    """
    request = household["request"]
    held = usable_hold(household)
    positions = {entry["item"]["item_id"]: index for index, entry in enumerate(installers)}
    options = []
    eligible = 0
    promise_blocked = 0
    for position, entry in enumerate(installers):
        item = entry["item"]
        if item["market"] != request["market"]:
            continue
        reason, offer = candidate(db, item, request, now)
        if reason is not None:
            continue
        eligible += 1
        keep = is_kept(held, request, item)
        # A kept hold keeps its stored appointment, so only a substantive
        # reassignment has to meet the original promise.
        if not keep and held is not None and not promise_met(held, offer["details"]["survey_at"]):
            promise_blocked += 1
            continue
        delta = []
        if not keep:
            if held is not None:
                old_position = positions.get(held["item_id"])
                if old_position is not None and counted(held, installers[old_position]["item"]):
                    delta.append((old_position, held["units"]))
            delta.append((position, -request["units"]))
        options.append({"position": position, "offer": offer, "keep": keep,
                        "units": request["units"], "delta": delta})
    if options:
        return options, None
    return [], ("promise" if promise_blocked else "no_eligible_installer")


def base_capacities(households, installers):
    """Live spare units per installer; batch holds are not added back.

    Capacity changes are expressed per option, so a household left unplaced
    keeps its hold consuming exactly what it did before the batch.
    """
    return [entry["free"] for entry in installers]


def searchable(households, now):
    """Households the batch may still place, with their exclusion reasons."""
    rows, excluded = [], {}
    for household in households:
        request = household["request"]
        request_id = household["request_id"]
        if household["committed"] is not None:
            excluded[request_id] = "already_confirmed"
        elif request["status"] != "open":
            excluded[request_id] = "request_inactive"
        elif not (request["valid_from"] <= now < request["valid_until"]):
            excluded[request_id] = "request_out_of_window"
        else:
            rows.append(household)
    rows.sort(key=lambda h: h["request_id"])
    return rows, excluded


def installer_classes(rows, installers, options):
    """Group interchangeable installers.

    Two installers are interchangeable when they start with the same spare
    capacity and, for every household in the batch, their options agree on
    eligibility, score and units charged (including whether a moved hold's
    credit lands on themselves).  Such installers differ only by identifier.
    """
    fingerprint = {}
    for position, entry in enumerate(installers):
        descriptors = []
        for household in rows:
            matched = next((option for option in options[household["request_id"]]
                            if option["position"] == position), None)
            if matched is None:
                descriptors.append(None)
                continue
            credit = next((amount for where, amount in matched["delta"]
                           if where != position), 0)
            descriptors.append((matched["offer"]["score"], matched["units"],
                                matched["keep"], credit))
        fingerprint[position] = (entry["free"], tuple(descriptors))
    return {position: fingerprint[position] for position in fingerprint}


def search_plans(db, rows, installers, now, limit, budget=SEARCH_BUDGET):
    """Best assignments by (placed count desc, total score desc, signature asc).

    The search memoises on the remaining capacity vector, so equivalent partial
    states share work.  Only the best ``limit`` outcomes per state are kept:
    for a fixed state the ranking key (placed, score, signature) is a total
    order, and prepending the same household allocation to a suffix preserves
    that order, so a discarded suffix can never win globally.  Interchangeable
    installers are canonicalised to the smallest identifier, which keeps the
    optimum and the deterministic identifier tie-break.
    """
    if not rows:
        return [], 0, {}, {}
    options = {}
    reasons = {}
    for household in rows:
        choices, reason = household_options(db, household, installers, now)
        options[household["request_id"]] = choices
        reasons[household["request_id"]] = reason
    caps0 = tuple(base_capacities(rows, installers))
    classes = installer_classes(rows, installers, options)
    nodes = [0]
    memo = {}

    def ranked(outcomes):
        unique = {}
        for outcome in outcomes:
            unique.setdefault(outcome["signature"], outcome)
        ordered = sorted(unique.values(),
                         key=lambda item: (-item["placed"], -item["score"], item["signature"]))
        return ordered[:limit]

    def solve(index, capacities):
        if index == len(rows):
            return [{"placed": 0, "score": 0, "signature": (), "chosen": ()}]
        key = (index, capacities)
        if key in memo:
            return memo[key]
        nodes[0] += 1
        if nodes[0] > budget:
            raise ValueError("Survey batch exceeds the search limit; narrow the household set")
        household = rows[index]
        request_id = household["request_id"]
        outcomes = list(solve(index + 1, capacities))
        seen = set()
        for option_index, option in enumerate(options[request_id]):
            position = option["position"]
            canonical = (classes[position], capacities[position])
            if canonical in seen:
                # An interchangeable installer with the same spare capacity is
                # equivalent; the smaller identifier wins the tie-break.
                continue
            seen.add(canonical)
            next_caps = list(capacities)
            feasible = True
            for where, change in option["delta"]:
                next_caps[where] += change
                if next_caps[where] < 0:
                    feasible = False
                    break
            if not feasible:
                continue
            item_id = installers[position]["item"]["item_id"]
            for outcome in solve(index + 1, tuple(next_caps)):
                outcomes.append({
                    "placed": outcome["placed"] + 1,
                    "score": outcome["score"] + option["offer"]["score"],
                    "signature": tuple(sorted(outcome["signature"] + ((request_id, item_id),))),
                    "chosen": ((request_id, item_id, option_index),) + outcome["chosen"],
                })
        memo[key] = ranked(outcomes)
        return memo[key]

    solutions = solve(0, caps0)
    return solutions, nodes[0], reasons, options


def plan_payload(db, solution, rows, installers, options, now, rank):
    allocations = []
    lookup = {household["request_id"]: household for household in rows}
    for request_id, item_id, option_index in solution["chosen"]:
        household = lookup[request_id]
        option = options[request_id][option_index]
        held = household["held"]
        keep = option["keep"]
        if keep:
            survey_at = survey_of(held)
            details = stored_details(held)
            mode = "kept"
        else:
            survey_at = option["offer"]["details"]["survey_at"]
            details = option["offer"]["details"]
            mode = "moved" if held is not None else "new"
        allocations.append({
            "request_id": request_id,
            "request_revision": household["request"]["revision"],
            "item_id": item_id,
            "item_revision": option["offer"]["item_revision"],
            "units": option["units"],
            "score": option["offer"]["score"],
            "components": option["offer"]["components"],
            "survey_at": survey_at,
            "details": details,
            "mode": mode,
            "original_commitment_id": held["commitment_id"] if held is not None else None,
            "original_item_id": held["item_id"] if held is not None else None,
            "promised_survey_at": promise_of(held),
        })
    allocations.sort(key=lambda allocation: allocation["request_id"])
    return {
        "plan_id": f"plan-{rank}",
        "households": len(allocations),
        "total_score": sum(allocation["score"] for allocation in allocations),
        "allocations": allocations,
    }


def unplaced_entries(rows, excluded, reasons, plans):
    placed = set()
    if plans:
        placed = {allocation["request_id"] for allocation in plans[0]["allocations"]}
    entries = []
    for request_id, reason in excluded.items():
        entries.append({"request_id": request_id, "reason": reason})
    for household in rows:
        request_id = household["request_id"]
        if request_id in placed:
            continue
        if reasons.get(request_id) is not None:
            reason = reasons[request_id]
        else:
            reason = "capacity"
        entries.append({"request_id": request_id, "reason": reason})
    entries.sort(key=lambda entry: entry["request_id"])
    return entries


def count_reasons(entries):
    counts = {}
    for entry in entries:
        counts[entry["reason"]] = counts.get(entry["reason"], 0) + 1
    return counts


def schedule(db, data):
    audience = token(data["audience"], "audience")
    identity = token(data["batch_id"], "batch_id")
    if data.get("as_of") is None:
        raise ValueError("as_of is required to schedule a survey batch")
    now = instant(data["as_of"], "as_of")
    limit = integer(data.get("plan_limit", PLAN_LIMIT), "plan_limit", 1, 5)
    request_ids = labels(data["request_ids"], "request_ids", MAX_HOUSEHOLDS)
    if not request_ids:
        raise ValueError("A survey batch needs at least one household")
    digest = payload_hash([audience, request_ids, data["as_of"], limit])
    stored = db.execute("SELECT audience,digest FROM survey_batch_snapshots WHERE batch_id=?",
                        (identity,)).fetchone()
    if stored:
        if tuple(stored) != (audience, digest):
            raise ServiceError(409, "batch_conflict", "Batch identifiers cannot be reused")
        return read_batch(db, {"batch_id": identity, "audience": audience})
    households = live_households(db, request_ids, audience, now)
    installers = batch_installers(db, households, now)
    rows, excluded = searchable(households, now)
    solutions, nodes, reasons, options = search_plans(db, rows, installers, now, limit)
    plans = [plan_payload(db, solution, rows, installers, options, now, rank)
             for rank, solution in enumerate(solutions, 1)]
    unplaced = unplaced_entries(rows, excluded, reasons, plans)
    exclusions = count_reasons(unplaced)
    revisions = {household["request_id"]: household["request"]["revision"]
                 for household in households}
    best = plans[0] if plans else {"plan_id": None, "households": 0,
                                   "total_score": 0, "allocations": []}
    db.execute("INSERT INTO survey_batch_snapshots VALUES(?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
               (identity, audience, now, encode(request_ids), encode(revisions), digest,
                encode(plans), encode(unplaced), encode(exclusions)))
    return {**best, "batch_id": identity, "audience": audience, "as_of": now,
            "request_ids": request_ids, "request_revisions": revisions,
            "plans": plans, "unplaced": unplaced, "exclusions": exclusions,
            "search_nodes": nodes}


def read_batch(db, data):
    identity = token(data["batch_id"], "batch_id")
    audience = token(data["audience"], "audience")
    plan_id = data.get("plan_id")
    if plan_id is not None:
        plan_id = token(plan_id, "plan_id")
    row = db.execute("SELECT * FROM survey_batch_snapshots WHERE batch_id=? AND audience=?",
                     (identity, audience)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_batch", "No survey batch for the current audience")
    plans = json.loads(row["plans"])
    best = plans[0] if plans else {"plan_id": None, "households": 0,
                                   "total_score": 0, "allocations": []}
    result = {**best, "batch_id": row["batch_id"], "audience": row["audience"],
              "as_of": row["as_of"], "request_ids": json.loads(row["request_ids"]),
              "request_revisions": json.loads(row["request_revisions"]),
              "plans": plans, "unplaced": json.loads(row["unplaced"]),
              "exclusions": json.loads(row["exclusions"])}
    if plan_id is not None:
        plan = next((item for item in plans if item["plan_id"] == plan_id), None)
        if plan is None:
            raise ServiceError(404, "unknown_plan", "No such plan in the stored batch")
        result.update(plan)
    return result


# ---------------------------------------------------------------------------
# New reservations created by reassignment
# ---------------------------------------------------------------------------

def carry_promise(details, original):
    if original is None:
        return details
    return {**details, "promised_survey_at": original}


def create_hold(db, commitment_id, request, item, offer, audience, now, promise):
    """Insert a held reservation with a self-contained decision record."""
    if not (request["valid_from"] <= now < request["valid_until"]):
        raise ServiceError(409, "request_out_of_window",
                           "The request is outside its open interval")
    decision_id = identifier("sd-", commitment_id)
    details = carry_promise(offer["details"], promise)
    candidate_row = {
        "item_id": item["item_id"], "item_revision": item["revision"],
        "score": offer["score"], "remaining": current_capacity(db, item, now),
        "components": offer["components"], "details": details,
    }
    expiry = min(now + SETTLE_SECONDS, request["valid_until"])
    if expiry <= now:
        raise ValueError("The request has no remaining validity for a hold")
    if db.execute("SELECT 1 FROM routing_decisions WHERE decision_id=?",
                  (decision_id,)).fetchone() is None:
        db.execute("INSERT INTO routing_decisions VALUES(?,?,?,?,?,?,?,?,?)",
                   (decision_id, request["request_id"], request["revision"], audience,
                    now, expiry, encode([candidate_row]), encode({}),
                    payload_hash([decision_id, commitment_id])))
    db.execute("INSERT INTO referral_slots_ledger VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (commitment_id, decision_id, request["request_id"], request["revision"],
                item["item_id"], item["revision"], audience, request["units"],
                encode(details), "held", now, expiry, now))
    return {"commitment_id": commitment_id, "decision_id": decision_id,
            "item_id": item["item_id"], "item_revision": item["revision"],
            "units": request["units"], "survey_at": offer["details"]["survey_at"],
            "expires_at": expiry}


def release_hold(db, commitment_id, now):
    db.execute("UPDATE referral_slots_ledger SET state='released',updated_at=? "
               "WHERE commitment_id=? AND state='held'", (now, commitment_id))


# ---------------------------------------------------------------------------
# Single reassignment
# ---------------------------------------------------------------------------

def lookup_reassignment(db, identity, audience):
    row = db.execute("SELECT * FROM survey_reassignments WHERE reassignment_id=? AND audience=?",
                     (identity, audience)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_reassignment",
                           "No survey reassignment for the current audience")
    return json.loads(row["receipt"])


def reassign(db, data):
    identity = token(data["reassignment_id"], "reassignment_id")
    audience = token(data["audience"], "audience")
    old_commitment = token(data["commitment_id"], "commitment_id")
    item_id = token(data["item_id"], "item_id")
    now = instant(data["as_of"], "as_of")
    digest = payload_hash([audience, old_commitment, item_id])
    stored = db.execute("SELECT audience,digest,receipt FROM survey_reassignments "
                        "WHERE reassignment_id=?", (identity,)).fetchone()
    if stored:
        if (stored["audience"], stored["digest"]) != (audience, digest):
            raise ServiceError(409, "reassignment_conflict",
                               "Reassignment identifiers cannot be reassigned")
        return json.loads(stored["receipt"])
    old = db.execute("SELECT * FROM referral_slots_ledger WHERE commitment_id=? AND audience=?",
                     (old_commitment, audience)).fetchone()
    if old is None:
        raise ServiceError(404, "unknown_commitment",
                           "No matching commitment for the current audience")
    if old["state"] == "committed":
        raise ServiceError(409, "commitment_confirmed",
                           "A confirmed reservation keeps its original installer")
    if old["state"] != "held" or old["expires_at"] <= now:
        raise ServiceError(409, "commitment_not_held",
                           "Only an unexpired held reservation can be reassigned")
    request = profiles.authorize(profiles.get(db, old["request_id"]), audience)
    if request["revision"] != old["request_revision"]:
        raise ServiceError(409, "stale_request", "Refresh the survey lead before reassigning")
    profiles.require_live(request, now)
    item = supply.get(db, item_id)
    if item["status"] != "available":
        raise ServiceError(409, "stale_supply", "The installer is not currently available")
    if item["item_id"] == old["item_id"]:
        raise ValueError("The new installer must differ from the current one")
    reason, offer = candidate(db, item, request, now)
    if reason is not None:
        raise ServiceError(409, "eligibility_changed", "The installer is no longer eligible")
    original = promise_of(old)
    if not promise_met(old, offer["details"]["survey_at"]):
        raise ServiceError(
            409, "promise_later",
            "A reassigned survey cannot be later than the original appointment",
            {"promise_survey_at": original,
             "offered_survey_at": offer["details"]["survey_at"]},
        )
    spare = current_capacity(db, item, now)
    if spare < request["units"]:
        raise ServiceError(409, "exhausted_supply",
                           "The installer has no spare capacity",
                           {"available": spare, "required": request["units"]})
    replacement = identifier("sc-", identity, old["request_id"])
    release_hold(db, old_commitment, now)
    created = create_hold(db, replacement, request, item, offer, audience, now, original)
    receipt = {
        "reassignment_id": identity, "audience": audience,
        "request_id": request["request_id"], "old_commitment_id": old_commitment,
        "old_item_id": old["item_id"], "commitment_id": replacement,
        "item_id": item["item_id"], "item_revision": item["revision"],
        "units": request["units"], "state": "held",
        "survey_at": created["survey_at"], "promised_survey_at": original,
        "expires_at": created["expires_at"], "as_of": now,
    }
    db.execute("INSERT INTO survey_reassignments VALUES(?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
               (identity, audience, old_commitment, replacement, item["item_id"],
                digest, encode(receipt)))
    return receipt


def read_reassignment(db, data):
    return lookup_reassignment(db, token(data["reassignment_id"], "reassignment_id"),
                               token(data["audience"], "audience"))


# ---------------------------------------------------------------------------
# Batch adoption
# ---------------------------------------------------------------------------

def lookup_adoption(db, identity, audience):
    row = db.execute("SELECT * FROM survey_batch_adoptions WHERE adoption_id=? AND audience=?",
                     (identity, audience)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_adoption",
                           "No batch adoption for the current audience")
    return json.loads(row["receipt"])


def _blocked(blockers):
    raise ServiceError(409, "batch_conflict",
                       "The batch cannot be adopted against current state",
                       {"blockers": blockers})


def _batch_snapshot(db, batch_id, audience):
    row = db.execute("SELECT * FROM survey_batch_snapshots WHERE batch_id=? AND audience=?",
                     (batch_id, audience)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_batch", "No survey batch for the current audience")
    return row


def adopt(db, data):
    identity = token(data["adoption_id"], "adoption_id")
    audience = token(data["audience"], "audience")
    batch_id = token(data["batch_id"], "batch_id")
    plan_id = token(data["plan_id"], "plan_id")
    now = instant(data["as_of"], "as_of")
    digest = payload_hash([audience, batch_id, plan_id])
    stored = db.execute("SELECT audience,batch_id,plan_id,digest,receipt "
                        "FROM survey_batch_adoptions WHERE adoption_id=?", (identity,)).fetchone()
    if stored:
        if (stored["audience"], stored["batch_id"], stored["plan_id"],
                stored["digest"]) != (audience, batch_id, plan_id, digest):
            raise ServiceError(409, "adoption_conflict",
                               "Adoption identifiers cannot be reassigned")
        return json.loads(stored["receipt"])
    row = _batch_snapshot(db, batch_id, audience)
    plans = json.loads(row["plans"])
    plan = next((item for item in plans if item["plan_id"] == plan_id), None)
    if plan is None:
        raise ServiceError(404, "unknown_plan", "No such plan in the stored batch")
    if now < row["as_of"]:
        raise ValueError("Adoption cannot precede the batch snapshot")
    return _adopt_plan(db, identity, audience, batch_id, plan_id, plan, now, digest)


def _adopt_plan(db, identity, audience, batch_id, plan_id, plan, now, digest):
    blockers, actions = [], []
    for allocation in plan["allocations"]:
        request_id = allocation["request_id"]
        request = profiles.get(db, request_id)
        if request["audience"] != audience:
            blockers.append({"request_id": request_id, "reason": "unknown_request"})
            continue
        if request["revision"] != allocation["request_revision"]:
            blockers.append({"request_id": request_id, "reason": "stale_request",
                             "snapshot_revision": allocation["request_revision"],
                             "current_revision": request["revision"]})
            continue
        fixed = committed_row(db, request_id)
        if fixed is not None:
            # A confirmation posted before this adoption keeps its agreement.
            actions.append({"request_id": request_id, "mode": "committed",
                            "commitment_id": fixed["commitment_id"],
                            "item_id": fixed["item_id"],
                            "survey_at": survey_of(fixed),
                            "promised_survey_at": promise_of(fixed),
                            "units": fixed["units"]})
            continue
        item = supply.get(db, allocation["item_id"])
        if item["revision"] != allocation["item_revision"] or item["status"] != "available":
            blockers.append({"request_id": request_id, "reason": "stale_supply",
                             "snapshot_revision": allocation["item_revision"],
                             "current_revision": item["revision"]})
            continue
        held = active_hold(db, request_id, now)
        keep = is_kept(held, request, item)
        original = promise_of(held)
        # A kept hold keeps its stored appointment, so only a reassignment
        # has to be checked against the original promise.
        if not keep and original is not None and allocation["survey_at"] > original:
            blockers.append({"request_id": request_id, "reason": "promise_later",
                             "promise_survey_at": original,
                             "offered_survey_at": allocation["survey_at"]})
            continue
        actions.append({"request_id": request_id, "mode": "kept" if keep else "moved",
                        "commitment_id": held["commitment_id"] if keep else None,
                        "old_commitment_id": held["commitment_id"] if held is not None else None,
                        "item": item, "units": request["units"], "request": request,
                        "survey_at": allocation["survey_at"],
                        "score": allocation["score"],
                        "components": allocation["components"],
                        "details": allocation["details"],
                        "promise_survey_at": original})
    if blockers:
        _blocked(blockers)
    actions.sort(key=lambda action: action["request_id"])
    for action in actions:
        if action["mode"] == "moved" and action["old_commitment_id"] is not None:
            release_hold(db, action["old_commitment_id"], now)
    adopted = []
    moves = []
    for action in actions:
        request_id = action["request_id"]
        if action["mode"] == "committed":
            adopted.append({"request_id": request_id, "mode": "committed",
                            "commitment_id": action["commitment_id"],
                            "item_id": action["item_id"],
                            "survey_at": action["survey_at"],
                            "promised_survey_at": action["promised_survey_at"],
                            "units": action["units"], "state": "committed"})
            continue
        if action["mode"] == "kept":
            row = db.execute("SELECT * FROM referral_slots_ledger WHERE commitment_id=?",
                             (action["commitment_id"],)).fetchone()
            adopted.append({"request_id": request_id, "mode": "kept",
                            "commitment_id": row["commitment_id"],
                            "old_commitment_id": None,
                            "item_id": row["item_id"],
                            "survey_at": survey_of(row),
                            "promised_survey_at": promise_of(row),
                            "units": row["units"], "state": "held"})
            continue
        item, request = action["item"], action["request"]
        spare = current_capacity(db, item, now)
        if spare < request["units"]:
            _blocked([{"request_id": request_id, "reason": "capacity",
                       "available": spare, "required": request["units"]}])
        replacement = identifier("sc-", identity, request_id)
        offer = {"item_id": item["item_id"], "item_revision": item["revision"],
                 "score": action["score"], "components": action["components"],
                 "details": action["details"]}
        created = create_hold(db, replacement, request, item, offer, audience, now,
                              action["promise_survey_at"])
        moves.append((identity, request_id, item["item_id"],
                      action["old_commitment_id"], replacement, "moved",
                      action["promise_survey_at"], created["survey_at"], request["units"]))
        adopted.append({"request_id": request_id, "mode": "moved",
                        "commitment_id": replacement,
                        "old_commitment_id": action["old_commitment_id"],
                        "item_id": item["item_id"],
                        "survey_at": created["survey_at"],
                        "promised_survey_at": action["promise_survey_at"],
                        "units": request["units"], "state": "held",
                        "expires_at": created["expires_at"]})
    adopted.sort(key=lambda entry: entry["request_id"])
    receipt = {
        "adoption_id": identity, "audience": audience, "batch_id": batch_id,
        "plan_id": plan_id, "as_of": now, "state": "adopted",
        "allocations": adopted,
        "households": plan["households"],
        "total_score": plan["total_score"],
        "moved": sum(1 for entry in adopted if entry["mode"] == "moved"),
        "kept": sum(1 for entry in adopted if entry["mode"] == "kept"),
        "kept_confirmed": sum(1 for entry in adopted if entry["mode"] == "committed"),
        "promises": {entry["request_id"]: entry["promised_survey_at"] for entry in adopted},
    }
    db.execute("INSERT INTO survey_batch_adoptions VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP)",
               (identity, audience, batch_id, plan_id, digest, encode(receipt)))
    if moves:
        db.executemany("INSERT INTO survey_batch_moves VALUES(?,?,?,?,?,?,?,?,?)", moves)
    return receipt


def read_adoption(db, data):
    return lookup_adoption(db, token(data["adoption_id"], "adoption_id"),
                           token(data["audience"], "audience"))


# ---------------------------------------------------------------------------
# Household read-back
# ---------------------------------------------------------------------------

def _latest(db, request_id):
    return db.execute(
        "SELECT * FROM referral_slots_ledger WHERE request_id=? AND state<>'released' "
        "ORDER BY updated_at DESC, created_at DESC, commitment_id DESC LIMIT 1",
        (request_id,),
    ).fetchone()


def _origin(db, commitment_id, state):
    if commitment_id is None:
        return None, None
    move = db.execute("SELECT adoption_id,mode FROM survey_batch_moves "
                      "WHERE new_commitment_id=? ORDER BY adoption_id LIMIT 1",
                      (commitment_id,)).fetchone()
    if move is not None:
        return move["mode"], move["adoption_id"]
    single = db.execute("SELECT reassignment_id FROM survey_reassignments "
                        "WHERE new_commitment_id=?", (commitment_id,)).fetchone()
    if single is not None:
        return "reassigned", single["reassignment_id"]
    return "original", None


def arrangement(db, request_id, now):
    row = _latest(db, request_id)
    if row is None:
        return {"request_id": request_id, "state": "none", "effective_state": "none",
                "commitment_id": None, "item_id": None, "item_revision": None,
                "units": None, "survey_at": None, "promised_survey_at": None,
                "origin": None, "origin_id": None, "updated_at": None}
    effective = row["state"]
    if effective == "held" and row["expires_at"] <= now:
        effective = "expired"
    origin, origin_id = _origin(db, row["commitment_id"], row["state"])
    return {"request_id": request_id, "state": row["state"],
            "effective_state": effective, "commitment_id": row["commitment_id"],
            "request_revision": row["request_revision"],
            "item_id": row["item_id"], "item_revision": row["item_revision"],
            "units": row["units"], "survey_at": survey_of(row),
            "promised_survey_at": promise_of(row) if effective in {"held", "committed"} else None,
            "origin": origin, "origin_id": origin_id, "updated_at": row["updated_at"]}


def household_schedule(db, data):
    audience = token(data["audience"], "audience")
    if data.get("as_of") is None:
        raise ValueError("as_of is required to read household arrangements")
    now = instant(data["as_of"], "as_of")
    if data.get("batch_id") is not None:
        batch_id = token(data["batch_id"], "batch_id")
        request_ids = read_batch(db, {"batch_id": batch_id, "audience": audience})["request_ids"]
    else:
        request_ids = labels(data["request_ids"], "request_ids", MAX_HOUSEHOLDS)
        if not request_ids:
            raise ValueError("Name at least one household")
    households = []
    for request_id in request_ids:
        profiles.authorize(profiles.get(db, request_id), audience)
        households.append(arrangement(db, request_id, now))
    return {"audience": audience, "at": now, "households": households}
