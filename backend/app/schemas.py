from datetime import date, time, datetime
from typing import Annotated, Literal
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from .core.clock import ensure_utc
# An instant serialised in UTC with an explicit offset (e.g. 2026-12-05T10:00:00Z), so
# clients never read it as local time. Activity dates stay plain ``date`` values.
UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]
class TeacherIn(BaseModel):
    first_name: str
    last_name: str
    # School installations often use internal mail domains (for example .local).
    # The database still enforces uniqueness, while this accepts those valid
    # internal identifiers on input and output.
    email: str
    active: bool = True
    password: str | None = None
    # How much each guard duty counts for this teacher's load-balancing counters.
    # Above 1 for part-time staff so they accumulate load faster per duty and are
    # picked less often than full-time colleagues.
    duty_weight: float = Field(1.0, gt=0)
class TeacherOut(BaseModel):
    id: int
    first_name: str
    last_name: str
    email: str
    active: bool
    duty_weight: float
    model_config=ConfigDict(from_attributes=True)
class TimeSlotOut(BaseModel): id:int; weekday:str; period_number:int; start_time:time; end_time:time; model_config=ConfigDict(from_attributes=True)
class AvailabilityEntryIn(BaseModel):
    timeslot_id: int
    duty_type: str
class AvailabilityIn(BaseModel):
    teacher_id: int
    entries: list[AvailabilityEntryIn]
class AbsenceIn(BaseModel):
    date:date; timeslot_id:int; absent_teacher_id:int; class_group:str; classroom:str; task_left:str; observations:str|None=None
    # Only the sync service sends it, and always: the id of the LimeSurvey answer (design 5.6).
    external_ref: Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9._:-]{1,64}$')] | None = None
# Why an administrator corrects something already past: kept with the operation.
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
class AbsenceManualAssignIn(BaseModel): substitute_id: int; reason: Reason | None = None
def _not_zero(value: float) -> float:
    if value == 0: raise ValueError('The amount cannot be zero')
    return value
LoadAmount = Annotated[float, Field(ge=-1000, le=1000, allow_inf_nan=False), AfterValidator(_not_zero)]
class AssignmentReleaseIn(BaseModel):
    reason: Reason
    # Only for a LEGACY substitution, whose load is in the opening balances (D-06).
    load_adjustment: LoadAmount | None = None
class AssignmentAnnulIn(AssignmentReleaseIn):
    annulled_reason: Literal['NOT_PERFORMED','RECORD_ERROR']
class LoadAdjustmentIn(BaseModel):
    """Substitutions are balanced per weekly session, corridors as a whole (1.8)."""
    teacher_id: int
    activity_type: Literal['SUBSTITUTION','HALLWAY']
    timeslot_id: int | None = None
    amount: LoadAmount
    reason: Reason
    @model_validator(mode='after')
    def _slot_of_a_substitution(self):
        if (self.activity_type=='SUBSTITUTION')!=(self.timeslot_id is not None): raise ValueError('A substitution needs its session, and a corridor has none')
        return self
class LoadAdjustmentOut(BaseModel): id:int; teacher_id:int; activity_type:str; timeslot_id:int|None; amount:float; load:float
class AssignmentOut(BaseModel):
    """What an administrator needs to correct or confirm a duty. ``resolution``: the correction it
    admits now, if any; ``adjustable``: whether that correction may carry a load adjustment."""
    id: int; activity_type: str; absence_id: int | None; hallway_post_id: int | None; session_date: date; timeslot_id: int; teacher_id: int
    mode: str; status: str; completion_evidence: str | None
    ended: bool; resolution: Literal['ANNUL','RELEASE'] | None; adjustable: bool
class AbsenceUpdateIn(BaseModel):
    # A teacher may only correct what doesn't affect the automatic substitute
    # assignment: the task description and the classroom. date/timeslot/class_group
    # are intentionally absent here — changing those would require recalculating
    # availability and the assigned substitute, so callers must delete and
    # recreate the absence instead of editing them in place.
    task_left: str | None = None
    classroom: str | None = None
class AbsenceOut(BaseModel): id:int; date:date; timeslot_id:int; absent_teacher_id:int; class_group_id:int; class_group_name:str|None=None; classroom_id:int; classroom_name:str|None=None; task_left:str; observations:str|None; substitute_teacher_id:int|None; created_at:UtcDatetime; model_config=ConfigDict(from_attributes=True)
class AdminAbsenceUpdateIn(BaseModel):
    # A full administrative replace: unlike AbsenceUpdateIn (the teacher's own
    # task/classroom-only PATCH), every editable field is required here since this is
    # a PUT — the admin UI always sends the complete, current state of the form.
    # substitute_id is explicitly nullable: None unassigns and leaves the absence pending.
    date: date
    timeslot_id: int
    class_group: str
    classroom: str
    task_left: str
    observations: str | None = None
    substitute_id: int | None = None
    # Required only to correct a session that has ended.
    reason: Reason | None = None
class SyncPendingOut(BaseModel):
    """An EducaMadrid answer that was not imported, and why (Phase 1C.3, D-19)."""
    response_id: str; username: str | None = None; date: str | None = None; period: str | None = None; class_group: str | None = None
    code: str; detail: str | None = None; assignment_ids: list[int] = []
class SchoolClosureIn(BaseModel):
    """A day without class, or every weekday between two."""
    starts_on: date
    ends_on: date | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    @model_validator(mode='after')
    def _range(self):
        self.ends_on = self.ends_on or self.starts_on
        if not 0 <= (self.ends_on - self.starts_on).days <= 120: raise ValueError('The range must end on or after its start, and last 120 days at most')
        return self
class SchoolClosureOut(BaseModel): id:int; date:date; reason:str; model_config=ConfigDict(from_attributes=True)
class SchedulerRunOut(BaseModel):
    """An execution of a scheduled job. ``attention``: why an administrator should look at it, if so."""
    id: int; job: str; run_date: date; trigger: str; status: str; started_at: UtcDatetime; finished_at: UtcDatetime | None
    detail: dict; attention: list[Literal['FAILED','SYNC_FAILED','BLOCKED']] = []
    model_config=ConfigDict(from_attributes=True)
class EmailLogOut(BaseModel):
    id: int
    recipient_email: str
    subject: str
    sent_at: UtcDatetime
    status: str
    error_message: str | None
    model_config=ConfigDict(from_attributes=True)
class LoginIn(BaseModel):
    # Administrator accounts may use internal addresses such as
    # ``admin@school.local``. Authentication compares this identifier with the
    # configured value, so DNS-style email validation must not reject it.
    email: str
    password: str
