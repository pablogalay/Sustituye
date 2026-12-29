import type {Absence,Assignment,Slot,Teacher} from '../../src/types/index';

// Synthetic people and dates.
export const slots:Slot[]=[{id:1,weekday:'Monday',period_number:1,start_time:'08:25:00',end_time:'09:20:00'}];
export const teachers:Teacher[]=[1,2,3].map(id=>({id,first_name:'Docente',last_name:String(id),email:`docente${id}@example.test`,active:true,duty_weight:1}));
export const PAST='2020-09-07',FUTURE='2099-09-07';  // both are Mondays
export const absence=(over:Partial<Absence>={}):Absence=>({id:10,date:FUTURE,timeslot_id:1,absent_teacher_id:1,class_group_id:1,class_group_name:'1A',classroom_id:1,classroom_name:'B1',task_left:'Leer',observations:null,substitute_teacher_id:2,...over});
export const duty=(over:Partial<Assignment>={}):Assignment=>({id:31,activity_type:'SUBSTITUTION',absence_id:10,hallway_post_id:null,session_date:PAST,timeslot_id:1,teacher_id:2,mode:'AUTO',status:'COMPLETED',completion_evidence:'SESSION_ENDED',ended:true,resolution:'ANNUL',adjustable:false,...over});
