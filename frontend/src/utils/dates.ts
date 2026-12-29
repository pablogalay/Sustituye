import dayjs from 'dayjs';
import type {Dayjs} from 'dayjs';
import type {Slot} from '../types/index';

export const dayShort:Record<string,string>={Monday:'Lun',Tuesday:'Mar',Wednesday:'Mié',Thursday:'Jue',Friday:'Vie'};
export const slotStart=(s:Slot)=>s.start_time.slice(0,5);
export const slotRange=(s:Slot)=>`${s.start_time.slice(0,5)}–${s.end_time.slice(0,5)}`;
// dayjs' Day.prototype.day(): 0=Sunday..6=Saturday, matching TimeSlot.weekday values used by the backend.
export const WEEKDAY_BY_DAY_INDEX=['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
export const isWeekend=(d:Dayjs)=>d.day()===0||d.day()===6;
// Time handling mirrors backend/app/core/clock.py:
// - Activity dates (absence.date, duty.date) are plain 'YYYY-MM-DD' strings meaning that day in
//   Madrid. They are never turned into instants, so no time zone can shift them.
// - Instants (created_at, sent_at) arrive as UTC ISO strings with an offset and are shown in Madrid time.
// - "Today" is the current date in Madrid, not the UTC date: toISOString() would still return
//   yesterday between 00:00 and 01:00 (02:00 in summer).
export const SCHOOL_TIME_ZONE='Europe/Madrid';
const isoDateIn=new Intl.DateTimeFormat('en-CA',{timeZone:SCHOOL_TIME_ZONE,year:'numeric',month:'2-digit',day:'2-digit'});
export const madridDateIso=(instant:Date)=>isoDateIn.format(instant);
export const todayIso=()=>madridDateIso(new Date());
// Formats a 'YYYY-MM-DD' activity date without ever converting it to an instant.
export const formatActivityDate=(iso:string,options:Intl.DateTimeFormatOptions={})=>{const [y,m,d]=iso.split('-').map(Number);return new Date(Date.UTC(y,m-1,d)).toLocaleDateString('es-ES',{timeZone:'UTC',...options})};
// Formats a UTC instant as Madrid wall-clock time.
export const formatInstant=(iso:string)=>new Date(iso).toLocaleString('es-ES',{timeZone:SCHOOL_TIME_ZONE,dateStyle:'short',timeStyle:'short'});
// Madrid wall-clock time of an instant as 'YYYY-MM-DD HH:MM', which sorts as text.
const wallClock=new Intl.DateTimeFormat('sv-SE',{timeZone:SCHOOL_TIME_ZONE,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
const reached=(date:string,time:string)=>`${date} ${time.slice(0,5)}`<=wallClock.format(new Date());
// Same rules as the backend (services/sessions.py): only to show the right options, it decides.
export const sessionStarted=(date:string,slot?:Slot)=>!!slot&&reached(date,slot.start_time);
export const sessionEnded=(date:string,slot?:Slot)=>!!slot&&reached(date,slot.end_time);
