"""Register the operator and customer entry points."""
from . import batches
from . import installer_roster as supply
from . import survey_leads as profiles
from . import routing as selection
from . import referral_slots as commitments
from . import visit_receipts as feedback


def configure(db):
    for component in (supply, profiles, selection, commitments, feedback, batches):
        component.configure(db)


ACTIONS = {
    "publish-installer": supply.publish,
    "set-installer-status": supply.supersede,
    "installer-history": supply.history,
    "inspect-supply": supply.read,
    "supply-coverage": supply.operating_summary,
    "publish-lead": profiles.publish,
    "survey-lead": profiles.read,
    "open-requests": profiles.account_queue,
    "request-changes": profiles.changes,
    "route-referral": selection.issue,
    "referral-shortlist": selection.read,
    "decision-drift": selection.decision_drift,
    "eligibility-summary": selection.diagnose,
    "hold-survey": commitments.hold,
    "confirm-referral": commitments.commit,
    "cancel-referral": commitments.release,
    "referral-receipt": commitments.read,
    "expire-holds": commitments.expire,
    "commitment-board": commitments.operation_board,
    "report-survey": feedback.record,
    "survey-report": feedback.read,
    "installer-performance": feedback.summary,
    "outcome-timeline": feedback.history,
    "reconcile-outcomes": feedback.reconcile,
    "check-postcode-coverage": selection.coverage_check,
    # Grouped survey scheduling and promise-preserving reassignment.
    "schedule-survey-batch": batches.schedule,
    "plan-survey-batch": batches.schedule,
    "batch-surveys": batches.schedule,
    "survey-batch": batches.read_batch,
    "read-survey-batch": batches.read_batch,
    "survey-batch-plan": batches.read_batch,
    "adopt-survey-batch": batches.adopt,
    "adopt-batch": batches.adopt,
    "confirm-survey-batch": batches.adopt,
    "survey-adoption": batches.read_adoption,
    "batch-adoption": batches.read_adoption,
    "reassign-survey": batches.reassign,
    "reassign-hold": batches.reassign,
    "reschedule-survey": batches.reassign,
    "survey-reassignment": batches.read_reassignment,
    "reassignment-receipt": batches.read_reassignment,
    "household-schedule": batches.household_schedule,
    "survey-batch-board": batches.household_schedule,
    "survey-arrangements": batches.household_schedule,
}

REPLAY_ACTIONS = {
    "publish-installer", "publish-lead", "route-referral", "report-survey",
    "schedule-survey-batch", "plan-survey-batch", "batch-surveys",
    "adopt-survey-batch", "adopt-batch", "confirm-survey-batch",
    "reassign-survey", "reassign-hold", "reschedule-survey",
}
