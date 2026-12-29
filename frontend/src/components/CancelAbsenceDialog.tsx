import {useEffect,useState} from 'react';
import {Alert,Button,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle} from '@mui/material';
import type {Absence} from '../types/index';
import {api} from '../services/api';
import {ResolveDuties} from './ResolveDuties';

// DELETE cancels: the absence stays in the history as cancelled and cannot be reactivated (D-04).
export function CancelAbsenceDialog({absence,admin,summary,onClose,onCancelled}:{absence:Absence|null;admin:boolean;summary:string;onClose:()=>void;onCancelled:()=>void}){
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  const [blockedBy,setBlockedBy]=useState<number[]>([]);
  useEffect(()=>{setError('');setBlockedBy([])},[absence?.id]);
  const confirm=async()=>{
    if(!absence)return;
    try{setSaving(true);setError('');setBlockedBy([]);await api('/absences/'+absence.id,{method:'DELETE'});onCancelled()}catch(e:any){setError(e.message);if(admin&&e.body?.assignment_ids)setBlockedBy(e.body.assignment_ids)}finally{setSaving(false)}
  };
  return <Dialog open={!!absence} onClose={()=>!saving&&onClose()} fullWidth maxWidth="xs">
    <DialogTitle>Anular ausencia</DialogTitle>
    <DialogContent>
      <DialogContentText>{summary}</DialogContentText>
      <DialogContentText sx={{mt:1.5}}>{absence?.substitute_teacher_id?'Se avisará por correo a quien iba a cubrirla. ':''}No se puede deshacer: si hace falta de nuevo, habrá que registrar otra.</DialogContentText>
      {error&&<Alert severity="error" sx={{mt:2}}>{error}</Alert>}
      {blockedBy.length>0&&<ResolveDuties assignmentIds={blockedBy} onResolved={()=>{setBlockedBy([]);confirm()}}/>}
    </DialogContent>
    <DialogActions>
      <Button onClick={onClose} disabled={saving}>Volver</Button>
      <Button color="error" variant="contained" onClick={confirm} disabled={saving} startIcon={saving?<CircularProgress size={16} color="inherit"/>:undefined}>Anular ausencia</Button>
    </DialogActions>
  </Dialog>;
}
