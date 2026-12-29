export type Teacher={id:number;first_name:string;last_name:string;email:string;active:boolean;duty_weight:number};
export type Group={id:number;name:string};
export type Classroom={id:number;name:string};
export type Slot={id:number;weekday:string;period_number:number;start_time:string;end_time:string};
export type User={sub:string;role:'admin'|'teacher';teacher_id?:number};
// A corridor post of one session. generated=false means the post has not been created yet
// (GET endpoints never create it): id and teacher_id are then null.
export type HallwayDuty={id:number|null;date:string;timeslot_id:number;post:string;label:string;teacher_id:number|null;generated:boolean;cancelled:boolean};
export type HallwayRoster={date:string;closed_reason:string|null;posts:{post:string;label:string}[];duties:HallwayDuty[];pending_count:number};
export type DashboardHallwayDuty=Pick<HallwayDuty,'timeslot_id'|'post'|'label'|'teacher_id'|'generated'|'cancelled'>;
export type DashboardData={date:string;closed_reason:string|null;substitutions:Absence[];absence_count:number;covering_count:number;unassigned_count:number;hallway_duties:DashboardHallwayDuty[];hallway_uncovered_count:number;hallway_pending_count:number};
export type Absence={id:number;date:string;timeslot_id:number;absent_teacher_id:number;class_group_id:number;class_group_name?:string|null;classroom_id:number;classroom_name?:string|null;task_left:string;observations?:string|null;substitute_teacher_id?:number|null;created_at?:string};
// A day without class: no corridors and no absences.
export type SchoolClosure={id:number;date:string;reason:string};
export type EmailLogEntry={id:number;recipient_email:string;subject:string;sent_at:string;status:'SUCCESS'|'ERROR';error_message:string|null};
// An EducaMadrid answer that was not imported, and why.
export type SyncPendingEntry={response_id:string;username:string|null;date:string|null;period:string|null;class_group:string|null;code:string;detail:string|null;assignment_ids:number[]};
// One execution of a scheduled job; attention says why an administrator should look at it.
export type SchedulerRun={id:number;job:'DAILY_GENERATION'|'SESSION_CLOSE'|'DAILY_FINALIZE'|'IDEMPOTENCY_CLEANUP';run_date:string;trigger:string;status:string;started_at:string;finished_at:string|null;detail:{code?:string;blocked_assignments?:number[]};attention:('FAILED'|'SYNC_FAILED'|'BLOCKED')[]};
// Somebody's duty. resolution: the correction it admits now; adjustable: whether that correction may adjust the load.
export type Assignment={id:number;activity_type:'SUBSTITUTION'|'HALLWAY';absence_id:number|null;hallway_post_id:number|null;session_date:string;timeslot_id:number;teacher_id:number;mode:string;status:string;completion_evidence:string|null;ended:boolean;resolution:'ANNUL'|'RELEASE'|null;adjustable:boolean};
export type TeacherAvailabilityStatus='GUARD'|'SUPPORT'|'BUSY'|'ABSENT'|'UNAVAILABLE';
export type TeacherStatusEntry={id:number;first_name:string;last_name:string;status:TeacherAvailabilityStatus};
