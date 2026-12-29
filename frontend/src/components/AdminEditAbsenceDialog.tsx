import {useEffect,useMemo,useState} from 'react';
import {Alert,Autocomplete,Box,Button,Chip,CircularProgress,Dialog,DialogActions,DialogContent,DialogTitle,FormControl,InputLabel,MenuItem,Select,Stack,TextField} from '@mui/material';
import {DatePicker} from '@mui/x-date-pickers/DatePicker';
import {LocalizationProvider} from '@mui/x-date-pickers/LocalizationProvider';
import {AdapterDayjs} from '@mui/x-date-pickers/AdapterDayjs';
import dayjs from 'dayjs';
import type {Dayjs} from 'dayjs';
import type {Teacher,Group,Classroom,Slot,Absence,Assignment,TeacherStatusEntry} from '../types/index';
import {STATUS_LABEL,STATUS_COLOR,STATUS_GROUP,STATUS_PRIORITY} from '../constants';
import {api} from '../services/api';
import {slotRange,WEEKDAY_BY_DAY_INDEX,isWeekend,sessionEnded} from '../utils/dates';
import {CorrectionReason} from './CorrectionReason';
import {ResolveDuties} from './ResolveDuties';

export function AdminEditAbsenceDialog({absence,teachers,slots,groups,classrooms,onClose,onSaved}:{absence:Absence|null;teachers:Teacher[];slots:Slot[];groups:Group[];classrooms:Classroom[];onClose:()=>void;onSaved:()=>void}){
  const [form,setForm]=useState<{date:string;period:number|'';class_group:string;classroom:string;task_left:string;observations:string}|null>(null);
  const [selectedSubstitute,setSelectedSubstitute]=useState<TeacherStatusEntry|null>(null);
  const [teacherStatuses,setTeacherStatuses]=useState<TeacherStatusEntry[]>([]);
  const [reason,setReason]=useState('');
  const [blockedBy,setBlockedBy]=useState<number[]>([]);
  const [reasonDemanded,setReasonDemanded]=useState(false);
  const [imported,setImported]=useState(false);
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');

  // Re-seeded every time a different absence is opened for editing — but never again
  // while the same dialog stays open, so it doesn't clobber the admin's own edits.
  useEffect(()=>{
    if(!absence){setForm(null);setSelectedSubstitute(null);setError('');return}
    const slot=slots.find(s=>s.id===absence.timeslot_id);
    setForm({
      date:absence.date,period:slot?.period_number??'',
      class_group:absence.class_group_name||groups.find(g=>g.id===absence.class_group_id)?.name||'',
      classroom:absence.classroom_name||classrooms.find(c=>c.id===absence.classroom_id)?.name||'',
      task_left:absence.task_left,observations:absence.observations||'',
    });
    if(absence.substitute_teacher_id){
      const t=teachers.find(x=>x.id===absence.substitute_teacher_id);
      // Status is a placeholder until the teachers-status fetch below fills in the
      // real one for the (possibly edited) date/session; grouping/color settle then.
      setSelectedSubstitute(t?{id:t.id,first_name:t.first_name,last_name:t.last_name,status:'GUARD'}:null);
    } else {
      setSelectedSubstitute(null);
    }
    setError('');setReason('');setReasonDemanded(false);setBlockedBy([]);
  },[absence?.id]);

  // The load of a duty imported from before the history is not taken back when it changes (D-06).
  const replacing=!!absence?.substitute_teacher_id&&!!form&&((selectedSubstitute?.id??null)!==absence.substitute_teacher_id
    ||form.date!==absence.date||form.period!==slots.find(s=>s.id===absence.timeslot_id)?.period_number);
  useEffect(()=>{
    setImported(false);
    if(!absence||!replacing) return;
    let current=true;
    api(`/assignments?absence_id=${absence.id}`).then((rows:Assignment[])=>{if(current)setImported(rows.some(x=>x.resolution!==null&&x.adjustable))}).catch(()=>{});
    return ()=>{current=false};
  },[absence?.id,replacing]);

  const genericSessions=useMemo(()=>{const byPeriod=new Map<number,Slot>();slots.forEach(s=>{if(!byPeriod.has(s.period_number))byPeriod.set(s.period_number,s)});return [...byPeriod.values()].sort((a,b)=>a.period_number-b.period_number)},[slots]);
  const resolvedTimeslotId=useMemo(()=>{if(!form?.date||!form.period)return undefined;const weekday=WEEKDAY_BY_DAY_INDEX[dayjs(form.date).day()];return slots.find(s=>s.weekday===weekday&&s.period_number===form.period)?.id},[form?.date,form?.period,slots]);

  // Refetches whenever the form's OWN date/session changes (not just on open), so the
  // Autocomplete's recommendations always reflect what's being proposed, not the original.
  useEffect(()=>{
    if(form?.date&&resolvedTimeslotId) api(`/sessions/${form.date}/${resolvedTimeslotId}/teachers-status`).then(setTeacherStatuses);
    else setTeacherStatuses([]);
  },[form?.date,resolvedTimeslotId]);

  // Keeps an already-selected teacher's status badge accurate as the session changes,
  // without ever silently swapping who is selected.
  useEffect(()=>{
    setSelectedSubstitute(current=>{
      if(!current) return current;
      const fresh=teacherStatuses.find(t=>t.id===current.id);
      return fresh||current;
    });
  },[teacherStatuses]);

  if(!absence||!form) return null;

  const originalSubstituteId=absence.substitute_teacher_id??null;
  const newSubstituteId=selectedSubstitute?.id??null;
  const substituteChanged=newSubstituteId!==originalSubstituteId;
  const oldSubstituteName=(()=>{const t=originalSubstituteId&&teachers.find(x=>x.id===originalSubstituteId);return t?`${t.first_name} ${t.last_name}`:null})();
  const newSubstituteName=selectedSubstitute?`${selectedSubstitute.first_name} ${selectedSubstitute.last_name}`:'';
  const sortedStatuses=[...teacherStatuses].sort((a,b)=>STATUS_PRIORITY[a.status]-STATUS_PRIORITY[b.status]||a.last_name.localeCompare(b.last_name));

  // A new date or session cancels this absence and registers another one (D-03).
  const sessionChanged=form.date!==absence.date||(resolvedTimeslotId!==undefined&&resolvedTimeslotId!==absence.timeslot_id);
  const slotOf=(id?:number)=>slots.find(s=>s.id===id);
  const corrects=reasonDemanded||((sessionChanged||substituteChanged)&&sessionEnded(absence.date,slotOf(absence.timeslot_id)))
    ||(sessionChanged&&newSubstituteId!==null&&sessionEnded(form.date,slotOf(resolvedTimeslotId)));

  const save=async()=>{
    if(!resolvedTimeslotId){setError('La fecha elegida no tiene sesiones lectivas.');return}
    if(!form.class_group.trim()||!form.classroom.trim()||!form.task_left.trim()){setError('Grupo, aula y tarea son obligatorios.');return}
    if(corrects&&!reason.trim()){setError('Indica el motivo de la corrección.');return}
    try{
      setSaving(true);setError('');setBlockedBy([]);
      await api('/absences/'+absence.id,{method:'PUT',body:JSON.stringify({
        date:form.date,timeslot_id:resolvedTimeslotId,class_group:form.class_group,classroom:form.classroom,
        task_left:form.task_left,observations:form.observations||null,substitute_id:newSubstituteId,reason:corrects?reason:null,
      })});
      onSaved();
    }catch(e:any){setError(e.message);if(e.body?.code==='reason_required')setReasonDemanded(true);if(e.body?.assignment_ids)setBlockedBy(e.body.assignment_ids)}finally{setSaving(false)}
  };

  return <Dialog open={!!absence} onClose={()=>!saving&&onClose()} fullWidth maxWidth="sm">
    <DialogTitle>Editar ausencia (administrador)</DialogTitle>
    <DialogContent>
      <Stack spacing={2} sx={{mt:.5}}>
        <Box sx={{display:'grid',gridTemplateColumns:{xs:'1fr',sm:'1fr 1fr'},gap:2}}>
          <LocalizationProvider dateAdapter={AdapterDayjs}><DatePicker label="Fecha" value={dayjs(form.date)} onChange={(value:Dayjs|null)=>value&&setForm(f=>f&&({...f,date:value.format('YYYY-MM-DD')}))} shouldDisableDate={isWeekend} slotProps={{textField:{fullWidth:true}}}/></LocalizationProvider>
          <FormControl fullWidth><InputLabel>Sesión</InputLabel><Select label="Sesión" value={form.period} onChange={e=>setForm(f=>f&&({...f,period:e.target.value as number}))}>{genericSessions.map(s=><MenuItem key={s.period_number} value={s.period_number}>{s.period_number}ª sesión ({slotRange(s)})</MenuItem>)}</Select></FormControl>
        </Box>
        <Box sx={{display:'grid',gridTemplateColumns:{xs:'1fr',sm:'1fr 1fr'},gap:2}}>
          <TextField fullWidth required label="Grupo" value={form.class_group} onChange={e=>setForm(f=>f&&({...f,class_group:e.target.value}))}/>
          <TextField fullWidth required label="Aula" value={form.classroom} onChange={e=>setForm(f=>f&&({...f,classroom:e.target.value}))}/>
        </Box>
        <TextField fullWidth required label="Tarea o instrucciones" multiline minRows={3} value={form.task_left} onChange={e=>setForm(f=>f&&({...f,task_left:e.target.value}))}/>
        <TextField fullWidth label="Observaciones" multiline minRows={2} value={form.observations} onChange={e=>setForm(f=>f&&({...f,observations:e.target.value}))}/>
        <Autocomplete
          options={sortedStatuses}
          groupBy={o=>STATUS_GROUP(o.status)}
          getOptionLabel={o=>`${o.first_name} ${o.last_name}`}
          getOptionDisabled={o=>o.status==='ABSENT'}
          isOptionEqualToValue={(o,v)=>o.id===v.id}
          value={selectedSubstitute}
          onChange={(_,value)=>{setSelectedSubstitute(value);setBlockedBy([])}}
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
          renderInput={params=><TextField {...params} label="Profesor/a sustituto/a" placeholder="Déjalo en blanco para dejarla pendiente"/>}
        />
        {imported&&
          <Alert severity="warning">La sustitución de {oldSubstituteName} procede del historial importado y su carga no se descuenta sola. Si hay que restársela, usa «Ajustar carga» en Estadísticas.{newSubstituteId?` La guardia sí se sumará a ${newSubstituteName}.`:''}</Alert>}
        {substituteChanged&&!imported&&newSubstituteId&&
          <Alert severity="info">Se restará la guardia a {oldSubstituteName||'nadie (no había sustituto/a)'} y se sumará a {newSubstituteName}. Ambos recibirán un correo automático.</Alert>}
        {substituteChanged&&!imported&&!newSubstituteId&&originalSubstituteId&&
          <Alert severity="info">La ausencia quedará pendiente sin sustituto/a y se le devolverá (liberará) la guardia contabilizada a {oldSubstituteName}.</Alert>}
        {sessionChanged&&<Alert severity="info">La ausencia actual quedará anulada y se registrará otra con la fecha y la sesión nuevas.</Alert>}
        {corrects&&<CorrectionReason value={reason} onChange={setReason}/>}
        {error&&<Alert severity="error">{error}</Alert>}
        {blockedBy.length>0&&<ResolveDuties assignmentIds={blockedBy} onResolved={()=>{setBlockedBy([]);save()}}/>}
      </Stack>
    </DialogContent>
    <DialogActions>
      <Button onClick={onClose} disabled={saving}>Cancelar</Button>
      <Button variant="contained" onClick={save} disabled={saving} startIcon={saving?<CircularProgress size={16} color="inherit"/>:undefined}>Guardar cambios</Button>
    </DialogActions>
  </Dialog>;
}
