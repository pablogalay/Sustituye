import {useEffect,useRef,useState} from 'react';
import {MeetingRoomRounded} from '@mui/icons-material';
import {Alert,Box,Chip,Paper,Stack,TextField,Typography} from '@mui/material';
import type {Teacher,Slot,HallwayRoster} from '../types/index';
import {api} from '../services/api';
import {slotRange,todayIso} from '../utils/dates';
import {Empty,Loading} from '../components/Feedback';
import {CancelHallwayButton} from '../components/CancelHallwayButton';
import {GenerateHallwayButton} from '../components/GenerateHallwayButton';

export function Hallway({admin,teachers,slots,currentTeacherId}:{admin:boolean;teachers:Teacher[];slots:Slot[];currentTeacherId?:number}){
  const [day,setDay]=useState(todayIso());
  const [data,setData]=useState<HallwayRoster>();
  const [error,setError]=useState('');
  // Only the last request counts: a late answer would show one day while the buttons act on another.
  const latest=useRef(0);
  const load=()=>{const mine=++latest.current;setData(undefined);setError('');api('/hallway-duties?day='+day).then(x=>{if(mine===latest.current)setData(x)}).catch((e:any)=>{if(mine===latest.current)setError(e.message)})};
  useEffect(load,[day]);
  const teacherName=(id:number|null)=>{const t=teachers.find(x=>x.id===id);return t?`${t.first_name} ${t.last_name}`:'Sin cubrir'};
  const daySlots=data?slots.filter(s=>data.duties.some(d=>d.timeslot_id===s.id)).sort((a,b)=>a.period_number-b.period_number):[];
  const dutyAt=(slotId:number,post:string)=>data!.duties.find(d=>d.timeslot_id===slotId&&d.post===post)||null;
  const uncovered=data?data.duties.filter(d=>d.generated&&!d.cancelled&&d.teacher_id===null).length:0;
  const live=!!data?.duties.some(d=>!d.cancelled);
  const pending=data?data.pending_count:0;
  // Past days are frozen: their roster is shown exactly as stored and can no longer be generated.
  const canGenerate=admin&&(pending>0||uncovered>0)&&day>=todayIso();
  const canCancel=admin&&!!data?.duties.some(d=>d.generated&&!d.cancelled)&&day>=todayIso();
  return <Stack spacing={3}>
    <Paper sx={{p:{xs:2,sm:3},borderRadius:3}}>
      <Stack direction={{xs:'column',sm:'row'}} spacing={2} alignItems={{sm:'center'}} justifyContent="space-between">
        <Box>
          <Typography variant="h6">Puestos de pasillo</Typography>
          <Typography variant="body2" color="text.secondary">Se asignan en orden (planta baja, primera y segunda) con el profesorado que queda libre tras las sustituciones.</Typography>
        </Box>
        <Stack direction="row" spacing={1.5} alignItems="center">
          <TextField size="small" label="Día" type="date" value={day} onChange={e=>setDay(e.target.value)} slotProps={{inputLabel:{shrink:true}}}/>
          {data&&daySlots.length>0&&(pending?<Chip size="small" variant="outlined" label={`${pending} sin generar`}/>:<Chip size="small" color={uncovered?'warning':live?'success':'default'} label={uncovered?`${uncovered} sin cubrir`:live?'Todo cubierto':'Anuladas'}/>)}
        </Stack>
      </Stack>
    </Paper>
    {error&&<Alert severity="error">{error}</Alert>}
    {canGenerate&&daySlots.length>0&&<GenerateHallwayButton day={day} refill={pending===0} onGenerated={load}/>}
    {!admin&&data&&pending>0&&daySlots.length>0&&<Alert severity="info">Jefatura de estudios aún no ha generado todas las guardias de pasillo de este día.</Alert>}
    {!data?(error?null:<Loading/>):daySlots.length===0?<Paper sx={{borderRadius:3}}><Empty icon={<MeetingRoomRounded/>} text={data.closed_reason?`Ese día no hay clase: ${data.closed_reason}.`:"Ese día no tiene sesiones lectivas."}/></Paper>:
      <Paper sx={{borderRadius:3,overflow:'hidden'}}>
        <Box sx={{overflowX:'auto'}}>
          <Box component="table" sx={{width:'100%',borderCollapse:'collapse',minWidth:720,'th':{p:1.5,bgcolor:'#f8f9fc',fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap',borderBottom:'1px solid #e9eaf2'},'td':{p:1.5,borderBottom:'1px solid #f0f1f5'},'td:first-of-type':{fontWeight:700,whiteSpace:'nowrap'}}}>
            <thead><tr><th style={{textAlign:'left'}}>Sesión</th>{data.posts.map(p=><th key={p.post} style={{textAlign:'left'}}>{p.label}</th>)}</tr></thead>
            <tbody>{daySlots.map(s=><tr key={s.id}><td>{slotRange(s)}</td>{data.posts.map(p=>{const duty=dutyAt(s.id,p.post);const mine=duty?.teacher_id===currentTeacherId&&currentTeacherId!==undefined;return <td key={p.post}>{duty&&!duty.generated?<Chip size="small" variant="outlined" label="Sin generar"/>:<Chip size="small" variant={duty?.teacher_id?'filled':'outlined'} color={duty?.cancelled?'default':!duty?.teacher_id?'warning':mine?'success':'default'} label={duty?.cancelled?'Anulado':teacherName(duty?.teacher_id??null)}/>}</td>})}</tr>)}</tbody>
          </Box>
        </Box>
      </Paper>}
    {canCancel&&<Box><CancelHallwayButton key={day} day={day} onCancelled={load}/></Box>}
  </Stack>
}
