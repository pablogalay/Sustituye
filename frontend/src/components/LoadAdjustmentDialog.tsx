import {useEffect,useRef,useState} from 'react';
import {Alert,Button,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle,MenuItem,Stack,TextField} from '@mui/material';
import type {Slot} from '../types/index';
import {api,newSubmissionKey} from '../services/api';
import {dayShort,slotRange} from '../utils/dates';

// Adds load to a teacher or takes it. It stays in the history: the opposite one undoes it.
export function LoadAdjustmentDialog({teacher,slots,onClose,onSaved}:{teacher:{id:number;name:string}|null;slots:Slot[];onClose:()=>void;onSaved:()=>void}){
  const [where,setWhere]=useState('HALLWAY');
  const [amount,setAmount]=useState('');
  const [reason,setReason]=useState('');
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  const submissionKey=useRef('');
  useEffect(()=>{submissionKey.current=newSubmissionKey();setWhere('HALLWAY');setAmount('');setReason('');setError('')},[teacher?.id]);
  const edit=(set:(value:string)=>void)=>(e:{target:{value:string}})=>{submissionKey.current=newSubmissionKey();set(e.target.value)};
  const value=Number(amount.replace(',','.')),ready=!!amount.trim()&&Number.isFinite(value)&&value!==0&&!!reason.trim();
  const save=async()=>{
    if(!teacher)return;
    try{
      setSaving(true);setError('');
      await api('/load-adjustments',{method:'POST',headers:{'Idempotency-Key':submissionKey.current},body:JSON.stringify({
        teacher_id:teacher.id,amount:value,reason,...(where==='HALLWAY'?{activity_type:'HALLWAY'}:{activity_type:'SUBSTITUTION',timeslot_id:Number(where)})})});
      onSaved();
    }catch(e:any){setError(e.message)}finally{setSaving(false)}
  };
  return <Dialog open={!!teacher} onClose={()=>!saving&&onClose()} fullWidth maxWidth="xs">
    <DialogTitle>Ajustar carga</DialogTitle>
    <DialogContent>
      <DialogContentText>{teacher?.name}. El ajuste queda registrado con su motivo y no se borra: para deshacerlo, haz el contrario.</DialogContentText>
      <Stack spacing={2} sx={{mt:2}}>
        <TextField select label="Tipo de guardia" value={where} onChange={edit(setWhere)}>
          <MenuItem value="HALLWAY">Pasillo</MenuItem>
          {slots.map(s=><MenuItem key={s.id} value={String(s.id)}>Sustitución · {dayShort[s.weekday]} · {slotRange(s)}</MenuItem>)}
        </TextField>
        <TextField required label="Carga que se suma o se resta" value={amount} onChange={edit(setAmount)} inputProps={{inputMode:'decimal'}} helperText="Por ejemplo, 1 o -1,5."/>
        <TextField required label="Motivo" value={reason} onChange={edit(setReason)} inputProps={{maxLength:500}}/>
        {error&&<Alert severity="error">{error}</Alert>}
      </Stack>
    </DialogContent>
    <DialogActions>
      <Button onClick={onClose} disabled={saving}>Cancelar</Button>
      <Button variant="contained" onClick={save} disabled={saving||!ready} startIcon={saving?<CircularProgress size={16} color="inherit"/>:undefined}>Guardar ajuste</Button>
    </DialogActions>
  </Dialog>;
}
