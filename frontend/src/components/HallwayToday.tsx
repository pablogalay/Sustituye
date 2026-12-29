import {MeetingRoomRounded} from '@mui/icons-material';
import {Box,Chip,Paper,Stack,Typography} from '@mui/material';
import type {Teacher,Slot,DashboardHallwayDuty} from '../types/index';
import {slotRange} from '../utils/dates';
import {Empty} from './Feedback';
import {GenerateHallwayButton} from './GenerateHallwayButton';

export function HallwayToday({day,closedReason,duties,teachers,slots,onGenerated}:{day:string;closedReason:string|null;duties:DashboardHallwayDuty[];teachers:Teacher[];slots:Slot[];onGenerated:()=>void}){
  const teacherName=(id:number|null)=>{const t=teachers.find(x=>x.id===id);return t?`${t.first_name} ${t.last_name}`:'Sin cubrir'};
  const daySlots=slots.filter(s=>duties.some(d=>d.timeslot_id===s.id)).sort((a,b)=>a.period_number-b.period_number);
  const labels=duties.filter((d,i)=>duties.findIndex(x=>x.post===d.post)===i);
  const uncovered=duties.filter(d=>d.generated&&!d.cancelled&&d.teacher_id===null).length;
  const live=duties.some(d=>!d.cancelled);
  const pending=duties.filter(d=>!d.generated).length;
  return <Paper sx={{p:{xs:2,sm:3},borderRadius:3}}>
    <Stack direction="row" justifyContent="space-between" alignItems="center" sx={{mb:2.5}}>
      <Box><Typography variant="h6">Guardias de pasillo de hoy</Typography><Typography variant="body2" color="text.secondary">Se cubren tras las sustituciones, de la planta baja hacia arriba.</Typography></Box>
      {duties.length>0&&(pending?<Chip size="small" variant="outlined" label={`${pending} sin generar`}/>:<Chip size="small" color={uncovered?'warning':live?'success':'default'} label={uncovered?`${uncovered} sin cubrir`:live?'Todo cubierto':'Anuladas'}/>)}
    </Stack>
    {(pending>0||uncovered>0)&&<Box sx={{mb:2}}><GenerateHallwayButton day={day} refill={pending===0} onGenerated={onGenerated}/></Box>}
    {daySlots.length===0?<Empty icon={<MeetingRoomRounded/>} text={closedReason?`Hoy no hay clase: ${closedReason}.`:"Hoy no hay sesiones lectivas."}/>:
      <Box sx={{overflowX:'auto'}}>
        <Box component="table" sx={{width:'100%',borderCollapse:'collapse',minWidth:640,'th':{p:1.25,bgcolor:'#f8f9fc',fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap',borderBottom:'1px solid #e9eaf2',textAlign:'left'},'td':{p:1.25,borderBottom:'1px solid #f0f1f5'},'td:first-of-type':{fontWeight:700,whiteSpace:'nowrap'}}}>
          <thead><tr><th>Sesión</th>{labels.map(l=><th key={l.post}>{l.label}</th>)}</tr></thead>
          <tbody>{daySlots.map(s=><tr key={s.id}>
            <td>{slotRange(s)}</td>
            {labels.map(l=>{const duty=duties.find(d=>d.timeslot_id===s.id&&d.post===l.post);return <td key={l.post}>{duty&&!duty.generated?<Chip size="small" variant="outlined" label="Sin generar"/>:<Chip size="small" variant={duty?.teacher_id?'filled':'outlined'} color={duty?.teacher_id||duty?.cancelled?'default':'warning'} label={duty?.cancelled?'Anulado':teacherName(duty?.teacher_id??null)}/>}</td>})}
          </tr>)}</tbody>
        </Box>
      </Box>}
  </Paper>
}
