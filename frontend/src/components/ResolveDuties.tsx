import {useState} from 'react';
import {Alert,Button,CircularProgress,MenuItem,Stack,TextField,Typography} from '@mui/material';
import {api} from '../services/api';

// The teacher reported absent has duties recorded in a session that already ended. An
// administrator says they were not done (or were a mistake) and the absence can be registered.
export function ResolveDuties({assignmentIds,onResolved}:{assignmentIds:number[];onResolved:()=>void}){
  const [kind,setKind]=useState<'NOT_PERFORMED'|'RECORD_ERROR'>('NOT_PERFORMED');
  const [reason,setReason]=useState('');
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  const resolve=async()=>{
    try{
      setSaving(true);setError('');
      // Repeating one that was already corrected changes nothing, so a retry is safe.
      for(const id of assignmentIds) await api(`/assignments/${id}/annul`,{method:'POST',body:JSON.stringify({annulled_reason:kind,reason})});
      onResolved();
    }catch(e:any){setError(e.message)}finally{setSaving(false)}
  };
  return <Stack spacing={1.25} sx={{mt:1}}>
    <Typography variant="body2">{assignmentIds.length===1?'Tiene una guardia registrada en esa sesión.':`Tiene ${assignmentIds.length} guardias registradas en esa sesión.`} Si no la hizo, corrígelo aquí: dejará de contar en su carga y se le avisará por correo.</Typography>
    <Stack direction={{xs:'column',sm:'row'}} spacing={1}>
      <TextField select size="small" label="Qué ocurrió" value={kind} onChange={e=>setKind(e.target.value as typeof kind)} sx={{minWidth:200}}><MenuItem value="NOT_PERFORMED">No hizo la guardia</MenuItem><MenuItem value="RECORD_ERROR">Error de registro</MenuItem></TextField>
      <TextField size="small" fullWidth required label="Motivo" value={reason} onChange={e=>setReason(e.target.value)} inputProps={{maxLength:500}}/>
      <Button variant="outlined" onClick={resolve} disabled={saving||!reason.trim()} startIcon={saving?<CircularProgress size={16} color="inherit"/>:undefined}>Corregir</Button>
    </Stack>
    {error&&<Alert severity="error">{error}</Alert>}
  </Stack>;
}
