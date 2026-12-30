"""Raw-SQL builders for the history-schema tests (PostgreSQL only)."""
from sqlalchemy import text


def one(conn, sql, **params):
    return conn.execute(text(sql), params).scalar()


def seed_people(conn, teachers=4):
    """Two sessions (Monday P1 and P2), ``teachers`` teachers, a group and a classroom."""
    slots = [one(conn, "INSERT INTO timeslots (weekday,period_number,start_time,end_time) VALUES ('Monday',:p,:s,:e) RETURNING id",
                 p=p, s=start, e=end) for p, (start, end) in ((1, ('08:25', '09:20')), (2, ('09:20', '10:15')))]
    people = [one(conn, "INSERT INTO teachers (first_name,last_name,email,active) VALUES ('H',:n,:m,true) RETURNING id",
                  n=f'T{i}', m=f'h{i}@x.test') for i in range(1, teachers + 1)]
    one(conn, "INSERT INTO class_groups (name) VALUES ('HG') RETURNING id")
    one(conn, "INSERT INTO classrooms (name) VALUES ('HR') RETURNING id")
    return slots, people


def year(conn, code='2026-2027', start='2026-09-01', end='2027-08-31', status='ACTIVE'):
    activated = 'now()' if status in ('ACTIVE', 'CLOSED') else 'NULL'
    closed = 'now()' if status == 'CLOSED' else 'NULL'
    return one(conn, f"INSERT INTO academic_years (code,name,starts_on,ends_on,status,activated_at,closed_at) "
                     f"VALUES (:c,:c,:s,:e,:st,{activated},{closed}) RETURNING id", c=code, s=start, e=end, st=status)


def operation(conn, kind='AUTO_ASSIGN', actor='SYSTEM', reason=None, at=None):
    if at:
        return one(conn, 'INSERT INTO operations (kind,actor_type,reason,occurred_at) VALUES (:k,:a,:r,:t) RETURNING id', k=kind, a=actor, r=reason, t=at)
    return one(conn, 'INSERT INTO operations (kind,actor_type,reason) VALUES (:k,:a,:r) RETURNING id', k=kind, a=actor, r=reason)


def record(conn, op_id, entity, entity_id, action='CREATE') -> int:
    """The record_changes row of a need (Phase 1C.2: every write of a need carries one)."""
    return one(conn, 'INSERT INTO record_changes (operation_id,entity_type,entity_id,action,"before","after") '
                     "VALUES (:o,:e,:i,:a,CAST(:b AS jsonb),'{}') RETURNING id", o=op_id, e=entity, i=entity_id, a=action, b=None if action == 'CREATE' else '{}')


def absence(conn, day, slot, absent, source='MANUAL', task='x'):
    op_id = operation(conn, 'ABSENCE_CREATE', 'ADMIN')
    need = one(conn, "INSERT INTO absences (date,timeslot_id,absent_teacher_id,class_group_id,classroom_id,task_left,source,created_operation_id) "
                     "VALUES (:d,:s,:t,(SELECT min(id) FROM class_groups),(SELECT min(id) FROM classrooms),:task,:src,:o) RETURNING id",
               d=day, s=slot, t=absent, src=source, o=op_id, task=task)
    record(conn, op_id, 'ABSENCE', need)
    return need


def post(conn, day, slot, name='GROUND'):
    return one(conn, "INSERT INTO hallway_posts (date,timeslot_id,post,source,generated_operation_id) VALUES (:d,:s,:p,'GENERATED',:o) RETURNING id",
               d=day, s=slot, p=name, o=operation(conn, 'HALLWAY_GENERATE'))


def staffed_post(conn, day, slot, teacher, name='GROUND'):
    """A corridor post and its holder."""
    need = post(conn, day, slot, name)
    assign(conn, operation(conn), teacher, post_id=need)
    return need


def change_absence(conn, need, action='UPDATE', **values):
    """UPDATE of an absence with its record_changes, as the services write it."""
    op_id = operation(conn, 'ABSENCE_CANCEL' if action == 'CANCEL' else 'ABSENCE_UPDATE', 'ADMIN')
    if action == 'CANCEL': values = {'status': 'CANCELLED', 'cancelled_operation_id': op_id, **values}
    conn.execute(text(f"UPDATE absences SET {', '.join(f'{c} = :{c}' for c in values)} WHERE id = :need"), {**values, 'need': need})
    record(conn, op_id, 'ABSENCE', need, action)
    return op_id


def cancel_post(conn, need):
    op_id = operation(conn, 'HALLWAY_CANCEL', 'ADMIN')
    conn.execute(text("UPDATE hallway_posts SET status = 'CANCELLED' WHERE id = :i"), {'i': need})
    record(conn, op_id, 'HALLWAY_POST', need, 'CANCEL')
    return op_id


def assign(conn, op_id, teacher, *, absence_id=None, post_id=None, mode='AUTO', replaces=None, weight=1.0, availability='GUARD'):
    """Opens an assignment for an absence or a corridor post (date/session/year copied from the need)."""
    table, column, activity, need = ('absences', 'absence_id', 'SUBSTITUTION', absence_id) if absence_id else ('hallway_posts', 'hallway_post_id', 'HALLWAY', post_id)
    return one(conn, f"INSERT INTO duty_assignments (academic_year_id,activity_type,{column},session_date,timeslot_id,teacher_id,mode,"
                     f"availability_type,weight,opened_operation_id,replaces_assignment_id) "
                     f"SELECT academic_year_id,:act,id,date,timeslot_id,:t,:m,:av,:w,:op,:r FROM {table} WHERE id=:n RETURNING id",
               act=activity, t=teacher, m=mode, av=availability, w=weight, op=op_id, r=replaces, n=need)


def close(conn, assignment_id, status, op_id, *, end_reason='SESSION_ENDED', evidence=None):
    conn.execute(text('UPDATE duty_assignments SET status=:s, closed_operation_id=:op, end_reason=:r, completion_evidence=:e WHERE id=:id'),
                 dict(s=status, op=op_id, r=end_reason, e=evidence, id=assignment_id))
