"""Deterministic action policy (levels L0-L5). No LLM involvement — code only.

The model may PROPOSE actions; this module decides what is allowed and what
confirmation it requires. Unknown actions are denied by default.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    level: str
    confirmation_required: bool
    reason: str
    policy_version: str = "1.0"


# action -> (level, allowed, confirmation_required)
_RULES: dict[str, tuple[str, bool, bool]] = {
    # L0 — read/analyze: automatic
    "note.read": ("L0", True, False),
    "today.read": ("L0", True, False),
    "task.read": ("L0", True, False),
    "drive.read": ("L0", True, False),
    "gmail.read": ("L0", True, False),
    "calendar.read": ("L0", True, False),
    "wiki.read": ("L0", True, False),
    "travelon.read": ("L0", True, False),  # read-only XML report, never writes
    "power.read": ("L0", True, False),  # R8.2 home power / Deye, read-only
    "money.read": ("L0", True, False),  # R19 monobank operations, personal, read-only
    "health.read": ("L0", True, False),  # R16 Garmin numbers, personal, read-only
    # L1 — internal writes: automatic (undo-able)
    "raw_event.create": ("L1", True, False),
    "memory.candidate_create": ("L1", True, False),
    "wiki.write": ("L1", True, False),  # internal knowledge page (reversible, audited)
    "wiki.archive": ("L1", True, False),
    "proposal.create": ("L1", True, False),
    # L2 — reversible personal writes: explicit user intent (button/command)
    "task.create_via_approval": ("L2", True, True),
    "task.cancel": ("L2", True, True),
    "task.complete": ("L2", True, True),
    "proposal.reject": ("L2", True, True),
    "proposal.edit": ("L2", True, True),
    "memory.confirm": ("L2", True, True),
    "memory.reject": ("L2", True, True),
    "memory.supersede": ("L2", True, True),
    "google.connect": ("L2", True, True),  # OAuth consent IS the confirmation
    "google.disconnect": ("L2", True, True),
    "goal.create": ("L2", True, True),  # the /goal command IS the confirmation
    "goal.update": ("L2", True, True),
    "habit.create": ("L2", True, True),
    "habit.log": ("L2", True, True),  # toggle is reversible
    "reminder.schedule": ("L2", True, False),  # follows an approved task
    "reminder.cancel": ("L2", True, False),
    # L3/L4 — external writes/communication
    "calendar.respond": ("L3", True, True),  # OWN attendance RSVP (preview+confirm)
    "calendar.create": ("L3", True, True),  # new event, own calendar, no invitees
    "calendar.write": ("L3", False, True),  # editing/deleting events stays denied
    "email.draft": ("L3", True, True),  # draft-only (preview+confirm); SENDING stays denied
    # R8.2: inverter time-of-use write (grid pre-charge) — preview + button,
    # original table restored on schedule; voltage-SOC stations excluded.
    "inverter.control": ("L3", True, True),
    # R13.4: the phases Google Sheet — created after preview + button; that
    # one approval covers keeping THAT bot-created file in sync (drive.file).
    "phases.sheet": ("L3", True, True),
    # R17b: the week's workouts into the owner's OWN Garmin Connect calendar —
    # plan preview + ✅; nothing is deleted or sent to anyone.
    "workout.schedule": ("L3", True, True),
    "email.send": ("L4", False, True),
    "crm.write": ("L4", False, True),
    "post.publish": ("L4", False, True),
    # L5 — never automated
    "payment.execute": ("L5", False, True),
    "trading.execute": ("L5", False, True),
    "data.hard_delete": ("L5", False, True),
}


def evaluate(action: str) -> PolicyDecision:
    rule = _RULES.get(action)
    if rule is None:
        return PolicyDecision(False, "L?", True, f"UNKNOWN_ACTION_DENIED:{action}")
    level, allowed, confirm = rule
    if not allowed:
        return PolicyDecision(False, level, confirm, f"UNSUPPORTED_IN_ROUND:{action}")
    return PolicyDecision(True, level, confirm, "OK")


class PolicyDenied(Exception):
    def __init__(self, action: str, decision: PolicyDecision):
        self.action = action
        self.decision = decision
        super().__init__(f"denied {action}: {decision.reason}")
