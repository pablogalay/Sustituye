import {useEffect,useMemo,useRef,useState} from 'react';
import {CancelRounded,CheckCircleRounded,DescriptionRounded,EditRounded,WarningAmberRounded} from '@mui/icons-material';
import {Alert,Avatar,Box,Button,Chip,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle,Divider,FormControl,FormHelperText,IconButton,InputLabel,MenuItem,Paper,Select,Snackbar,Stack,TextField,Tooltip,Typography} from '@mui/material';
import {DatePicker} from '@mui/x-date-pickers/DatePicker';
import {LocalizationProvider} from '@mui/x-date-pickers/LocalizationProvider';
import {AdapterDayjs} from '@mui/x-date-pickers/AdapterDayjs';
import dayjs from 'dayjs';
import type {Dayjs} from 'dayjs';
import type {Teacher,Group,Classroom,Slot,Absence} from '../types/index';
import {api,newSubmissionKey} from '../services/api';
import {dayShort,slotRange,WEEKDAY_BY_DAY_INDEX,isWeekend,todayIso,formatActivityDate,sessionStarted,sessionEnded} from '../utils/dates';
import {Empty} from '../components/Feedback';
import {CancelAbsenceDialog} from '../components/CancelAbsenceDialog';
import {ResolveDuties} from '../components/ResolveDuties';

export function AbsenceForm({teachers,slots,groups,classrooms,currentTeacherId}:{teachers:Teacher[];slots:Slot[];groups:Group[];classrooms:Classroom[];currentTeacherId?:number}){
  const [form,setForm]=useState<any>({date:todayIso(),period:'',absent_teacher_id:currentTeacherId||'',class_group:'',classroom:'',task_left:'',observations:''});
  const [result,setResult]=useState<any>(),[error,setError]=useState('');
  const [mine,setMine]=useState<Absence[]>([]);
  const [cancelTarget,setCancelTarget]=useState<Absence|null>(null);
  const [blockedBy,setBlockedBy]=useState<number[]>([]);
  const [sending,setSending]=useState(false);
  // Kept while the same data is sent again; new data, or a finished submission, gets another one.
  const submissionKey=useRef(newSubmissionKey());
  const [editTarget,setEditTarget]=useState<Absence|null>(null);
  const [editForm,setEditForm]=useState({classroom:'',task_left:''});
  const [editError,setEditError]=useState('');
  const [editSaving,setEditSaving]=useState(false);
  const [snackbarOpen,setSnackbarOpen]=useState(false);
  useEffect(()=>{if(currentTeacherId)setForm((v:any)=>({...v,absent_teacher_id:currentTeacherId}))},[currentTeacherId]);
  const refreshMine=async()=>{if(currentTeacherId)setMine(await api(`/absences?date_from=${todayIso()}&teacher_id=${currentTeacherId}`))};
  useEffect(()=>{refreshMine()},[currentTeacherId]);
  const set=(key:string,value:any)=>{submissionKey.current=newSubmissionKey();setBlockedBy([]);setForm({...form,[key]:value})};
  // One entry per generic period (1ª, 2ª...), independent of weekday: the same slot structure repeats Monday-Friday.
  const genericSessions=useMemo(()=>{const byPeriod=new Map<number,Slot>();slots.forEach(s=>{if(!byPeriod.has(s.period_number))byPeriod.set(s.period_number,s)});return [...byPeriod.values()].sort((a,b)=>a.period_number-b.period_number)},[slots]);
  // Crosses the chosen date's weekday with the chosen generic period to find the exact TimeSlot id the backend expects.
  const resolvedTimeslotId=useMemo(()=>{if(!form.date||!form.period)return undefined;const weekday=WEEKDAY_BY_DAY_INDEX[dayjs(form.date).day()];return slots.find(s=>s.weekday===weekday&&s.period_number===form.period)?.id},[form.date,form.period,slots]);
  const submit=async()=>{try{setError('');setResult(undefined);setBlockedBy([]);if(!resolvedTimeslotId){setError('La fecha elegida no tiene sesiones lectivas.');return}setSending(true);setResult(await api('/absences',{method:'POST',headers:{'Idempotency-Key':submissionKey.current},body:JSON.stringify({...form,timeslot_id:resolvedTimeslotId})}));submissionKey.current=newSubmissionKey();await refreshMine()}catch(e:any){setError(e.message);if(!currentTeacherId&&e.body?.assignment_ids&&resolvedTimeslotId&&sessionEnded(form.date,slots.find(s=>s.id===resolvedTimeslotId)))setBlockedBy(e.body.assignment_ids)}finally{setSending(false)}};
  const groupName=(a:Absence)=>a.class_group_name||groups.find(x=>x.id===a.class_group_id)?.name||'Grupo';
  const classroomName=(a:Absence)=>a.classroom_name||classrooms.find(x=>x.id===a.classroom_id)?.name||'Aula';
  const openEdit=(a:Absence)=>{setEditTarget(a);setEditForm({classroom:classroomName(a),task_left:a.task_left});setEditError('')};
  const closeEdit=()=>{if(!editSaving){setEditTarget(null);setEditError('')}};
  const saveEdit=async()=>{
    if(!editTarget)return;
    if(!editForm.classroom.trim()||!editForm.task_left.trim()){setEditError('El aula y la tarea no pueden estar vacías.');return}
    try{
      setEditSaving(true);setEditError('');
      await api('/absences/'+editTarget.id,{method:'PATCH',body:JSON.stringify({classroom:editForm.classroom,task_left:editForm.task_left})});
      await refreshMine();
      setEditTarget(null);
      setSnackbarOpen(true);
    }catch(e:any){setEditError(e.message)}finally{setEditSaving(false)}
  };
  return <Stack spacing={3}>
    <Box sx={{maxWidth:880}}><Paper sx={{p:{xs:2,sm:3.5},borderRadius:3}}><Stack direction="row" spacing={1.5} alignItems="center" sx={{mb:3}}><Avatar variant="rounded" sx={{bgcolor:'#eef2ff',color:'primary.main'}}><DescriptionRounded/></Avatar><Box><Typography variant="h6">Datos de la ausencia</Typography><Typography variant="body2" color="text.secondary">La sustitución se asignará automáticamente al guardar.</Typography></Box></Stack><Stack spacing={2.25}><Box sx={{display:'grid',gridTemplateColumns:{xs:'1fr',sm:'1fr 1fr'},gap:2}}>
      <LocalizationProvider dateAdapter={AdapterDayjs}><DatePicker label="Fecha" value={dayjs(form.date)} onChange={(value:Dayjs|null)=>value&&set('date',value.format('YYYY-MM-DD'))} shouldDisableDate={isWeekend} slotProps={{textField:{fullWidth:true}}}/></LocalizationProvider>
      <FormControl fullWidth><InputLabel>Sesión afectada</InputLabel><Select label="Sesión afectada" value={form.period} onChange={e=>set('period',e.target.value)}>{genericSessions.map(s=><MenuItem key={s.period_number} value={s.period_number}>{s.period_number}ª sesión ({slotRange(s)})</MenuItem>)}</Select></FormControl>
    </Box>{!currentTeacherId&&<FormControl fullWidth><InputLabel>Profesor/a ausente</InputLabel><Select label="Profesor/a ausente" value={form.absent_teacher_id} onChange={e=>set('absent_teacher_id',e.target.value)}>{teachers.map(t=><MenuItem key={t.id} value={t.id}>{t.first_name} {t.last_name}</MenuItem>)}</Select></FormControl>}<Box sx={{display:'grid',gridTemplateColumns:{xs:'1fr',sm:'1fr 1fr'},gap:2}}><TextField fullWidth required label="Grupo" placeholder="Ej. 3º ESO B" value={form.class_group} onChange={e=>set('class_group',e.target.value)}/><TextField fullWidth required label="Aula" placeholder="Ej. B-204" value={form.classroom} onChange={e=>set('classroom',e.target.value)}/></Box><TextField fullWidth required label="Tarea o instrucciones" placeholder="Indica el trabajo que debe realizar el grupo" multiline minRows={3} value={form.task_left} onChange={e=>set('task_left',e.target.value)}/><TextField fullWidth label="Observaciones" placeholder="Información adicional para la persona sustituta" multiline minRows={2} value={form.observations} onChange={e=>set('observations',e.target.value)}/>{error&&<Alert severity="error">{error}</Alert>}{blockedBy.length>0&&<ResolveDuties assignmentIds={blockedBy} onResolved={()=>{setBlockedBy([]);submit()}}/>}{result&&<Alert severity={result.substitute_teacher_id?'success':'warning'} icon={result.substitute_teacher_id?<CheckCircleRounded/>:<WarningAmberRounded/>}>{result.substitute_teacher_id?'Ausencia registrada y sustitución asignada correctamente.':'Ausencia registrada, pero todavía no hay una persona disponible para cubrirla.'}</Alert>}<Box sx={{display:'flex',justifyContent:'flex-end'}}><Button size="large" variant="contained" startIcon={<CheckCircleRounded/>} onClick={submit} disabled={sending||!resolvedTimeslotId||!form.absent_teacher_id||!form.class_group.trim()||!form.classroom.trim()||!form.task_left.trim()}>Registrar ausencia</Button></Box></Stack></Paper></Box>

    {currentTeacherId&&<Box sx={{maxWidth:880}}>
      <Paper sx={{borderRadius:3,overflow:'hidden'}}>
        <Box sx={{p:2.5,borderBottom:'1px solid #eceef4'}}>
          <Typography variant="h6">Tus ausencias comunicadas</Typography>
          <Typography variant="body2" color="text.secondary">De hoy en adelante. Puedes corregir el aula o la tarea, o anularla hasta que empiece la sesión; si ya hay un sustituto/a asignado/a, se le avisará del cambio por correo.</Typography>
        </Box>
        {mine.length===0?<Empty icon={<DescriptionRounded/>} text="No tienes ausencias comunicadas próximamente."/>:
          <Stack divider={<Divider flexItem/>}>{mine.map(a=>{
            const slot=slots.find(s=>s.id===a.timeslot_id);
            const editable=a.date>=todayIso();
            return <Stack key={a.id} direction="row" justifyContent="space-between" alignItems="center" sx={{p:2.25}}>
              <Box>
                <Typography fontWeight={750}>{groupName(a)} · {classroomName(a)}</Typography>
                <Typography variant="body2" color="text.secondary">{formatActivityDate(a.date)} · {slot?`${dayShort[slot.weekday]} · ${slotRange(slot)}`:'Sesión'} · {a.task_left}</Typography>
              </Box>
              <Stack direction="row" spacing={1} alignItems="center">
                <Chip size="small" color={a.substitute_teacher_id?'success':'warning'} label={a.substitute_teacher_id?'Cubierta':'Pendiente'}/>
                <Tooltip title={editable?'Editar tarea o aula':'Solo se pueden editar ausencias de hoy en adelante'}>
                  <span><IconButton size="small" color="primary" disabled={!editable} onClick={()=>openEdit(a)}><EditRounded fontSize="small"/></IconButton></span>
                </Tooltip>
                {!sessionStarted(a.date,slot)&&<Tooltip title="Anular ausencia"><IconButton size="small" color="error" onClick={()=>setCancelTarget(a)}><CancelRounded fontSize="small"/></IconButton></Tooltip>}
              </Stack>
            </Stack>
          })}</Stack>}
      </Paper>
    </Box>}

    <Dialog open={!!editTarget} onClose={closeEdit} fullWidth maxWidth="sm">
      <DialogTitle>Editar ausencia</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{mt:.5}}>
          <DialogContentText>Solo puedes corregir el aula y la tarea. Si te equivocaste en la fecha, la sesión o el grupo, anula esta ausencia y comunica una nueva.</DialogContentText>
          <TextField fullWidth required label="Aula" value={editForm.classroom} onChange={e=>setEditForm(v=>({...v,classroom:e.target.value}))}/>
          <Box>
            <TextField fullWidth required label="Tarea o instrucciones" multiline minRows={3} value={editForm.task_left} onChange={e=>setEditForm(v=>({...v,task_left:e.target.value}))}/>
            <FormHelperText>Consejo: si la tarea es muy larga o puede cambiar, pega aquí un enlace a un documento compartido. Así podrás modificarlo en cualquier momento.</FormHelperText>
          </Box>
          {editTarget?.substitute_teacher_id&&<Alert severity="info">Ya hay un sustituto/a asignado/a para esta sesión; se le enviará un correo avisando del cambio.</Alert>}
          {editError&&<Alert severity="error">{editError}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={closeEdit} disabled={editSaving}>Cancelar</Button>
        <Button variant="contained" onClick={saveEdit} disabled={editSaving} startIcon={editSaving?<CircularProgress size={16} color="inherit"/>:undefined}>Guardar cambios</Button>
      </DialogActions>
    </Dialog>
    <Snackbar open={snackbarOpen} autoHideDuration={4000} onClose={()=>setSnackbarOpen(false)} message="Ausencia actualizada correctamente."/>
    <CancelAbsenceDialog absence={cancelTarget} summary={cancelTarget?`${formatActivityDate(cancelTarget.date)} · ${groupName(cancelTarget)} · ${classroomName(cancelTarget)}`:''} onClose={()=>setCancelTarget(null)} onCancelled={async()=>{setCancelTarget(null);await refreshMine()}}/>
  </Stack>
}

