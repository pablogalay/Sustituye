"""Constraints and triggers of the permanent history schema (009), on a real PostgreSQL 16.

Every guarantee here is enforced by the database itself, not by Python code: each test
writes raw SQL and expects PostgreSQL to refuse (IntegrityError) or accept it.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from .history_helpers import absence, assign, change_absence, close, one, operation, post, seed_people, year
from .test_history_backfill import FUTURE

# Mondays (the sessions of seed_people are Monday ones) still to come: since 013 (D-14) an
# assignment can only be released or cancelled before its session ends.
DAY = str(FUTURE)
OTHER_DAY = str(FUTURE + timedelta(days=7))
# A Monday already over: since 016 an assignment is COMPLETED only once its session has ended.
ENDED_DAY = '2025-10-06'


@pytest.fixture()
def world(clean_db):
    with clean_db.begin() as conn:
        slots, teachers = seed_people(conn, teachers=5)
        active = year(conn)
    return SimpleNamespace(engine=clean_db, slots=slots, teachers=teachers, year=active)


@pytest.fixture()
def ended_world(world):
    """The same school, with the academic year of ENDED_DAY as well."""
    with world.engine.begin() as conn: year(conn, code='2025-2026', start='2025-09-01', end='2026-08-31', status='PLANNED')
    return world


def refused(engine, build, match):
    """Runs ``build`` in its own transaction and expects PostgreSQL to refuse it, either at
    the statement or at COMMIT (deferred constraints)."""
    with engine.connect() as conn:
        with pytest.raises(IntegrityError, match=match):
            with conn.begin():
                build(conn)


def accepted(engine, build):
    with engine.connect() as conn:
        with conn.begin():
            return build(conn)


# ------------------------------------------------------------------ academic years

def test_academic_years_cannot_overlap(world):
    refused(world.engine, lambda c: year(c, code='X', start='2027-08-31', end='2028-08-31', status='PLANNED'), 'ex_academic_years_no_overlap')
    accepted(world.engine, lambda c: year(c, code='2027-2028', start='2027-09-01', end='2028-08-31', status='PLANNED'))


def test_only_one_academic_year_can_be_active(world):
    refused(world.engine, lambda c: year(c, code='2030-2031', start='2030-09-01', end='2031-08-31'), 'uq_academic_years_single_active')


def test_academic_year_must_end_after_it_starts(world):
    refused(world.engine, lambda c: year(c, code='bad', start='2030-09-01', end='2030-09-01', status='PLANNED'), 'ck_academic_years_dates')


def test_closed_academic_year_is_frozen_and_cannot_be_deleted(world):
    closed = accepted(world.engine, lambda c: year(c, code='LEGACY', start='2026-01-01', end='2026-08-31', status='CLOSED'))
    refused(world.engine, lambda c: c.execute(text("UPDATE academic_years SET name='x' WHERE id=:id"), {'id': closed}), 'closed')
    refused(world.engine, lambda c: c.execute(text('DELETE FROM academic_years WHERE id=:id'), {'id': closed}), 'cannot be deleted')
    refused(world.engine, lambda c: c.execute(text("UPDATE academic_years SET status='PLANNED', activated_at=NULL WHERE id=:id"), {'id': world.year}), 'transition')


def test_year_dates_cannot_shrink_past_its_records(world):
    accepted(world.engine, lambda c: absence(c, '2027-06-07', world.slots[0], world.teachers[0]))
    refused(world.engine, lambda c: c.execute(text("UPDATE academic_years SET ends_on='2027-05-31' WHERE id=:id"), {'id': world.year}), 'outside the year')


def test_needs_get_their_year_from_the_date_and_cannot_lie_outside_it(world):
    def build(c):
        a = absence(c, DAY, world.slots[0], world.teachers[0])
        return one(c, 'SELECT academic_year_id FROM absences WHERE id=:id', id=a), one(c, 'SELECT academic_year_id FROM hallway_posts WHERE id=:id', id=post(c, DAY, world.slots[0]))
    assert accepted(world.engine, build) == (world.year, world.year)
    # a date covered by no year keeps a NULL year during the transition (NOT NULL comes in 1C)
    outside = accepted(world.engine, lambda c: absence(c, '2099-01-05', world.slots[0], world.teachers[0]))
    assert accepted(world.engine, lambda c: one(c, 'SELECT academic_year_id FROM absences WHERE id=:id', id=outside)) is None
    refused(world.engine, lambda c: c.execute(text(
        "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,academic_year_id) "
        "VALUES ('2099-01-05',:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),'x',:y)"),
        {'s': world.slots[0], 't': world.teachers[0], 'y': world.year}), 'outside academic year')


def test_records_cannot_move_into_or_out_of_a_closed_year(world):
    accepted(world.engine, lambda c: year(c, code='LEGACY', start='2026-01-01', end='2026-08-31', status='CLOSED'))
    a = accepted(world.engine, lambda c: absence(c, '2026-05-04', world.slots[0], world.teachers[0]))
    refused(world.engine, lambda c: c.execute(text("UPDATE absences SET date=:d WHERE id=:id"), {'d': DAY, 'id': a}), 'closed academic year')
    # edits that stay inside the closed year are still possible (the current admin PUT)
    accepted(world.engine, lambda c: change_absence(c, a, date='2026-05-11', task_left='y'))


# ------------------------------------------------------------------ operations / record_changes

def test_operations_are_append_only(world):
    op_id = accepted(world.engine, operation)
    refused(world.engine, lambda c: c.execute(text("UPDATE operations SET reason='x' WHERE id=:id"), {'id': op_id}), 'append-only')
    refused(world.engine, lambda c: c.execute(text('DELETE FROM operations WHERE id=:id'), {'id': op_id}), 'append-only')


def test_operations_validate_actor_and_kind(world):
    refused(world.engine, lambda c: operation(c, kind='lower case'), 'ck_operations_kind_format')
    refused(world.engine, lambda c: operation(c, actor='ROBOT'), 'ck_operations_actor_type')
    refused(world.engine, lambda c: operation(c, actor='TEACHER'), 'ck_operations_teacher_actor')
    refused(world.engine, lambda c: operation(c, kind='CORRECTION', actor='ADMIN', reason='  '), 'ck_operations_correction_reason')
    refused(world.engine, lambda c: operation(c, kind='LEGACY_MIGRATION', actor='ADMIN'), 'ck_operations_legacy_actor')


def test_record_changes_are_append_only_and_reference_existing_entities(world):
    def write(c, entity_id):
        op_id = operation(c, kind='ABSENCE_CREATE', actor='ADMIN')
        return one(c, "INSERT INTO record_changes (operation_id,entity_type,entity_id,action,\"after\") VALUES (:o,'ABSENCE',:e,'CREATE','{}') RETURNING id", o=op_id, e=entity_id)
    a = accepted(world.engine, lambda c: absence(c, DAY, world.slots[0], world.teachers[0]))
    change = accepted(world.engine, lambda c: write(c, a))
    refused(world.engine, lambda c: write(c, 999999), 'references missing ABSENCE')
    refused(world.engine, lambda c: c.execute(text("UPDATE record_changes SET action='UPDATE' WHERE id=:id"), {'id': change}), 'append-only')
    refused(world.engine, lambda c: c.execute(text('DELETE FROM record_changes WHERE id=:id'), {'id': change}), 'append-only')
    # the entity may be written later in the same transaction (deferred check)
    accepted(world.engine, lambda c: (write(c, one(c, "SELECT nextval('absences_id_seq') + 1")), absence(c, DAY, world.slots[0], world.teachers[1]),
                                      absence(c, DAY, world.slots[0], world.teachers[2])))


# ------------------------------------------------------------------ assignments: shape

def test_assignment_needs_exactly_one_need_matching_its_activity(world):
    def build(c):
        a = absence(c, DAY, world.slots[0], world.teachers[0])
        op_id = operation(c)
        c.execute(text("INSERT INTO duty_assignments (academic_year_id,activity_type,absence_id,hallway_post_id,session_date,timeslot_id,teacher_id,mode,"
                       "availability_type,weight,opened_operation_id) VALUES (:y,'HALLWAY',:a,NULL,:d,:s,:t,'AUTO','GUARD',1,:o)"),
                  dict(y=world.year, a=a, d=DAY, s=world.slots[0], t=world.teachers[1], o=op_id))
    refused(world.engine, build, 'ck_duty_assignments_need')


def test_assignment_date_and_session_must_match_its_need(world):
    def build(c):
        a = absence(c, DAY, world.slots[0], world.teachers[0])
        c.execute(text("INSERT INTO duty_assignments (academic_year_id,activity_type,absence_id,session_date,timeslot_id,teacher_id,mode,"
                       "availability_type,weight,opened_operation_id) VALUES (:y,'SUBSTITUTION',:a,:d,:s,:t,'AUTO','GUARD',1,:o)"),
                  dict(y=world.year, a=a, d=OTHER_DAY, s=world.slots[0], t=world.teachers[1], o=operation(c)))
    refused(world.engine, build, 'fk_duty_assignments_absence')


def test_non_legacy_assignment_must_record_weight_availability_and_time(world):
    def build(c):
        a = absence(c, DAY, world.slots[0], world.teachers[0])
        assign(c, operation(c), world.teachers[1], absence_id=a, weight=None)
    refused(world.engine, build, 'ck_duty_assignments_known_data')
    refused(world.engine, lambda c: assign(c, operation(c), world.teachers[1], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]), weight=0),
            'ck_duty_assignments_weight')


def test_legacy_assignments_cannot_be_created_after_the_migration(world):
    refused(world.engine, lambda c: assign(c, operation(c), world.teachers[1], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]), mode='LEGACY'),
            'LEGACY assignments')


def test_a_teacher_cannot_substitute_their_own_absence(world):
    refused(world.engine, lambda c: assign(c, operation(c), world.teachers[0], absence_id=absence(c, DAY, world.slots[0], world.teachers[0])),
            'own absence')


def test_manual_assignment_requires_an_admin_operation(world):
    refused(world.engine, lambda c: assign(c, operation(c, actor='SYSTEM'), world.teachers[1], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]), mode='MANUAL'),
            'require an ADMIN operation')


# ------------------------------------------------------------------ assignments: exclusivity

def test_a_need_has_at_most_one_live_assignment(world):
    def build(c):
        a = absence(c, DAY, world.slots[0], world.teachers[0])
        op_id = operation(c)
        assign(c, op_id, world.teachers[1], absence_id=a)
        assign(c, op_id, world.teachers[2], absence_id=a)
    refused(world.engine, build, 'uq_duty_assignments_absence_live')


# Since 014 the same conflict is also seen by the real-time trigger (design 3.6), which runs
# first at COMMIT, and by ex_duty_assignments_real_time: any of the three refuses it.
# uq_substitute_per_slot (001) is immediate and sees the projected column first (015).
SAME_TEACHER_AND_TIME = 'ex_duty_assignments_teacher_session|ex_duty_assignments_real_time|overlaps in real time|uq_substitute_per_slot'


def test_a_teacher_cannot_hold_two_substitutions_in_the_same_session(world):
    def build(c):
        op_id = operation(c)
        assign(c, op_id, world.teachers[2], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]))
        assign(c, op_id, world.teachers[2], absence_id=absence(c, DAY, world.slots[0], world.teachers[1]))
    refused(world.engine, build, SAME_TEACHER_AND_TIME)


def test_a_teacher_cannot_substitute_and_guard_a_corridor_in_the_same_session(world):
    def build(c):
        op_id = operation(c)
        assign(c, op_id, world.teachers[2], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]))
        assign(c, op_id, world.teachers[2], post_id=post(c, DAY, world.slots[0]))
    refused(world.engine, build, SAME_TEACHER_AND_TIME)


def test_the_same_teacher_may_work_other_sessions_and_released_rows_do_not_block(world):
    def build(c):
        op_id = operation(c)
        first = assign(c, op_id, world.teachers[2], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]))
        assign(c, op_id, world.teachers[2], absence_id=absence(c, DAY, world.slots[1], world.teachers[0]))
        assign(c, op_id, world.teachers[2], absence_id=absence(c, OTHER_DAY, world.slots[0], world.teachers[0]))
        close(c, first, 'RELEASED', op_id, end_reason='TEACHER_ABSENT')
        assign(c, op_id, world.teachers[2], post_id=post(c, DAY, world.slots[0]))
    accepted(world.engine, build)


def test_completed_assignments_still_block_and_annulled_ones_do_not(ended_world):
    def build_completed(c):
        op_id = operation(c)
        done = assign(c, op_id, ended_world.teachers[2], absence_id=absence(c, ENDED_DAY, ended_world.slots[0], ended_world.teachers[0]))
        close(c, done, 'COMPLETED', op_id, evidence='SESSION_ENDED')
        return done
    done = accepted(ended_world.engine, build_completed)
    refused(ended_world.engine, lambda c: assign(c, operation(c), ended_world.teachers[2], post_id=post(c, ENDED_DAY, ended_world.slots[0])), SAME_TEACHER_AND_TIME)

    def annul_and_reuse(c):
        fix = operation(c, kind='CORRECTION', actor='ADMIN', reason='Registrada por error')
        c.execute(text("UPDATE duty_assignments SET status='ANNULLED', annulled_operation_id=:o, annulled_reason='RECORD_ERROR' WHERE id=:id"), {'o': fix, 'id': done})
        assign(c, operation(c), ended_world.teachers[2], post_id=post(c, ENDED_DAY, ended_world.slots[0]))
    accepted(ended_world.engine, annul_and_reuse)


# ------------------------------------------------------------------ assignments: cascades and chains

def test_cascade_reassignment_inside_one_transaction(world):
    """Teacher B covers absence X; B becomes absent and must move to... nothing; C takes X.
    Then D is moved from absence Y to absence X's session corridor before Y is released:
    the deferred exclusion constraint only looks at the final state at COMMIT."""
    def build(c):
        op1 = operation(c)
        x = absence(c, DAY, world.slots[0], world.teachers[0])
        y = absence(c, DAY, world.slots[0], world.teachers[4])
        old = assign(c, op1, world.teachers[1], absence_id=x)
        on_y = assign(c, op1, world.teachers[3], absence_id=y)
        cascade = operation(c, kind='CASCADE_REASSIGN')
        close(c, old, 'RELEASED', cascade, end_reason='TEACHER_ABSENT')
        new = assign(c, cascade, world.teachers[2], absence_id=x, mode='CASCADE', replaces=old)
        # D opens the corridor post first and leaves Y afterwards, same transaction
        assign(c, cascade, world.teachers[3], post_id=post(c, DAY, world.slots[0]))
        close(c, on_y, 'RELEASED', cascade, end_reason='REASSIGNED')
        return old, new
    old, new = accepted(world.engine, build)
    chain = accepted(world.engine, lambda c: c.execute(text(
        'WITH RECURSIVE chain AS (SELECT id, replaces_assignment_id FROM duty_assignments WHERE id=:id '
        'UNION ALL SELECT d.id, d.replaces_assignment_id FROM duty_assignments d JOIN chain ON d.id = chain.replaces_assignment_id) '
        'SELECT id FROM chain'), {'id': new}).scalars().all())
    assert chain == [new, old]


def test_replacing_requires_the_old_assignment_to_be_released_first(world):
    def build(c):
        x = absence(c, DAY, world.slots[0], world.teachers[0])
        op_id = operation(c)
        old = assign(c, op_id, world.teachers[1], absence_id=x)
        assign(c, op_id, world.teachers[2], absence_id=x, mode='CASCADE', replaces=old)
    refused(world.engine, build, 'must be RELEASED or ANNULLED')


def test_cascade_must_replace_an_assignment_of_the_same_need(world):
    def build(c):
        op_id = operation(c)
        other = assign(c, op_id, world.teachers[1], absence_id=absence(c, DAY, world.slots[1], world.teachers[0]))
        close(c, other, 'RELEASED', op_id, end_reason='TEACHER_ABSENT')
        assign(c, op_id, world.teachers[2], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]), mode='CASCADE', replaces=other)
    refused(world.engine, build, 'same need')
    refused(world.engine, lambda c: assign(c, operation(c), world.teachers[2], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]), mode='CASCADE'),
            'must reference')


def test_replacement_chain_rejects_missing_targets_self_references_and_cycles(world):
    refused(world.engine, lambda c: assign(c, operation(c), world.teachers[2], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]), replaces=999999),
            'does not exist')

    def self_ref(c):
        op_id = operation(c)
        a = absence(c, DAY, world.slots[0], world.teachers[0])
        next_id = one(c, "SELECT nextval('duty_assignments_id_seq')")
        c.execute(text("INSERT INTO duty_assignments (id,academic_year_id,activity_type,absence_id,session_date,timeslot_id,teacher_id,mode,availability_type,"
                       "weight,opened_operation_id,replaces_assignment_id) VALUES (:i,:y,'SUBSTITUTION',:a,:d,:s,:t,'AUTO','GUARD',1,:o,:i)"),
                  dict(i=next_id, y=world.year, a=a, d=DAY, s=world.slots[0], t=world.teachers[1], o=op_id))
    refused(world.engine, self_ref, 'ck_duty_assignments_not_self|does not exist')

    def chain(c):
        op_id = operation(c)
        x = absence(c, DAY, world.slots[0], world.teachers[0])
        first = assign(c, op_id, world.teachers[1], absence_id=x)
        close(c, first, 'RELEASED', op_id, end_reason='TEACHER_ABSENT')
        second = assign(c, op_id, world.teachers[2], absence_id=x, mode='CASCADE', replaces=first)
        return first, second
    first, second = accepted(world.engine, chain)
    # closing the loop (first -> second) would need an UPDATE of an immutable column
    refused(world.engine, lambda c: c.execute(text('UPDATE duty_assignments SET replaces_assignment_id=:s WHERE id=:f'), {'s': second, 'f': first}), 'immutable')
    # and a row can be replaced only once (linear chain)
    refused(world.engine, lambda c: assign(c, operation(c), world.teachers[3], absence_id=one(c, 'SELECT absence_id FROM duty_assignments WHERE id=:i', i=first),
                                           mode='CASCADE', replaces=first), 'uq_duty_assignments_replaces|uq_duty_assignments_absence_live')


# ------------------------------------------------------------------ assignments: immutability and transitions

@pytest.fixture()
def live(world):
    def build(c):
        op_id = operation(c, at='2026-10-01 10:00+00')
        return assign(c, op_id, world.teachers[1], absence_id=absence(c, DAY, world.slots[0], world.teachers[0]))
    world.assignment = accepted(world.engine, build)
    return world


@pytest.fixture()
def ended(ended_world):
    """As ``live``, in a session that has already ended."""
    def build(c):
        return assign(c, operation(c, at='2025-10-01 10:00+00'), ended_world.teachers[1], absence_id=absence(c, ENDED_DAY, ended_world.slots[0], ended_world.teachers[0]))
    ended_world.assignment = accepted(ended_world.engine, build)
    return ended_world


def test_assignments_cannot_be_deleted(live):
    refused(live.engine, lambda c: c.execute(text('DELETE FROM duty_assignments WHERE id=:id'), {'id': live.assignment}), 'cannot be deleted')


@pytest.mark.parametrize('column,value', [('teacher_id', None), ('weight', 2.0), ('session_date', OTHER_DAY), ('timeslot_id', None),
                                          ('mode', 'MANUAL'), ('availability_type', 'SUPPORT'), ('assigned_at', '2026-01-01 00:00+00')])
def test_identity_columns_are_immutable(live, column, value):
    if value is None: value = live.teachers[3] if column == 'teacher_id' else live.slots[1]
    refused(live.engine, lambda c: c.execute(text(f'UPDATE duty_assignments SET {column}=:v WHERE id=:id'), {'v': value, 'id': live.assignment}), 'immutable|fk_')


def test_closing_records_operation_and_time(ended):
    def build(c):
        closing = operation(c, kind='SESSION_CLOSE', actor='SCHEDULER')
        close(c, ended.assignment, 'COMPLETED', closing, evidence='SESSION_ENDED')
        return c.execute(text('SELECT status, closed_at IS NOT NULL, completion_evidence FROM duty_assignments WHERE id=:id'), {'id': ended.assignment}).one()
    assert tuple(accepted(ended.engine, build)) == ('COMPLETED', True, 'SESSION_ENDED')


@pytest.mark.parametrize('start,target', [('RELEASED', 'ASSIGNED'), ('RELEASED', 'COMPLETED'), ('COMPLETED', 'RELEASED'), ('COMPLETED', 'ASSIGNED'), ('CANCELLED', 'ASSIGNED')])
def test_illegal_transitions_are_rejected(request, start, target):
    live = request.getfixturevalue('ended' if start == 'COMPLETED' else 'live')  # one session is over, the other is not
    accepted(live.engine, lambda c: close(c, live.assignment, start, operation(c), end_reason='SESSION_ENDED',
                                          evidence='SESSION_ENDED' if start == 'COMPLETED' else None))
    refused(live.engine, lambda c: c.execute(text(
        "UPDATE duty_assignments SET status=CAST(:s AS varchar), closed_operation_id=CASE WHEN CAST(:s AS varchar)='ASSIGNED' THEN NULL ELSE closed_operation_id END, "
        "end_reason=CASE WHEN CAST(:s AS varchar)='ASSIGNED' THEN NULL ELSE end_reason END, "
        "completion_evidence=CASE WHEN CAST(:s AS varchar)='COMPLETED' THEN 'SESSION_ENDED' ELSE NULL END, closed_at=CASE WHEN CAST(:s AS varchar)='ASSIGNED' THEN NULL ELSE closed_at END "
        "WHERE id=:id"), {'s': target, 'id': live.assignment}), 'not allowed|ck_duty_assignments')


def test_closing_data_cannot_be_rewritten(live):
    op_id = accepted(live.engine, lambda c: operation(c))
    accepted(live.engine, lambda c: close(c, live.assignment, 'RELEASED', op_id, end_reason='TEACHER_ABSENT'))
    refused(live.engine, lambda c: c.execute(text("UPDATE duty_assignments SET end_reason='OTHER' WHERE id=:id"), {'id': live.assignment}), 'not allowed')


def test_closing_needs_an_operation_not_older_than_the_opening(live):
    refused(live.engine, lambda c: close(c, live.assignment, 'RELEASED', operation(c, at='2026-09-01 10:00+00'), end_reason='TEACHER_ABSENT'), 'precedes')


def test_non_legacy_rows_cannot_claim_legacy_evidence(ended):
    refused(ended.engine, lambda c: close(c, ended.assignment, 'COMPLETED', operation(c), evidence='LEGACY_RECORD'), 'ck_duty_assignments_legacy_evidence')


def test_completed_needs_evidence(ended):
    refused(ended.engine, lambda c: close(c, ended.assignment, 'COMPLETED', operation(c), evidence=None), 'ck_duty_assignments_completed')


def test_completed_can_only_be_annulled_by_an_admin_correction_with_reason(ended):
    accepted(ended.engine, lambda c: close(c, ended.assignment, 'COMPLETED', operation(c, kind='SESSION_CLOSE', actor='SCHEDULER'), evidence='SESSION_ENDED'))
    annul = "UPDATE duty_assignments SET status='ANNULLED', annulled_operation_id=:o, annulled_reason=:r WHERE id=:id"
    # without an operation / reason code
    refused(ended.engine, lambda c: c.execute(text("UPDATE duty_assignments SET status='ANNULLED' WHERE id=:id"), {'id': ended.assignment}), 'ANNULLED requires|ck_duty_assignments_annulled')
    # with a non-correction operation
    refused(ended.engine, lambda c: c.execute(text(annul), {'o': operation(c, actor='ADMIN'), 'r': 'NOT_PERFORMED', 'id': ended.assignment}), 'CORRECTION')
    # with a correction that is not the administrator's
    refused(ended.engine, lambda c: c.execute(text(annul), {'o': operation(c, kind='CORRECTION', actor='SYSTEM', reason='x'), 'r': 'NOT_PERFORMED', 'id': ended.assignment}), 'CORRECTION')
    # a correction without a reason cannot even be recorded
    refused(ended.engine, lambda c: operation(c, kind='CORRECTION', actor='ADMIN'), 'ck_operations_correction_reason')
    # the right way
    accepted(ended.engine, lambda c: c.execute(text(annul), {'o': operation(c, kind='CORRECTION', actor='ADMIN', reason='No acudió'), 'r': 'NOT_PERFORMED', 'id': ended.assignment}))
    # ANNULLED is final
    refused(ended.engine, lambda c: c.execute(text("UPDATE duty_assignments SET status='COMPLETED', annulled_operation_id=NULL, annulled_reason=NULL WHERE id=:id"),
                                             {'id': ended.assignment}), 'not allowed')


def test_correction_replaces_a_completed_assignment_with_another_teacher(ended):
    def build(c):
        close(c, ended.assignment, 'COMPLETED', operation(c, kind='SESSION_CLOSE', actor='SCHEDULER'), evidence='SESSION_ENDED')
        fix = operation(c, kind='CORRECTION', actor='ADMIN', reason='La cubrió otro profesor')
        c.execute(text("UPDATE duty_assignments SET status='ANNULLED', annulled_operation_id=:o, annulled_reason='RECORD_ERROR' WHERE id=:id"), {'o': fix, 'id': ended.assignment})
        new = assign(c, fix, ended.teachers[2], absence_id=one(c, 'SELECT absence_id FROM duty_assignments WHERE id=:i', i=ended.assignment),
                     mode='CORRECTION', replaces=ended.assignment, availability='NONE')
        close(c, new, 'COMPLETED', fix, end_reason='CORRECTION', evidence='ADMIN_CONFIRMED')
        c.execute(text('UPDATE duty_assignments SET confirmed_operation_id=:o WHERE id=:id'), {'o': fix, 'id': new})
    # evidence ADMIN_CONFIRMED needs the confirming operation in the same UPDATE: the
    # two-step version above must fail, the single-step one below must pass
    refused(ended.engine, build, 'ck_duty_assignments_confirmed')

    def build_ok(c):
        close(c, ended.assignment, 'COMPLETED', operation(c, kind='SESSION_CLOSE', actor='SCHEDULER'), evidence='SESSION_ENDED')
        fix = operation(c, kind='CORRECTION', actor='ADMIN', reason='La cubrió otro profesor')
        c.execute(text("UPDATE duty_assignments SET status='ANNULLED', annulled_operation_id=:o, annulled_reason='RECORD_ERROR' WHERE id=:id"), {'o': fix, 'id': ended.assignment})
        new = assign(c, fix, ended.teachers[2], absence_id=one(c, 'SELECT absence_id FROM duty_assignments WHERE id=:i', i=ended.assignment),
                     mode='CORRECTION', replaces=ended.assignment, availability='NONE')
        c.execute(text("UPDATE duty_assignments SET status='COMPLETED', closed_operation_id=:o, end_reason='CORRECTION', completion_evidence='ADMIN_CONFIRMED', "
                       "confirmed_operation_id=:o WHERE id=:id"), {'o': fix, 'id': new})
    accepted(ended.engine, build_ok)


def test_completion_can_be_confirmed_once_by_an_administrator(ended):
    accepted(ended.engine, lambda c: close(c, ended.assignment, 'COMPLETED', operation(c, kind='SESSION_CLOSE', actor='SCHEDULER'), evidence='SESSION_ENDED'))
    confirm = "UPDATE duty_assignments SET completion_evidence='ADMIN_CONFIRMED', confirmed_operation_id=:o WHERE id=:id"
    refused(ended.engine, lambda c: c.execute(text(confirm), {'o': operation(c, kind='COMPLETION_CONFIRM', actor='SYSTEM'), 'id': ended.assignment}), 'confirmation')
    accepted(ended.engine, lambda c: c.execute(text(confirm), {'o': operation(c, kind='COMPLETION_CONFIRM', actor='ADMIN'), 'id': ended.assignment}))
    refused(ended.engine, lambda c: c.execute(text(confirm), {'o': operation(c, kind='COMPLETION_CONFIRM', actor='ADMIN'), 'id': ended.assignment}), 'not allowed')


# ------------------------------------------------------------------ needs, deletions and availability

def test_no_absence_with_a_source_can_be_deleted(world):
    """Only the rows of the 1B code had none, and since 1C.2 every absence has one."""
    legacy = accepted(world.engine, lambda c: absence(c, DAY, world.slots[0], world.teachers[0], source='LEGACY'))
    refused(world.engine, lambda c: c.execute(text('DELETE FROM absences WHERE id=:id'), {'id': legacy}), 'cannot be deleted')
    manual = accepted(world.engine, lambda c: absence(c, DAY, world.slots[0], world.teachers[1]))
    refused(world.engine, lambda c: c.execute(text('DELETE FROM absences WHERE id=:id'), {'id': manual}), 'cannot be deleted')


def test_hallway_posts_cannot_be_deleted(world):
    p = accepted(world.engine, lambda c: post(c, DAY, world.slots[0]))
    refused(world.engine, lambda c: c.execute(text('DELETE FROM hallway_posts WHERE id=:id'), {'id': p}), 'cannot be deleted')


def test_a_need_with_an_assignment_cannot_change_session_or_be_deleted(live):
    absence_id = accepted(live.engine, lambda c: one(c, 'SELECT absence_id FROM duty_assignments WHERE id=:i', i=live.assignment))
    refused(live.engine, lambda c: c.execute(text('UPDATE absences SET date=:d WHERE id=:id'), {'d': OTHER_DAY, 'id': absence_id}), 'fk_duty_assignments_absence')
    refused(live.engine, lambda c: c.execute(text('DELETE FROM absences WHERE id=:id'), {'id': absence_id}), 'cannot be deleted')


def test_deleting_teachers_or_sessions_never_erases_history(live):
    refused(live.engine, lambda c: c.execute(text('DELETE FROM teachers WHERE id=:id'), {'id': live.teachers[1]}), 'still referenced from table "(duty_assignments|absences)"')
    refused(live.engine, lambda c: c.execute(text('DELETE FROM timeslots WHERE id=:id'), {'id': live.slots[0]}), 'violates foreign key')
    # corridor posts and availability no longer cascade away with their session
    accepted(live.engine, lambda c: (post(c, DAY, live.slots[1]), c.execute(text(
        "INSERT INTO availability (teacher_id,timeslot_id,duty_type) VALUES (:t,:s,'GUARD')"), {'t': live.teachers[4], 's': live.slots[1]})))
    refused(live.engine, lambda c: c.execute(text('DELETE FROM timeslots WHERE id=:id'), {'id': live.slots[1]}), 'violates foreign key')
    refused(live.engine, lambda c: c.execute(text('DELETE FROM teachers WHERE id=:id'), {'id': live.teachers[4]}), 'availability')


def test_new_availability_gets_a_known_start_and_periods_cannot_overlap(world):
    row = accepted(world.engine, lambda c: c.execute(text(
        "INSERT INTO availability (teacher_id,timeslot_id,duty_type) VALUES (:t,:s,'GUARD') RETURNING valid_from, valid_to, academic_year_id"),
        {'t': world.teachers[0], 's': world.slots[0]}).one())
    assert row.valid_from is not None and row.valid_to is None and row.academic_year_id == world.year

    def overlapping(c):
        # uq_availability still forbids two rows per teacher and session until Phase 1C
        # versions availability; drop it inside this (rolled back) transaction to reach
        # the exclusion constraint that will replace it.
        c.execute(text('ALTER TABLE availability DROP CONSTRAINT uq_availability'))
        c.execute(text("UPDATE availability SET valid_from='2026-09-01', valid_to='2026-12-01'"))
        c.execute(text("INSERT INTO availability (teacher_id,timeslot_id,duty_type,valid_from,valid_to) VALUES (:t,:s,'SUPPORT','2026-12-01',NULL)"),
                  {'t': world.teachers[0], 's': world.slots[0]})  # adjacent: fine
        c.execute(text("INSERT INTO availability (teacher_id,timeslot_id,duty_type,valid_from,valid_to) VALUES (:t,:s,'GUARD','2026-11-15','2026-11-20')"),
                  {'t': world.teachers[0], 's': world.slots[0]})  # overlaps the first
    refused(world.engine, overlapping, 'ex_availability_no_overlap')
    refused(world.engine, lambda c: c.execute(text("UPDATE availability SET valid_from='2026-12-01', valid_to='2026-12-01'")), 'ck_availability_validity')


def test_load_adjustments_are_append_only(world):
    def build(c):
        return one(c, "INSERT INTO load_adjustments (academic_year_id,teacher_id,activity_type,timeslot_id,amount,kind,operation_id) "
                      "VALUES (:y,:t,'SUBSTITUTION',:s,2,'MANUAL',:o) RETURNING id", y=world.year, t=world.teachers[0], s=world.slots[0], o=operation(c, 'LOAD_ADJUSTMENT', 'ADMIN', 'synthetic'))
    adj = accepted(world.engine, build)
    refused(world.engine, lambda c: c.execute(text('UPDATE load_adjustments SET amount=3 WHERE id=:id'), {'id': adj}), 'append-only')
    refused(world.engine, lambda c: c.execute(text('DELETE FROM load_adjustments WHERE id=:id'), {'id': adj}), 'append-only')
    refused(world.engine, lambda c: c.execute(text("INSERT INTO load_adjustments (academic_year_id,teacher_id,activity_type,amount,kind,operation_id) "
                                                   "VALUES (:y,:t,'SUBSTITUTION',1,'MANUAL',:o)"),
                                              {'y': world.year, 't': world.teachers[0], 'o': operation(c, 'LOAD_ADJUSTMENT', 'ADMIN', 'synthetic')}),
            'ck_load_adjustments_timeslot')


def test_absence_updated_at_tracks_real_edits_only(world):
    a = accepted(world.engine, lambda c: absence(c, DAY, world.slots[0], world.teachers[0]))
    accepted(world.engine, lambda c: c.execute(text("UPDATE absences SET external_ref='x' WHERE id=:id"), {'id': a}))
    assert accepted(world.engine, lambda c: one(c, 'SELECT updated_at FROM absences WHERE id=:id', id=a)) is None
    accepted(world.engine, lambda c: change_absence(c, a, task_left='nueva'))
    assert accepted(world.engine, lambda c: one(c, 'SELECT updated_at FROM absences WHERE id=:id', id=a)) is not None


# ------------------------------------------------------------------ bypasses closed in the 1B review

@pytest.mark.parametrize('table', ['operations', 'record_changes', 'duty_assignments', 'load_adjustments', 'academic_years',
                                   'absences', 'hallway_posts', 'availability', 'assignment_statistics'])
def test_history_tables_cannot_be_truncated(world, table):
    refused(world.engine, lambda c: c.execute(text(f'TRUNCATE {table} CASCADE')), 'cannot be truncated')


def test_truncating_a_parent_cannot_cascade_into_the_history(world):
    refused(world.engine, lambda c: c.execute(text('TRUNCATE teachers CASCADE')), 'cannot be truncated')


def test_provenance_cannot_be_rewritten_to_reopen_deletion(world):
    legacy = accepted(world.engine, lambda c: absence(c, DAY, world.slots[0], world.teachers[0], source='LEGACY'))
    refused(world.engine, lambda c: c.execute(text('UPDATE absences SET source=NULL WHERE id=:id'), {'id': legacy}), 'provenance')
    refused(world.engine, lambda c: c.execute(text("UPDATE absences SET source='MANUAL' WHERE id=:id"), {'id': legacy}), 'provenance')
    p = accepted(world.engine, lambda c: post(c, DAY, world.slots[0]))
    refused(world.engine, lambda c: c.execute(text("UPDATE hallway_posts SET source='LEGACY' WHERE id=:id"), {'id': p}), 'provenance')


def test_academic_year_of_a_record_cannot_be_detached_or_rewritten(world):
    other = accepted(world.engine, lambda c: year(c, code='2027-2028', start='2027-09-01', end='2028-08-31', status='PLANNED'))
    a = accepted(world.engine, lambda c: absence(c, DAY, world.slots[0], world.teachers[0]))
    refused(world.engine, lambda c: c.execute(text('UPDATE absences SET academic_year_id=NULL WHERE id=:id'), {'id': a}), 'derived from the date')
    refused(world.engine, lambda c: c.execute(text('UPDATE absences SET academic_year_id=:y WHERE id=:id'), {'y': other, 'id': a}), 'derived from the date')


def test_closing_an_assignment_after_the_migration_records_the_time(live):
    def build(c):
        close(c, live.assignment, 'RELEASED', operation(c), end_reason='TEACHER_ABSENT')
        return one(c, 'SELECT closed_at FROM duty_assignments WHERE id=:id', id=live.assignment)
    assert accepted(live.engine, build) is not None
