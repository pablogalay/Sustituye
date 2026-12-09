"""Business logic, split by concern. The names below are re-exported so existing
``from app.services import ...`` imports keep working."""
from .assignment import assign_substitute, credit_manual_assignment, release_substitute_credit
from .hallway import HALLWAY_POST_LABELS, HALLWAY_POSTS, WEEKDAYS, assign_hallway_duties, ensure_hallway_duties_for_date, read_hallway_roster, school_slots_for
from .locking import lock_sessions
from .sessions import InvalidSession, require_session, session_is_valid
from .notifications import _deliver_email, _place_names, send_absence_updated_email, send_substitution_cancelled_email, send_substitution_email

__all__ = ['assign_substitute', 'credit_manual_assignment', 'release_substitute_credit', 'HALLWAY_POST_LABELS', 'HALLWAY_POSTS', 'WEEKDAYS',
           'assign_hallway_duties', 'ensure_hallway_duties_for_date', 'read_hallway_roster', 'school_slots_for', 'lock_sessions', 'InvalidSession', 'require_session', 'session_is_valid', '_deliver_email', '_place_names',
           'send_absence_updated_email', 'send_substitution_cancelled_email', 'send_substitution_email']
