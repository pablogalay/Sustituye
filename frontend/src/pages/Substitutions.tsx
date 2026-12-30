import {useEffect,useMemo,useState} from 'react';
import {CheckCircleRounded,EditRounded,PersonAddAlt1Rounded} from '@mui/icons-material';
import {Alert,Autocomplete,Box,Button,Chip,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle,Divider,IconButton,Paper,Snackbar,Stack,TextField,Tooltip,Typography} from '@mui/material';
import type {Teacher,Group,Classroom,Slot,Absence,TeacherStatusEntry} from '../types/index';
import {STATUS_LABEL,STATUS_COLOR,STATUS_GROUP,STATUS_PRIORITY} from '../constants';
import {api} from '../services/api';
import {dayShort,slotRange,todayIso,formatActivityDate,sessionEnded} from '../utils/dates';
import {AdminEditAbsenceDialog} from '../components/AdminEditAbsenceDialog';
import {CancelAbsenceDialog} from '../components/CancelAbsenceDialog';
import {CorrectionReason} from '../components/CorrectionReason';
import {ResolveDuties} from '../components/ResolveDuties';
import {Empty} from '../components/Feedback';

export function Substitutions({admin,teachers,slots,groups,classrooms,currentTeacherId}:{admin:boolean;teachers:Teacher[];slots:Slot[];groups:Group[];classrooms:Classroom[];currentTeacherId?:number}){
  const [rows,setRows]=useState<Absence[]>([]);
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');
  const [assignTarget,setAssignTarget]=useState<Absence|null>(null);
  const [teacherStatuses,setTeacherStatuses]=useState<TeacherStatusEntry[]>([]);
  const [selectedSubstitute,setSelectedSubstitute]=useState<TeacherStatusEntry|null>(null);
  const [assignReason,setAssignReason]=useState('');
  const [reasonDemanded,setReasonDemanded]=useState(false);
  const [assignBlock,setAssignBlock]=useState<{message:string;ids:number[]}|null>(null);
  const [assigning,setAssigning]=useState(false);
  const [cancelTarget,setCancelTarget]=useState<Absence|null>(null);
  const [assignedSnackbar,setAssignedSnackbar]=useState(false);
  const [editTarget,setEditTarget]=useState<Absence|null>(null);
  const [editedSnackbar,setEditedSnackbar]=useState(false);
  useEffect(()=>{api('/absences?date_from='+todayIso()).then(setRows)},[]);
  useEffect(()=>{if(assignTarget)api(`/sessions/${assignTarget.date}/${assignTarget.timeslot_id}/teachers-status`).then(setTeacherStatuses);else setTeacherStatuses([])},[assignTarget]);
  const refreshRows=async()=>setRows(await api('/absences?date_from='+todayIso()));
  const visible=admin?rows:rows.filter(r=>r.substitute_teacher_id===currentTeacherId);
  const teacherName=(id?:number|null)=>teachers.find(t=>t.id===id)?.first_name+' '+teachers.find(t=>t.id===id)?.last_name||'Profesor/a';
  const groupName=(a:Absence)=>a.class_group_name||groups.find(x=>x.id===a.class_group_id)?.name||'Grupo';
  const classroomName=(a:Absence)=>a.classroom_name||classrooms.find(x=>x.id===a.classroom_id)?.name||'Aula';
  const slotOf=(a:Absence)=>slots.find(s=>s.id===a.timeslot_id);
  const summary=(a:Absence)=>{const slot=slotOf(a);return `${teacherName(a.absent_teacher_id)} · ${formatActivityDate(a.date)} · ${slot?`${dayShort[slot.weekday]} · ${slotRange(slot)}`:'Sesión'} · ${groupName(a)}`};
  const openAssign=(a:Absence)=>{setAssignTarget(a);setSelectedSubstitute(null);setAssignReason('');setReasonDemanded(false);setAssignBlock(null)};
  const closeAssign=()=>{if(!assigning){setAssignTarget(null);setSelectedSubstitute(null)}};
  const confirmAssign=async()=>{
    if(!assignTarget||!selectedSubstitute)return;
    try{
      setAssigning(true);setError('');setAssignBlock(null);
      await api(`/absences/${assignTarget.id}/force-assign`,{method:'PATCH',body:JSON.stringify({substitute_id:selectedSubstitute.id,reason:assignEnded?assignReason:null})});
      await refreshRows();
      setAssignedSnackbar(true);
      setAssignTarget(null);setSelectedSubstitute(null);
    }catch(e:any){if(e.body?.code==='reason_required')setReasonDemanded(true);else if(e.body?.assignment_ids)setAssignBlock({message:e.message,ids:e.body.assignment_ids});else setError(e.message)}finally{setAssigning(false)}
  };
  const targetSlot=assignTarget&&slotOf(assignTarget);
  const assignEnded=reasonDemanded||(!!assignTarget&&!!targetSlot&&sessionEnded(assignTarget.date,targetSlot));
  const sortedStatuses=useMemo(()=>[...teacherStatuses].sort((a,b)=>STATUS_PRIORITY[a.status]-STATUS_PRIORITY[b.status]||a.last_name.localeCompare(b.last_name)),[teacherStatuses]);
  const forcingAssignment=!!selectedSubstitute&&selectedSubstitute.status!=='GUARD'&&selectedSubstitute.status!=='SUPPORT';
  return <Paper sx={{borderRadius:3,overflow:'hidden'}}><Box sx={{p:2.5,borderBottom:'1px solid #eceef4'}}><Typography variant="h6">Sustituciones asignadas</Typography><Typography variant="body2" color="text.secondary">{admin?'Todas las coberturas registradas en el centro.':'Tus sustituciones pendientes y realizadas.'}</Typography></Box>{(notice||error)&&<Box sx={{p:2.5}}><Alert severity={error?'error':'success'} onClose={()=>{setError('');setNotice('')}}>{error||notice}</Alert></Box>}{visible.length===0?<Empty icon={<CheckCircleRounded/>} text={admin?'Aún no hay sustituciones asignadas.':'No tienes sustituciones asignadas.'}/>:<Stack divider={<Divider flexItem/>}>{visible.map(a=>{const slot=slots.find(s=>s.id===a.timeslot_id);const substitute=teacherName(a.substitute_teacher_id);const absent=admin?teacherName(a.absent_teacher_id):'';return <Box key={a.id} sx={{p:{xs:2,sm:2.5}}}><Stack direction={{xs:'column',md:'row'}} spacing={1.5} alignItems={{md:'center'}} justifyContent="space-between"><Box sx={{flex:1}}><Stack direction="row" spacing={1} sx={{mb:1}}><Chip size="small" color={a.substitute_teacher_id===currentTeacherId&&!admin?'success':'primary'} label={slot?`${dayShort[slot.weekday]} · ${slotRange(slot)}`:'Sesión'}/>{admin&&<Chip size="small" variant="outlined" label={`Sustituye: ${substitute}`}/>}</Stack><Typography fontWeight={750}>{groupName(a)} · {classroomName(a)}</Typography><Typography variant="body2" color="text.secondary">{formatActivityDate(a.date)} · {a.task_left}</Typography>{a.observations&&<Typography variant="caption" color="text.secondary">{a.observations}</Typography>}{admin&&<Typography variant="caption" color="text.secondary" sx={{display:'block',mt:.5}}>Ausencia de {absent}</Typography>}</Box><Stack direction="row" spacing={1} alignItems="center"><Chip size="small" color={a.substitute_teacher_id?'success':'warning'} label={a.substitute_teacher_id?'Asignada':'Pendiente'}/>{admin&&!a.substitute_teacher_id&&<Tooltip title="Asignar sustituto/a manualmente"><IconButton size="small" color="primary" onClick={()=>openAssign(a)}><PersonAddAlt1Rounded fontSize="small"/></IconButton></Tooltip>}{admin&&<Tooltip title="Editar ausencia (fecha, sesión, grupo, aula, tarea y sustituto/a)"><IconButton size="small" color="primary" onClick={()=>setEditTarget(a)}><EditRounded fontSize="small"/></IconButton></Tooltip>}{admin&&!sessionEnded(a.date,slot)&&<Button size="small" color="error" variant="outlined" onClick={()=>{setError('');setNotice('');setCancelTarget(a)}}>Anular</Button>}</Stack></Stack></Box>})}</Stack>}
    <Dialog open={!!assignTarget} onClose={closeAssign} fullWidth maxWidth="sm">
      <DialogTitle>Asignar sustituto/a manualmente</DialogTitle>
      <DialogContent>
        {assignTarget&&<Stack spacing={2} sx={{mt:.5}}>
          <DialogContentText>
            {formatActivityDate(assignTarget.date)} · {targetSlot?`${dayShort[targetSlot.weekday]} · ${slotRange(targetSlot)}`:'Sesión'} · {groupName(assignTarget)} · {classroomName(assignTarget)}
          </DialogContentText>
          <Autocomplete
            options={sortedStatuses}
            groupBy={o=>STATUS_GROUP(o.status)}
            getOptionLabel={o=>`${o.first_name} ${o.last_name}`}
            getOptionDisabled={o=>o.status==='ABSENT'}
            isOptionEqualToValue={(o,v)=>o.id===v.id}
            value={selectedSubstitute}
            onChange={(_,value)=>{setSelectedSubstitute(value);setAssignBlock(null)}}
            noOptionsText="No hay profesorado activo disponible"
            renderOption={(props,option)=>{
              const {key,...rest}=props as any;
              return <li key={key} {...rest}>
                <Stack direction="row" spacing={1} alignItems="center" justifyContent="space-between" sx={{width:'100%'}}>
                  <span>{option.first_name} {option.last_name}</span>
                  <Chip size="small" color={STATUS_COLOR[option.status]} label={STATUS_LABEL[option.status]}/>
                </Stack>
              </li>;
            }}
            renderInput={params=><TextField {...params} label="Profesor/a sustituto/a" placeholder="Busca por nombre"/>}
          />
          {forcingAssignment&&<Alert severity="warning">Estás asignando a un profesor que no tiene guardia o ya está ocupado en esta franja. ¿Deseas forzar la asignación?</Alert>}
          {assignEnded&&<CorrectionReason value={assignReason} onChange={setAssignReason}/>}
          {assignBlock&&<><Alert severity="error">{assignBlock.message}</Alert><ResolveDuties assignmentIds={assignBlock.ids} onResolved={()=>{setAssignBlock(null);confirmAssign()}}/></>}
        </Stack>}
      </DialogContent>
      <DialogActions>
        <Button onClick={closeAssign} disabled={assigning}>Cancelar</Button>
        <Button variant="contained" color={forcingAssignment?'warning':'primary'} onClick={confirmAssign} disabled={!selectedSubstitute||assigning||(assignEnded&&!assignReason.trim())} startIcon={assigning?<CircularProgress size={16} color="inherit"/>:undefined}>{forcingAssignment?'Forzar asignación':'Asignar'}</Button>
      </DialogActions>
    </Dialog>
    <Snackbar open={assignedSnackbar} autoHideDuration={4000} onClose={()=>setAssignedSnackbar(false)} message="Sustitución asignada correctamente."/>
    <CancelAbsenceDialog admin={admin} absence={cancelTarget} summary={cancelTarget?summary(cancelTarget):''} onClose={()=>setCancelTarget(null)} onCancelled={async()=>{setCancelTarget(null);await refreshRows();setNotice('Ausencia anulada correctamente.')}}/>
    <AdminEditAbsenceDialog
      absence={editTarget}
      teachers={teachers}
      slots={slots}
      groups={groups}
      classrooms={classrooms}
      onClose={()=>setEditTarget(null)}
      onSaved={async()=>{setEditTarget(null);await refreshRows();setEditedSnackbar(true)}}
    />
    <Snackbar open={editedSnackbar} autoHideDuration={4000} onClose={()=>setEditedSnackbar(false)} message="Ausencia actualizada correctamente."/>
  </Paper>
}
