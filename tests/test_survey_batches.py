"""Batch survey scheduling and promise-preserving reassignment."""
import json
from concurrent.futures import ThreadPoolExecutor

from .domain_support import DatabaseCase

MARKET = "eastern-grid"
AUDIENCE = "desk"
AT = 1796292000  # 2026-12-03T10:00:00Z
DAY = 86400

BASE_SPEC = {
    "postcode_prefixes": ["ln", "ln5"], "certifications": ["heat-qualified"],
    "systems": ["air-source"],
    "available": ["2026-12-03T10:00:00Z", "2026-12-20T10:00:00Z"],
    "minimum_kw": 3, "maximum_kw": 18, "lead_days": 1,
    "last_capacity_update": "2026-12-03T10:00:00Z", "quote_floor": 0,
}
CRITERIA = {
    "postcode": "ln57zy", "required_certificates": ["heat-qualified"],
    "system": "air-source", "power_kw": 10, "deadline": "2026-12-20T10:00:00Z",
    "budget": 7000, "allow_stale_capacity": "no",
}


class BatchCase(DatabaseCase):
    def installer(self, item_id, revision=1, capacity=2, **spec):
        record = {"item_id": item_id, "market": MARKET, "revision": revision,
                  "capacity": capacity, "spec": {**BASE_SPEC, **spec}}
        self.call("publish-installer", record)
        return record

    def lead_payload(self, request_id, revision=1, units=1, **criteria):
        return {"request_id": request_id, "revision": revision, "audience": AUDIENCE,
                "market": MARKET, "valid_from": AT - 60,
                "valid_until": AT + DAY,
                "units": units, "criteria": {**CRITERIA, **criteria}}

    def lead(self, request_id, revision=1, units=1, **criteria):
        payload = self.lead_payload(request_id, revision, units, **criteria)
        self.call("publish-lead", payload)
        return payload

    def batch(self, batch_id, request_ids, as_of=None, **extra):
        return self.call("schedule-survey-batch", {
            "audience": AUDIENCE, "batch_id": batch_id,
            "as_of": as_of if as_of is not None else AT,
            "request_ids": request_ids, **extra})

    def adopt(self, adoption_id, batch_id, plan_id="plan-1", as_of=None):
        return self.call("adopt-survey-batch", {
            "adoption_id": adoption_id, "audience": AUDIENCE, "batch_id": batch_id,
            "plan_id": plan_id, "as_of": as_of if as_of is not None else AT + 60})

    def hold(self, commitment_id, request_id, item_id, decision_id="decision-1", as_of=None):
        decision = self.call("route-referral", {
            "audience": AUDIENCE, "decision_id": decision_id, "request_id": request_id,
            "as_of": as_of if as_of is not None else AT})
        return self.call("hold-survey", {
            "audience": AUDIENCE, "decision_id": decision_id, "request_id": request_id,
            "commitment_id": commitment_id, "item_id": item_id,
            "as_of": as_of if as_of is not None else AT})


class SelectionTests(BatchCase):
    def test_prefers_more_households_then_total_score(self):
        self.installer("cheap-alpha", capacity=1, quote_floor=0)
        self.installer("pricey-beta", capacity=1, quote_floor=3900,
                       postcode_prefixes=["ln"])
        self.lead("household-a")
        self.lead("household-b")
        result = self.batch("batch-1", ["household-a", "household-b"])
        plan = result["plans"][0]
        self.assertEqual(plan["households"], 2)
        self.assertEqual(result["exclusions"], {})
        self.assertTrue(all(other["households"] <= plan["households"]
                            for other in result["plans"]))
        # Every plan of the same size is ordered by total recommendation score.
        same_size = [other for other in result["plans"] if other["households"] == 2]
        self.assertEqual([other["total_score"] for other in same_size],
                         sorted((other["total_score"] for other in same_size), reverse=True))

    def test_single_slot_takes_the_highest_total_score(self):
        self.installer("only-slot", capacity=1, quote_floor=0)
        self.lead("household-a", postcode="ln57zy")
        self.lead("household-b", postcode="ln99zz")  # shorter prefix match
        result = self.batch("batch-1", ["household-a", "household-b"])
        best = result["plans"][0]
        self.assertEqual(best["households"], 1)
        self.assertEqual([a["request_id"] for a in best["allocations"]], ["household-a"])
        self.assertEqual(result["exclusions"], {"capacity": 1})

    def test_units_stay_with_one_installer(self):
        self.installer("small-slot", capacity=1, quote_floor=0)
        self.installer("large-slot", capacity=2, quote_floor=0)
        self.lead("household-a", units=2)
        result = self.batch("batch-1", ["household-a"])
        allocation, = result["plans"][0]["allocations"]
        self.assertEqual(allocation["item_id"], "large-slot")
        self.assertEqual(allocation["units"], 2)

    def test_eligibility_rules_are_unchanged(self):
        self.installer("no-cert", certifications=["basic-pass"])
        self.lead("household-a")
        result = self.batch("batch-1", ["household-a"])
        self.assertEqual(result["households"], 0)
        self.assertEqual(result["exclusions"], {"no_eligible_installer": 1})
        self.assertEqual(result["unplaced"],
                         [{"request_id": "household-a", "reason": "no_eligible_installer"}])

    def test_confirmed_household_is_left_alone(self):
        self.installer("alpha")
        self.lead("household-a")
        self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        self.call("confirm-referral", {"audience": AUDIENCE, "commitment_id": "c-a",
                                       "as_of": AT + 1})
        result = self.batch("batch-1", ["household-a"])
        self.assertEqual(result["households"], 0)
        self.assertEqual(result["exclusions"], {"already_confirmed": 1})

    def test_batch_identifier_is_bound_to_its_query(self):
        self.installer("alpha")
        self.lead("household-a")
        self.batch("batch-1", ["household-a"])
        with self.assertRaises(Exception) as caught:
            self.batch("batch-1", ["household-a"], as_of=AT + 10)
        self.assertEqual(caught.exception.code, "batch_conflict")

    def test_read_back_reports_the_named_plan(self):
        self.installer("alpha")
        self.installer("beta", quote_floor=3900, postcode_prefixes=["ln"])
        self.lead("household-a")
        self.batch("batch-1", ["household-a"])
        stored = self.call("survey-batch", {"audience": AUDIENCE, "batch_id": "batch-1"})
        second = self.call("survey-batch", {"audience": AUDIENCE, "batch_id": "batch-1",
                                            "plan_id": "plan-2"})
        self.assertEqual(second["plan_id"], "plan-2")
        self.assertEqual(second["total_score"], stored["plans"][1]["total_score"])


class AdoptionTests(BatchCase):
    def test_adoption_releases_and_rebooks_inside_one_batch(self):
        self.installer("alpha", capacity=1)
        self.installer("beta", capacity=1, quote_floor=3900, postcode_prefixes=["ln"])
        self.lead("household-a")
        self.lead("household-b")
        batch = self.batch("batch-1", ["household-a", "household-b"])
        receipt = self.adopt("adopt-1", "batch-1", batch["plan_id"])
        self.assertEqual(receipt["state"], "adopted")
        self.assertEqual(receipt["households"], 2)
        self.assertEqual(receipt["moved"], 2)
        layout = self.call("household-schedule", {
            "audience": AUDIENCE, "as_of": AT + 60,
            "request_ids": ["household-a", "household-b"]})
        for household in layout["households"]:
            self.assertEqual(household["state"], "held")
            self.assertEqual(household["origin"], "moved")
            self.assertEqual(household["origin_id"], "adopt-1")

    def test_retry_does_not_consume_capacity_twice(self):
        self.installer("alpha", capacity=1)
        self.lead("household-a")
        batch = self.batch("batch-1", ["household-a"])
        with ThreadPoolExecutor(max_workers=6) as pool:
            receipts = list(pool.map(
                lambda _: self.adopt("adopt-1", "batch-1"),
                range(8)))
        self.assertEqual({json.dumps(receipt, sort_keys=True) for receipt in receipts},
                         {json.dumps(receipts[0], sort_keys=True)})
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM survey_batch_adoptions").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM referral_slots_ledger WHERE state='held'").fetchone()[0], 1)

    def test_confirmation_posted_first_keeps_the_original_agreement(self):
        self.installer("alpha", capacity=2, quote_floor=3900, postcode_prefixes=["ln"])
        self.installer("beta", capacity=2)
        self.lead("household-a")
        self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        self.batch("batch-1", ["household-a"])
        self.call("confirm-referral", {"audience": AUDIENCE, "commitment_id": "c-a",
                                       "as_of": AT + 30})
        adopted = self.adopt("adopt-1", "batch-1", as_of=AT + 40)
        self.assertEqual(adopted["allocations"][0]["mode"], "committed")
        self.assertEqual(adopted["allocations"][0]["commitment_id"], "c-a")
        self.assertEqual(self.call("referral-receipt", {"audience": AUDIENCE,
                                                        "commitment_id": "c-a"})["state"],
                         "committed")

    def test_reassignment_posted_first_blocks_the_old_confirmation(self):
        self.installer("alpha", capacity=2, quote_floor=3900, lead_days=3)
        self.installer("beta", capacity=2, lead_days=1)
        self.lead("household-a")
        self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        receipt = self.call("reassign-survey", {
            "audience": AUDIENCE, "reassignment_id": "reassign-1",
            "commitment_id": "c-a", "item_id": "beta", "as_of": AT + 30})
        self.assertEqual(receipt["state"], "held")
        self.assertEqual(receipt["item_id"], "beta")
        self.assertEqual(receipt["promised_survey_at"], AT + 3 * DAY)
        self.rejected("confirm-referral", {"audience": AUDIENCE, "commitment_id": "c-a",
                                           "as_of": AT + 40}, "invalid_transition", 409)
        moved = self.call("referral-receipt", {"audience": AUDIENCE,
                                               "commitment_id": "c-a"})
        self.assertEqual(moved["state"], "released")
        self.call("confirm-referral", {"audience": AUDIENCE,
                                       "commitment_id": receipt["commitment_id"],
                                       "as_of": AT + 41})

    def test_reassignment_cannot_be_later_than_the_original_promise(self):
        self.installer("alpha", lead_days=1)
        self.installer("slow-beta", lead_days=3)
        self.lead("household-a")
        self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        with self.assertRaises(Exception) as caught:
            self.call("reassign-survey", {
                "audience": AUDIENCE, "reassignment_id": "reassign-1",
                "commitment_id": "c-a", "item_id": "slow-beta", "as_of": AT + 30})
        self.assertEqual(caught.exception.code, "promise_later")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.call("referral-receipt", {"audience": AUDIENCE,
                                                        "commitment_id": "c-a"})["state"],
                         "held")

    def test_earlier_reassignment_is_accepted_and_read_back(self):
        self.installer("slow-alpha", lead_days=3)
        self.installer("fast-beta", lead_days=1)
        self.lead("household-a")
        self.hold("c-a", "household-a", "slow-alpha", decision_id="d-a")
        receipt = self.call("reassign-survey", {
            "audience": AUDIENCE, "reassignment_id": "reassign-1",
            "commitment_id": "c-a", "item_id": "fast-beta", "as_of": AT + 30})
        self.assertLess(receipt["survey_at"], receipt["promised_survey_at"])
        stored = self.call("survey-reassignment", {"audience": AUDIENCE,
                                                   "reassignment_id": "reassign-1"})
        self.assertEqual(stored, receipt)
        self.assertEqual(self.call("survey-reassignment", {
            "audience": AUDIENCE, "reassignment_id": "reassign-1"}), receipt)
        # Repeating the same reassignment returns the original receipt.
        self.assertEqual(self.call("reassign-survey", {
            "audience": AUDIENCE, "reassignment_id": "reassign-1",
            "commitment_id": "c-a", "item_id": "fast-beta", "as_of": AT + 60}), receipt)

    def test_reassignment_rejects_a_confirmed_booking(self):
        self.installer("alpha")
        self.installer("beta")
        self.lead("household-a")
        self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        self.call("confirm-referral", {"audience": AUDIENCE, "commitment_id": "c-a",
                                       "as_of": AT + 1})
        self.rejected("reassign-survey", {
            "audience": AUDIENCE, "reassignment_id": "reassign-1",
            "commitment_id": "c-a", "item_id": "beta", "as_of": AT + 30},
            "commitment_confirmed", 409)

    def test_adoption_rejects_a_later_survey_than_the_hold_promised(self):
        self.installer("early-alpha", lead_days=1, postcode_prefixes=["ln"])
        self.installer("late-beta", lead_days=5)
        self.lead("household-a")
        self.hold("c-a", "household-a", "early-alpha", decision_id="d-a")
        promise = self.call("referral-receipt", {"audience": AUDIENCE,
                                                 "commitment_id": "c-a"})["decision_details"]["survey_at"]
        # The batch prefers the hold's own installer until it is suspended.
        self.assertEqual(self.batch("batch-1", ["household-a"])["plans"][0]["allocations"][0]["item_id"],
                         "early-alpha")
        self.call("set-installer-status", {"item_id": "early-alpha",
                                           "expected_revision": 1, "status": "suspended"})
        fresh = self.batch("batch-2", ["household-a"], as_of=AT + 10)
        self.assertEqual(fresh["households"], 0)
        self.assertEqual(fresh["exclusions"], {"promise": 1})
        self.assertEqual(fresh["plans"][0]["allocations"], [])
        self.assertGreater(AT + 5 * DAY, promise)
        self.assertEqual(self.call("referral-receipt", {"audience": AUDIENCE,
                                                        "commitment_id": "c-a"})["state"],
                         "held")


class ReadBackTests(BatchCase):
    def test_reassignment_identifier_is_bound_to_its_input(self):
        self.installer("alpha", lead_days=3)
        self.installer("beta", lead_days=1)
        self.installer("gamma", lead_days=1)
        self.lead("household-a")
        self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        self.call("reassign-survey", {"audience": AUDIENCE, "reassignment_id": "reassign-1",
                                      "commitment_id": "c-a", "item_id": "beta",
                                      "as_of": AT + 30})
        self.rejected("reassign-survey", {"audience": AUDIENCE,
                                          "reassignment_id": "reassign-1",
                                          "commitment_id": "c-a", "item_id": "gamma",
                                          "as_of": AT + 40},
                      "reassignment_conflict", 409)

    def test_blocked_adoption_writes_nothing_and_keeps_the_old_hold(self):
        self.installer("alpha", capacity=1)
        self.lead("household-a")
        self.batch("batch-1", ["household-a"])
        # The request moves on after the batch snapshot, so adoption is refused.
        self.call("publish-lead", {**self.lead_payload("household-a"), "revision": 2})
        self.rejected("adopt-survey-batch", {
            "adoption_id": "adopt-1", "audience": AUDIENCE, "batch_id": "batch-1",
            "plan_id": "plan-1", "as_of": AT + 60}, "batch_conflict", 409)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM survey_batch_adoptions").fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM referral_slots_ledger").fetchone()[0], 0)

    def test_household_schedule_shows_current_arrangement(self):
        self.installer("alpha")
        self.lead("household-a")
        empty = self.call("household-schedule", {
            "audience": AUDIENCE, "as_of": AT, "request_ids": ["household-a"]})
        self.assertEqual(empty["households"][0]["state"], "none")
        self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        layout = self.call("household-schedule", {
            "audience": AUDIENCE, "as_of": AT, "request_ids": ["household-a"]})
        record, = layout["households"]
        self.assertEqual(record["state"], "held")
        self.assertEqual(record["origin"], "original")
        self.assertEqual(record["item_id"], "alpha")

    def test_expired_hold_reads_as_expired(self):
        self.installer("alpha")
        self.lead("household-a")
        held = self.hold("c-a", "household-a", "alpha", decision_id="d-a")
        layout = self.call("household-schedule", {
            "audience": AUDIENCE, "as_of": held["expires_at"],
            "request_ids": ["household-a"]})
        self.assertEqual(layout["households"][0]["effective_state"], "expired")

    def test_adoption_read_is_scoped_to_the_audience(self):
        self.installer("alpha")
        self.lead("household-a")
        self.batch("batch-1", ["household-a"])
        self.adopt("adopt-1", "batch-1")
        self.rejected("survey-adoption", {"audience": "outside", "adoption_id": "adopt-1"},
                      "unknown_adoption", 404)
