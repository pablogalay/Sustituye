"""Notification emails and their audit log (email_logs)."""
import logging
import os
import smtplib
from email.message import EmailMessage
from sqlalchemy.orm import Session
from ..models import Absence, EmailLog, Teacher, TimeSlot

logger = logging.getLogger(__name__)

def _deliver_email(db:Session, message:EmailMessage, log_context:str) -> bool:
    """Shared SMTP delivery used by every notification email; the caller only builds
    the message (Subject/To/body) and describes itself for the log lines.

    Every real delivery attempt (SMTP configured, so a send was actually tried) is
    recorded in EmailLog for audit purposes, since smtplib talks to the SMTP server
    directly and never leaves a copy of what it sent in that mailbox's own "Sent" folder."""
    host=os.getenv('SMTP_HOST','').strip()
    port=int(os.getenv('SMTP_PORT','587'))
    username=os.getenv('SMTP_USERNAME','').strip()
    password=os.getenv('SMTP_PASSWORD','').strip()
    sender=os.getenv('SMTP_FROM',username or 'no-reply@localhost').strip()
    use_tls=os.getenv('SMTP_USE_TLS','true').lower() not in {'0','false','no'}
    use_ssl=os.getenv('SMTP_USE_SSL','false').lower() in {'1','true','yes'}
    if not host or not sender:
        logger.info('SMTP not configured; skipping email for %s', log_context)
        return False
    message['From']=sender
    recipient=message['To'] or ''
    subject=message['Subject'] or ''
    # Quick-fix backup: BCC a copy to the sending mailbox itself, so a physical copy of
    # every notification lands somewhere reviewable. send_message() below resolves Bcc
    # into the SMTP recipient list but strips the header from what is actually
    # transmitted, so the visible recipients never see the sender listed twice.
    if sender.lower() not in {a.strip().lower() for a in recipient.split(',')}:
        message['Bcc']=sender
    try:
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=10) as smtp:
                if username and password:
                    smtp.login(username, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=10) as smtp:
                if use_tls:
                    smtp.starttls()
                if username and password:
                    smtp.login(username, password)
                smtp.send_message(message)
        db.add(EmailLog(recipient_email=recipient, subject=subject, status='SUCCESS'))
        db.commit()
        return True
    except Exception as error:
        logger.exception('Failed to send email for %s', log_context)
        db.rollback()
        db.add(EmailLog(recipient_email=recipient, subject=subject, status='ERROR', error_message=str(error)[:2000]))
        db.commit()
        return False

def _place_names(absence) -> tuple[str,str]:
    """Group and classroom names for a notification. ORM absences read them from the DB
    (class_group_name/classroom_name); plain snapshots of an absence that has since been
    edited or deleted carry them as class_group/classroom instead."""
    group=getattr(absence,'class_group_name',None) or getattr(absence,'class_group',None)
    classroom=getattr(absence,'classroom_name',None) or getattr(absence,'classroom',None)
    return group or 'no disponible', classroom or 'no disponible'

def send_substitution_email(db:Session, absence:Absence, substitute_teacher_id:int) -> bool:
    substitute=db.get(Teacher, substitute_teacher_id)
    absent=db.get(Teacher, absence.absent_teacher_id)
    time_slot=db.get(TimeSlot, absence.timeslot_id)
    if not substitute or not time_slot:
        logger.warning('Skipping substitution email because related records are missing for absence_id=%s', absence.id)
        return False

    group_name,classroom_name=_place_names(absence)

    message=EmailMessage()
    message['Subject']=f'[NUEVA ASIGNACIÓN] Sustitución asignada: {time_slot.weekday} sesión {time_slot.period_number}'
    message['To']=substitute.email
    message.set_content(
        '\n'.join([
            f'Hola {substitute.first_name} {substitute.last_name},',
            '',
            'Se te ha asignado una sustitución con estos datos:',
            f'- Fecha: {absence.date.isoformat()}',
            f'- Sesión: {time_slot.weekday} sesión {time_slot.period_number} ({time_slot.start_time.strftime("%H:%M")}-{time_slot.end_time.strftime("%H:%M")})',
            f'- Profesor/a ausente: {absent.first_name} {absent.last_name}' if absent else '- Profesor/a ausente: no disponible',
            f'- Grupo: {group_name}',
            f'- Aula: {classroom_name}',
            f'- Tarea: {absence.task_left}',
            f'- Observaciones: {absence.observations or "-"}',
            '',
            'Recibirás este aviso porque la sustitución te ha sido asignada en el sistema.',
        ])
    )
    return _deliver_email(db, message, f'substitution absence_id={absence.id}')

def send_substitution_cancelled_email(db:Session, absence, substitute_teacher_id:int) -> bool:
    """Notifies a teacher that a substitution is no longer theirs: the absence was cancelled
    or moved, or somebody else covers it now (also when a cascade released it, D-15)."""
    substitute=db.get(Teacher, substitute_teacher_id)
    absent=db.get(Teacher, absence.absent_teacher_id)
    time_slot=db.get(TimeSlot, absence.timeslot_id)
    if not substitute or not time_slot:
        logger.warning('Skipping cancellation email because related records are missing for absence_id=%s', absence.id)
        return False

    group_name,classroom_name=_place_names(absence)

    message=EmailMessage()
    message['Subject']=f'[CANCELACIÓN] Sustitución cancelada: {time_slot.weekday} sesión {time_slot.period_number}'
    message['To']=substitute.email
    message.set_content(
        '\n'.join([
            f'Hola {substitute.first_name} {substitute.last_name},',
            '',
            'La sustitución que tenías asignada se ha eliminado y ya no debes cubrirla:',
            f'- Fecha: {absence.date.isoformat()}',
            f'- Sesión: {time_slot.weekday} sesión {time_slot.period_number} ({time_slot.start_time.strftime("%H:%M")}-{time_slot.end_time.strftime("%H:%M")})',
            f'- Profesor/a ausente: {absent.first_name} {absent.last_name}' if absent else '- Profesor/a ausente: no disponible',
            f'- Grupo: {group_name}',
            f'- Aula: {classroom_name}',
            '',
            'Recibirás este aviso porque la sustitución cancelada estaba asignada a ti en el sistema.',
        ])
    )
    return _deliver_email(db, message, f'substitution cancellation absence_id={absence.id}')

def send_absence_updated_email(db:Session, absence, substitute_teacher_id:int) -> bool:
    """Notifies the already-assigned substitute that the task or classroom of a
    substitution they're covering changed after the original assignment email was
    sent, so they don't show up with outdated instructions."""
    substitute=db.get(Teacher, substitute_teacher_id)
    absent=db.get(Teacher, absence.absent_teacher_id)
    time_slot=db.get(TimeSlot, absence.timeslot_id)
    if not substitute or not time_slot:
        logger.warning('Skipping absence-update email because related records are missing for absence_id=%s', absence.id)
        return False

    group_name,classroom_name=_place_names(absence)

    message=EmailMessage()
    message['Subject']=f'[ACTUALIZACIÓN] Tarea modificada para tu guardia en {group_name}'
    message['To']=substitute.email
    message.set_content(
        '\n'.join([
            f'Hola {substitute.first_name} {substitute.last_name},',
            '',
            'Se han actualizado los datos de la sustitución que ya tienes asignada:',
            f'- Fecha: {absence.date.isoformat()}',
            f'- Sesión: {time_slot.weekday} sesión {time_slot.period_number} ({time_slot.start_time.strftime("%H:%M")}-{time_slot.end_time.strftime("%H:%M")})',
            f'- Profesor/a ausente: {absent.first_name} {absent.last_name}' if absent else '- Profesor/a ausente: no disponible',
            f'- Grupo: {group_name}',
            f'- Aula: {classroom_name}',
            f'- Tarea: {absence.task_left}',
            f'- Observaciones: {absence.observations or "-"}',
            '',
            'Estos datos sustituyen a los que recibiste en el aviso anterior.',
        ])
    )
    return _deliver_email(db, message, f'absence update absence_id={absence.id}')

def send_history_corrected_email(db:Session, teacher_id:int, day, timeslot_id:int, what:str, *, covered:bool) -> bool:
    """Tells a teacher that an administrator corrected the history of an ended session: a duty
    is recorded as theirs, or no longer is (D-15). It asks for nothing. The reason is not sent:
    it is free text of the administration and may mention other people."""
    teacher=db.get(Teacher, teacher_id)
    time_slot=db.get(TimeSlot, timeslot_id)
    if not teacher or not time_slot:
        logger.warning('Skipping correction email because related records are missing for teacher_id=%s', teacher_id)
        return False
    message=EmailMessage()
    message['Subject']=f'[CORRECCIÓN] Historial de guardias: {day.isoformat()} sesión {time_slot.period_number}'
    message['To']=teacher.email
    message.set_content(
        '\n'.join([
            f'Hola {teacher.first_name} {teacher.last_name},',
            '',
            'Se ha corregido el historial de una sesión que ya terminó. '+('Esta guardia figura ahora como hecha por ti:' if covered else 'Esta guardia ya no figura como hecha por ti:'),
            f'- Fecha: {day.isoformat()}',
            f'- Sesión: {time_slot.weekday} sesión {time_slot.period_number} ({time_slot.start_time.strftime("%H:%M")}-{time_slot.end_time.strftime("%H:%M")})',
            f'- Guardia: {what}',
            '',
            'No tienes que hacer nada. Si no es correcto, avisa a la administración del centro.',
        ])
    )
    return _deliver_email(db, message, f'history correction teacher_id={teacher_id}')
