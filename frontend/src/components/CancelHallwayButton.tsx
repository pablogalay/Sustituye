import {useState} from 'react';
import {Alert,Button,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle} from '@mui/material';
import {api} from '../services/api';
import {formatActivityDate} from '../utils/dates';
import {ResolveDuties} from './ResolveDuties';

// Cancels the posts a day already has, for good: needed before marking it as without class.
export function CancelHallwayButton({day,onCancelled}:{day:string;onCancelled:()=>void}){
  const [open,setOpen]=useState(false),[saving,setSaving]=useState(false),[error,setError]=useState(''),[blockedBy,setBlockedBy]=useState<number[]>([]);
  const start=()=>{setError('');setBlockedBy([]);setOpen(true)};
  const confirm=async()=>{try{setSaving(true);setError('');setBlockedBy([]);await api('/hallway-duties?day='+day,{method:'DELETE'});setOpen(false);onCancelled()}catch(e:any){setError(e.message);setBlockedBy(e.body?.assignment_ids??[])}finally{setSaving(false)}};
  return <>
    <Button size="small" color="error" variant="outlined" onClick={start}>Anular los pasillos del día</Button>
    <Dialog open={open} onClose={()=>!saving&&setOpen(false)} fullWidth maxWidth="xs">
      <DialogTitle>Anular los pasillos del día</DialogTitle>
      <DialogContent>
        <DialogContentText>Se anulan todas las guardias de pasillo del {formatActivityDate(day)} y dejan de contar en la carga del profesorado.</DialogContentText>
        <DialogContentText sx={{mt:1.5}}>No se puede deshacer: estos puestos no se recuperan. Si es un día sin clase, márcalo después en «Días sin clase» para que no se generen otros.</DialogContentText>
        {error&&<Alert severity="error" sx={{mt:2}}>{error}</Alert>}
        {blockedBy.length>0&&<ResolveDuties assignmentIds={blockedBy} onResolved={confirm}/>}
      </DialogContent>
      <DialogActions>
        <Button onClick={()=>setOpen(false)} disabled={saving}>Volver</Button>
        <Button color="error" variant="contained" onClick={confirm} disabled={saving} startIcon={saving?<CircularProgress size={16} color="inherit"/>:undefined}>Anular pasillos</Button>
      </DialogActions>
    </Dialog>
  </>;
}
