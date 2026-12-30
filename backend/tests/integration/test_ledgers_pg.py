"""Migration 015_projection_and_ledgers on a real PostgreSQL 16 (Phase 1C.2): the rules of the
needs and of the ledgers (design 1.6, 1.8, 3.5, 6.4, 7.3, 7.5). Synthetic data only.

The projection is in test_projection_pg.py; the reversibility of 015 in test_migrations.py.
"""
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from .history_helpers import absence, assign, cancel_post, change_absence, close, one, operation, post, record
from .test_guard_hardening_pg import in_background, wait_until_blocked
from .test_intervals_pg import MONDAY, RESTRICT, refused, school

CHECK = '23514'
CANCELLED_LIVE = (CHECK, 'ck_need_cancelled_without_assignment')


def run(conn, sql, **params):
    return conn.execute(text(sql), params)


def cancel_absence(conn, need, op):
    run(conn, "UPDATE absences SET status = 'CANCELLED', cancelled_operation_id = :o WHERE id = :i", o=op, i=need)
    record(conn, op, 'ABSENCE', need, 'CANCEL')


# ------------------------------------------------------------------ 7.3: operations.txid

def test_an_operation_carries_the_id_of_its_transaction(clean_db):
    with clean_db.begin() as conn:
        first, second = operation(conn), operation(conn)
        assert one(conn, 'SELECT count(*) FROM operations WHERE id IN (:a, :b) AND txid = txid_current()', a=first, b=second) == 2
    with clean_db.begin() as conn:
        assert one(conn, 'SELECT count(*) FROM operations WHERE txid = txid_current()') == 0


def test_the_transaction_id_sent_by_the_client_is_ignored_and_never_changes(clean_db):
    with clean_db.begin() as conn:
        op = one(conn, "INSERT INTO operations (kind, actor_type, txid) VALUES ('AUTO_ASSIGN', 'SYSTEM', 1) RETURNING id")
        assert one(conn, 'SELECT txid = txid_current() FROM operations WHERE id = :i', i=op) is True
    refused(clean_db, lambda c: run(c, 'UPDATE operations SET txid = 1'), RESTRICT)


# ------------------------------------------------------------------ 1.6 / D-03: replaces_absence_id

def test_an_absence_is_replaced_at_most_once_and_the_link_never_changes(clean_db):
    (p1, p2), t = school(clean_db)
    replacing = 'UPDATE absences SET replaces_absence_id = :r WHERE id = :i'
    with clean_db.begin() as conn:
        old, new, other = (absence(conn, MONDAY, s, t[0]) for s in (p1, p2, p2))
        run(conn, replacing, r=old, i=new)
    refused(clean_db, lambda c: run(c, replacing, r=old, i=other), '23505', 'uq_absences_replaces')
    refused(clean_db, lambda c: run(c, replacing, r=other, i=new), RESTRICT)
    refused(clean_db, lambda c: run(c, replacing, r=None, i=new), RESTRICT)
    refused(clean_db, lambda c: run(c, replacing, r=other, i=other), CHECK, 'ck_absences_not_self_replacing')


# ------------------------------------------------------------------ 3.5: D-03, D-08

@pytest.mark.parametrize('order', ['need_first', 'assignment_first'])
def test_d03_a_need_is_cancelled_together_with_its_assignment(clean_db, order):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need = absence(conn, MONDAY, p1, t[0])
        held = assign(conn, operation(conn), t[1], absence_id=need)
    with clean_db.begin() as conn:
        op = operation(conn, 'ABSENCE_CANCEL', 'ADMIN')
        steps = [lambda: cancel_absence(conn, need, op), lambda: close(conn, held, 'CANCELLED', op, end_reason='NEED_CANCELLED')]
        for step in steps if order == 'need_first' else reversed(steps): step()
    with clean_db.connect() as conn:
        assert one(conn, 'SELECT status FROM duty_assignments WHERE id = :i', i=held) == 'CANCELLED'


def test_d08_a_cancelled_need_cannot_keep_a_live_assignment(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need, corridor = absence(conn, MONDAY, p1, t[0]), post(conn, MONDAY, p1)
        assign(conn, operation(conn), t[1], absence_id=need)
        assign(conn, operation(conn), t[2], post_id=corridor)
    refused(clean_db, lambda c: cancel_absence(c, need, operation(c, 'ABSENCE_CANCEL', 'ADMIN')), *CANCELLED_LIVE)
    refused(clean_db, lambda c: cancel_post(c, corridor), *CANCELLED_LIVE)


@pytest.mark.parametrize('first', ['cancellation', 'assignment'])
def test_a_cancellation_and_an_assignment_cannot_both_be_committed(clean_db, first):
    """DT-12: direct SQL, no application lock. The first one to commit wins, in both orders; the
    other waits for it on the row of the need, which the projection also writes."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn: need = absence(conn, MONDAY, p1, t[0])
    cancelling = lambda c: cancel_absence(c, need, operation(c, 'ABSENCE_CANCEL', 'ADMIN'))
    assigning = lambda c: assign(c, operation(c), t[1], absence_id=need)
    winner, loser = (cancelling, assigning) if first == 'cancellation' else (assigning, cancelling)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with clean_db.connect() as conn:  # rolled back if anything fails, so the pool never hangs
            winner(conn)
            pid, other = in_background(pool, clean_db, loser)
            wait_until_blocked(clean_db, pid)
            conn.commit()
        assert other.result(timeout=30) == CANCELLED_LIVE


# ------------------------------------------------------------------ D-04: never reactivated

def test_a_cancelled_need_is_never_reactivated(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need, corridor = absence(conn, MONDAY, p1, t[0]), post(conn, MONDAY, p1)
        cancel_absence(conn, need, operation(conn, 'ABSENCE_CANCEL', 'ADMIN'))
        cancel_post(conn, corridor)
    for table, row in (('absences', need), ('hallway_posts', corridor)):
        for status in ('ACTIVE', None):
            refused(clean_db, lambda c: run(c, f'UPDATE {table} SET status = :s WHERE id = :i', s=status, i=row), RESTRICT, 'ck_need_reactivation')


# ------------------------------------------------------------------ G-03: the load ledger

ADJUST = ("INSERT INTO load_adjustments (academic_year_id, teacher_id, activity_type, timeslot_id, amount, kind, operation_id) "
          "VALUES ((SELECT id FROM academic_years LIMIT 1), :t, :a, :s, :n, :k, :o) RETURNING id")


@pytest.mark.parametrize('kind, actor, reason, accepted', [
    ('LOAD_ADJUSTMENT', 'ADMIN', 'synthetic', True), ('CORRECTION', 'ADMIN', 'synthetic', True),
    ('LOAD_ADJUSTMENT', 'ADMIN', None, False), ('LOAD_ADJUSTMENT', 'ADMIN', '  ', False), ('LOAD_ADJUSTMENT', 'SYSTEM', 'synthetic', False)])
def test_g03_a_manual_adjustment_needs_an_admin_operation_with_a_reason(clean_db, kind, actor, reason, accepted):
    (p1, _), t = school(clean_db)

    def build(conn): one(conn, ADJUST, t=t[0], a='SUBSTITUTION', s=p1, n=1.5, k='MANUAL', o=operation(conn, kind, actor, reason))
    if accepted:
        with clean_db.begin() as conn: build(conn)
    else: refused(clean_db, build, CHECK, 'ck_load_adjustments_operation')


def test_an_opening_balance_is_only_written_by_the_legacy_migration(clean_db):
    (p1, _), t = school(clean_db)
    refused(clean_db, lambda c: one(c, ADJUST, t=t[0], a='SUBSTITUTION', s=p1, n=1.0, k='LEGACY_OPENING_BALANCE',
                                    o=operation(c, 'CORRECTION', 'ADMIN', 'synthetic')), CHECK, 'ck_load_adjustments_operation')
    with clean_db.begin() as conn:
        one(conn, ADJUST, t=t[0], a='SUBSTITUTION', s=p1, n=1.0, k='LEGACY_OPENING_BALANCE', o=operation(conn, 'LEGACY_MIGRATION', 'LEGACY'))


# ------------------------------------------------------------------ 1.8: v_teacher_load

def loads(conn):
    return {tuple(r[:3]): r[3] for r in run(conn, 'SELECT teacher_id, activity_type, timeslot_id, load FROM v_teacher_load')}


def test_the_load_is_the_adjustments_plus_the_weights_of_the_occupying_assignments(clean_db):
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn:
        admin = operation(conn, 'LOAD_ADJUSTMENT', 'ADMIN', 'synthetic')
        one(conn, ADJUST, t=t[1], a='SUBSTITUTION', s=p1, n=3.0, k='MANUAL', o=admin)
        one(conn, ADJUST, t=t[1], a='HALLWAY', s=None, n=0.5, k='MANUAL', o=admin)
        one(conn, ADJUST, t=t[1], a='HALLWAY', s=p1, n=0.25, k='MANUAL', o=admin)
        held = assign(conn, operation(conn), t[1], absence_id=absence(conn, MONDAY, p1, t[0]), weight=1.5)
        assign(conn, operation(conn), t[1], post_id=post(conn, MONDAY, p2), weight=2.0)
        assert loads(conn) == {(t[1], 'SUBSTITUTION', p1): 4.5, (t[1], 'HALLWAY', None): 2.75}
        close(conn, held, 'RELEASED', operation(conn), end_reason='REASSIGNED')  # released: it stops counting
        assert loads(conn)[(t[1], 'SUBSTITUTION', p1)] == 3.0


def test_the_view_of_the_models_is_the_view_of_the_migration(clean_db):
    """SQLite (unit tests) creates it from app.models; both texts must be the same query."""
    from app.models import TEACHER_LOAD_SQL
    with clean_db.connect() as conn:
        run(conn, f'CREATE VIEW v_probe AS {TEACHER_LOAD_SQL}')
        assert one(conn, "SELECT pg_get_viewdef('v_probe') = pg_get_viewdef('v_teacher_load')") is True
        conn.rollback()


def test_the_application_and_diagnostics_roles_read_the_view(clean_db, app_engine):
    with app_engine.connect() as conn: assert loads(conn) == {}
    with clean_db.connect() as conn: assert one(conn, "SELECT has_table_privilege('sustituye_diag', 'v_teacher_load', 'SELECT')") is True


# ------------------------------------------------------------------ the old columns are never written directly

PROJECTED = (RESTRICT, 'ck_need_projected_columns')
UNRECORDED = (CHECK, 'ck_need_recorded')


@pytest.mark.parametrize('sql', [
    'UPDATE absences SET substitute_teacher_id = :t', 'UPDATE hallway_posts SET teacher_id = :t', 'UPDATE hallway_posts SET weight = 2',
    "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,source,substitute_teacher_id) "
    "SELECT date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,'y','MANUAL',:t FROM absences",
    "INSERT INTO hallway_posts (date,timeslot_id,post,source,teacher_id) SELECT date,timeslot_id,'FIRST','GENERATED',:t FROM hallway_posts",
])
def test_not_even_the_owner_writes_a_projected_column(clean_db, sql):
    """The application has no privilege on them (6.3); this stops a script run as the owner."""
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn: absence(conn, MONDAY, p1, t[0]); post(conn, MONDAY, p1)
    refused(clean_db, lambda c: run(c, sql, **({'t': t[1]} if ':t' in sql else {})), *PROJECTED)


def test_a_write_that_leaves_them_as_they_are_is_accepted(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn:
        need = absence(conn, MONDAY, p1, t[0]); assign(conn, operation(conn), t[1], absence_id=need)
    with clean_db.begin() as conn: change_absence(conn, need, task_left='y', substitute_teacher_id=t[1])
    with clean_db.connect() as conn: assert one(conn, 'SELECT substitute_teacher_id FROM absences WHERE id = :i', i=need) == t[1]


# ------------------------------------------------------------------ 7.3: every change of a need is recorded

INSERT_ABSENCE = ("INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,source,created_operation_id) "
                  "VALUES (:d,:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x','MANUAL',:o) RETURNING id")


def test_a_new_absence_needs_its_operation_and_its_record(clean_db):
    (p1, _), t = school(clean_db)
    values = {'d': MONDAY, 's': p1, 't': t[0]}
    refused(clean_db, lambda c: run(c, INSERT_ABSENCE, o=None, **values), *UNRECORDED)
    refused(clean_db, lambda c: run(c, INSERT_ABSENCE, o=operation(c), **values), *UNRECORDED)  # the operation alone
    def of_another_operation(c): record(c, operation(c), 'ABSENCE', one(c, INSERT_ABSENCE, o=operation(c), **values))
    refused(clean_db, of_another_operation, *UNRECORDED)
    with clean_db.begin() as conn: earlier = operation(conn)
    def of_an_earlier_transaction(c): record(c, earlier, 'ABSENCE', one(c, INSERT_ABSENCE, o=earlier, **values))
    refused(clean_db, of_an_earlier_transaction, *UNRECORDED)
    with clean_db.begin() as conn: absence(conn, MONDAY, p1, t[0])


def test_a_new_corridor_post_needs_the_operation_that_generated_it(clean_db):
    (p1, _), _ = school(clean_db)
    insert = "INSERT INTO hallway_posts (date,timeslot_id,post,source,generated_operation_id) VALUES (:d,:s,'GROUND','GENERATED',:o)"
    with clean_db.begin() as conn: earlier = operation(conn, 'HALLWAY_GENERATE')
    for op in (None, earlier): refused(clean_db, lambda c: run(c, insert, d=MONDAY, s=p1, o=op), *UNRECORDED)
    with clean_db.begin() as conn: post(conn, MONDAY, p1)


@pytest.mark.parametrize('change', ["task_left = 'y'", "observations = 'y'", 'timeslot_id = :other', 'absent_teacher_id = :who'])
def test_a_change_of_an_absence_without_its_record_is_refused(clean_db, change):
    (p1, p2), t = school(clean_db)
    with clean_db.begin() as conn: need = absence(conn, MONDAY, p1, t[0])
    values = {'i': need, **({'other': p2} if ':other' in change else {}), **({'who': t[3]} if ':who' in change else {})}
    refused(clean_db, lambda c: run(c, f'UPDATE absences SET {change} WHERE id = :i', **values), *UNRECORDED)
    with clean_db.begin() as conn:
        run(conn, f'UPDATE absences SET {change} WHERE id = :i', **values)
        record(conn, operation(conn, 'ABSENCE_UPDATE', 'ADMIN'), 'ABSENCE', need, 'UPDATE')


def test_a_cancellation_without_its_record_is_refused(clean_db):
    (p1, _), t = school(clean_db)
    with clean_db.begin() as conn: need, corridor = absence(conn, MONDAY, p1, t[0]), post(conn, MONDAY, p1)
    refused(clean_db, lambda c: run(c, "UPDATE absences SET status = 'CANCELLED', cancelled_operation_id = :o WHERE id = :i",
                                    o=operation(c, 'ABSENCE_CANCEL', 'ADMIN'), i=need), *UNRECORDED)
    refused(clean_db, lambda c: run(c, "UPDATE hallway_posts SET status = 'CANCELLED' WHERE id = :i", i=corridor), *UNRECORDED)


def test_h04_who_cancelled_an_absence_is_written_once_when_it_is_cancelled(clean_db):
    """016: the column names the operation that cancelled it, so it is evidence, like source."""
    (p1, _), t = school(clean_db)
    setting = 'UPDATE absences SET cancelled_operation_id = :o WHERE id = :i'
    with clean_db.begin() as conn: active, cancelled, earlier = absence(conn, MONDAY, p1, t[0]), absence(conn, MONDAY, p1, t[1]), operation(conn, 'ABSENCE_CANCEL', 'ADMIN')
    with clean_db.begin() as conn: cancel_absence(conn, cancelled, operation(conn, 'ABSENCE_CANCEL', 'ADMIN'))
    protected = (RESTRICT, 'ck_need_cancelled_by')
    for value in (earlier, None): refused(clean_db, lambda c: run(c, setting, o=value, i=cancelled), *protected)
    refused(clean_db, lambda c: run(c, setting, o=operation(c, 'ABSENCE_CANCEL', 'ADMIN'), i=cancelled), *protected)
    refused(clean_db, lambda c: run(c, setting, o=operation(c, 'ABSENCE_CANCEL', 'ADMIN'), i=active), *protected)  # still active
    refused(clean_db, lambda c: cancel_absence(c, active, earlier), *protected)  # of another transaction
    with clean_db.begin() as conn: cancel_absence(conn, active, operation(conn, 'ABSENCE_CANCEL', 'ADMIN'))


@pytest.mark.parametrize('table', ['absences', 'hallway_posts'])
def test_a_need_always_has_a_source(clean_db, table):
    (p1, _), t = school(clean_db)
    def without(c):
        need = absence(c, MONDAY, p1, t[0], source=None) if table == 'absences' else run(
            c, "INSERT INTO hallway_posts (date,timeslot_id,post) VALUES (:d,:s,'GROUND')", d=MONDAY, s=p1)
        return need
    refused(clean_db, without, CHECK, f'ck_{table}_source_present')
