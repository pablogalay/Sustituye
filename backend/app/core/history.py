"""Vocabulary of the permanent history schema (Phase 1B).

These values are enforced in PostgreSQL by CHECK constraints and triggers created in
migration 009_history_schema (the migration keeps its own literal copy, so later edits
here never rewrite an applied migration). Nothing in the running application writes
history rows yet: the services start doing so in Phase 1C.

Semantics worth knowing before using the tables:

* ``duty_assignments`` holds one row per stretch of time a teacher was assigned to a need
  (an absence to cover, or a corridor post). Rows are never deleted; a reassignment closes
  the old row and inserts a new one whose ``replaces_assignment_id`` points back to it.
* ``status`` says what happened to the *assignment*, not whether the activity was done.
  ``COMPLETED`` only means "it was still assigned when the session ended".
  ``completion_evidence`` says how much we know about the activity actually happening:

  - ``SESSION_ENDED``   closed automatically when the session ended; nobody confirmed it.
  - ``LEGACY_RECORD``   imported from the pre-history data: the assignment is known, the
                        realisation was never verified (only valid for ``mode='LEGACY'``).
  - ``ADMIN_CONFIRMED`` an administrator confirmed it happened (``confirmed_operation_id``).
  - ``UNKNOWN``         completed, but nothing is known about the realisation.

  "Not performed" is not a completion: the row is moved to ``ANNULLED`` through a
  ``CORRECTION`` operation with ``annulled_reason='NOT_PERFORMED'``.
* ``mode='LEGACY'`` rows may have unknown data: ``assigned_at``, ``closed_at``, ``weight``
  and ``availability_type`` are NULL when the old schema never recorded them.
* ``operations`` groups every row written by one user/system action (for instance a
  cascade reassignment closes and opens several assignments under one operation).
* ``record_changes`` is a polymorphic audit log: (``entity_type``, ``entity_id``) has no
  regular foreign key. A deferred constraint trigger checks at commit that the entity
  exists; entities are protected against physical deletion (absences and corridor posts
  by triggers, academic years by triggers and FKs). ``availability`` rows are still
  physically replaced by PUT /availability until Phase 1C versions them, so AVAILABILITY
  changes must not be written before that phase.
* ``availability.valid_from IS NULL`` means "start unknown": the row existed when the
  history migration ran (see the LEGACY_MIGRATION operation's ``occurred_at``), and nothing
  is known about earlier dates. It never means "valid since the beginning". Rows inserted
  afterwards get the Madrid date of insertion. ``valid_to IS NULL`` means still in force.
"""

ACADEMIC_YEAR_STATUSES = ('PLANNED', 'ACTIVE', 'CLOSED')

ACTOR_TYPES = ('ADMIN', 'TEACHER', 'SYNC', 'SCHEDULER', 'SYSTEM', 'LEGACY')

# Operation kinds foreseen by the Phase 1A design. Not a PostgreSQL enum: the column only
# requires an UPPER_SNAKE_CASE code, so new kinds need no migration.
OPERATION_KINDS = (
    'ABSENCE_CREATE', 'ABSENCE_UPDATE', 'ABSENCE_CANCEL', 'ABSENCE_CORRECT', 'SYNC_IMPORT',
    'AUTO_ASSIGN', 'MANUAL_ASSIGN', 'CASCADE_REASSIGN',
    'HALLWAY_GENERATE', 'HALLWAY_REASSIGN', 'DAILY_GENERATION',
    'SESSION_CLOSE', 'DAILY_CLOSE', 'COMPLETION_CONFIRM', 'CORRECTION',
    'AVAILABILITY_UPDATE', 'LOAD_ADJUSTMENT', 'BACKUP_EXPORT',
    'HALLWAY_CANCEL', 'SCHOOL_CLOSURE_CREATE', 'SCHOOL_CLOSURE_CANCEL',
    'ACADEMIC_YEAR_CREATE', 'ACADEMIC_YEAR_ACTIVATE', 'ACADEMIC_YEAR_CLOSE',
    'LEGACY_MIGRATION',
)

ENTITY_TYPES = ('ABSENCE', 'HALLWAY_POST', 'ACADEMIC_YEAR', 'AVAILABILITY')
CHANGE_ACTIONS = ('CREATE', 'UPDATE', 'CANCEL', 'CORRECT', 'CLOSE')

ACTIVITY_TYPES = ('SUBSTITUTION', 'HALLWAY')
ASSIGNMENT_MODES = ('AUTO', 'MANUAL', 'CASCADE', 'CORRECTION', 'LEGACY')
AVAILABILITY_TYPES = ('GUARD', 'SUPPORT', 'NONE')  # NULL = unknown (LEGACY only)
ASSIGNMENT_STATUSES = ('ASSIGNED', 'RELEASED', 'CANCELLED', 'COMPLETED', 'ANNULLED')
# Statuses that occupy the teacher and the need (exclusion constraint / unique indexes).
OCCUPYING_STATUSES = ('ASSIGNED', 'COMPLETED')
COMPLETION_EVIDENCE = ('SESSION_ENDED', 'LEGACY_RECORD', 'ADMIN_CONFIRMED', 'UNKNOWN')

NEED_STATUSES = ('ACTIVE', 'CANCELLED')
ABSENCE_SOURCES = ('MANUAL', 'SYNC', 'LEGACY')
HALLWAY_POST_SOURCES = ('GENERATED', 'LEGACY')

LOAD_ADJUSTMENT_KINDS = ('LEGACY_OPENING_BALANCE', 'MANUAL')

ACTIVE_YEAR_CODE = '2026-2027'
LEGACY_YEAR_CODE = 'LEGACY'


# Integrity errors raised by the history protections (migration 009): the triggers use
# SQLSTATE 23001 (restrict_violation) and these composite FKs tie an assignment to the
# date/session/year of its need. Endpoints translate them into 409 Conflict.
HISTORY_PROTECTION_CONSTRAINTS = frozenset({'fk_duty_assignments_absence', 'fk_duty_assignments_hallway_post'})


def is_history_protection(error) -> bool:
    """True when an IntegrityError comes from a history protection, not from any other
    constraint (those keep their previous behaviour)."""
    orig = getattr(error, 'orig', None)
    if getattr(orig, 'sqlstate', None) == '23001': return True
    return getattr(getattr(orig, 'diag', None), 'constraint_name', None) in HISTORY_PROTECTION_CONSTRAINTS
