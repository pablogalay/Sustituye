"""Business logic, split by concern. The names below are re-exported so existing
``from app.services import ...`` imports keep working."""
from .assignment import assign_manually, assign_substitute, refill
from .hallway import HALLWAY_POST_LABELS, HALLWAY_POSTS, WEEKDAYS, assign_hallway_duties, ensure_hallway_duties_for_date, read_hallway_roster, school_slots_for
from .locking import lock_loads, lock_sessions, lock_teachers
from .transactions import retried
from .sessions import InvalidSession, require_session, session_is_valid
from .notifications import _deliver_email, _place_names, send_absence_updated_email, send_history_corrected_email, send_substitution_cancelled_email, send_substitution_email

__all__ = ['assign_substitute', 'assign_manually', 'refill', 'HALLWAY_POST_LABELS', 'HALLWAY_POSTS', 'WEEKDAYS',
           'assign_hallway_duties', 'ensure_hallway_duties_for_date', 'read_hallway_roster', 'school_slots_for', 'lock_loads', 'lock_sessions', 'lock_teachers', 'retried', 'InvalidSession', 'require_session', 'session_is_valid', '_deliver_email', '_place_names',
           'send_absence_updated_email', 'send_history_corrected_email', 'send_substitution_cancelled_email', 'send_substitution_email']
