"""Who did what: ``operations`` and ``record_changes`` (Phase 1C.2, design 1.4, 7.3 and 7.4).

Every request that changes something writes ONE operation, and every need (absence or
corridor post) it creates or changes leaves a ``record_changes`` row with its state before
and after. The database refuses at COMMIT a need changed without it (migration 015).

``Recorder`` writes the operation the first time something asks for its id, so a request that
ends up changing nothing leaves no empty operation. Ask for it only AFTER taking the locks:
``occurred_at`` is the clock at that moment, and an operation closing an assignment cannot be
earlier than the one that opened it.
"""
import hashlib
from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from ..models import Absence, HallwayDuty, Operation, RecordChange

ADMIN_USER_LABEL_LENGTH = len('ADMIN:') + 32

# The columns that define each need. The projected ones (substitute_teacher_id, and teacher_id
# and weight of a post) are not here: duty_assignments is their history.
_NEEDS = {
    Absence: ('ABSENCE', ('date', 'timeslot_id', 'absent_teacher_id', 'class_group_id', 'classroom_id', 'task_left', 'observations', 'status')),
    HallwayDuty: ('HALLWAY_POST', ('date', 'timeslot_id', 'post', 'status')),
}


@dataclass(frozen=True)
class Actor:
    type: str
    teacher_id: int | None = None
    label: str | None = None


SYSTEM = Actor('SYSTEM')
SYNC = Actor('SYNC')


def actor_of(user: dict) -> Actor:
    """The authenticated user. An administrator has no row in ``teachers``: the label tells
    one from another without storing the address (same rule as idempotency.actor_scope)."""
    if user.get('role') == 'teacher': return Actor('TEACHER', user['teacher_id'])
    if user.get('role') == 'sync': return SYNC
    return Actor('ADMIN', label='ADMIN:' + hashlib.sha256(str(user.get('sub') or '').encode('utf-8')).hexdigest()[:32])


def snapshot(need) -> dict:
    """The columns that define a need, as JSON values."""
    values = {column: getattr(need, column) for column in _NEEDS[type(need)][1]}
    return {column: value.isoformat() if isinstance(value, date) else value for column, value in values.items()}


class Recorder:
    """The operation of one request (or job) and the changes of needs it makes."""

    def __init__(self, db: Session, kind: str, actor: Actor, reason: str | None = None):
        if kind == 'CORRECTION' and not (reason and reason.strip()): raise ValueError('a CORRECTION needs a reason')
        self.db, self.kind, self.actor, self.reason = db, kind, actor, reason
        self._operation: Operation | None = None

    @property
    def used(self) -> bool: return self._operation is not None

    @property
    def operation(self) -> Operation:
        if self._operation is None:
            self._operation = Operation(kind=self.kind, actor_type=self.actor.type, actor_teacher_id=self.actor.teacher_id,
                                        actor_label=self.actor.label, reason=self.reason)
            self.db.add(self._operation); self.db.flush()
        return self._operation

    @property
    def id(self) -> int: return self.operation.id

    def _record(self, need, action: str, before: dict | None, after: dict) -> None:
        self.db.add(RecordChange(operation_id=self.id, entity_type=_NEEDS[type(need)][0], entity_id=need.id, action=action, before=before, after=after))
        self.db.flush()

    def created(self, need) -> None:
        self._record(need, 'CREATE', None, snapshot(need))

    def corrected(self, old, before: dict, new) -> None:
        """``new`` takes the place of ``old`` (D-03): each of them keeps its own CORRECT row."""
        self._record(old, 'CORRECT', before, snapshot(old))
        self._record(new, 'CORRECT', before, snapshot(new))

    def changed(self, need, action: str, before: dict) -> bool:
        """Records the change since ``before``; False, writing nothing, when there is none."""
        after = snapshot(need)
        if after == before: return False
        self._record(need, action, before, after)
        return True
