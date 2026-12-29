import {useEffect,useState} from 'react';
import {Alert,Button,CircularProgress,MenuItem,Stack,TextField,Typography} from '@mui/material';
import type {Assignment} from '../types/index';
import {api} from '../services/api';

const list=(assignments:Assignment[])=>assignments.length===1?'una guardia':`${assignments.length} guardias`;

// Duties that a change cannot undo by itself, so an administrator corrects them first: those of
// an ended session are annulled, and those imported from before the history are released (7.2).
export function ResolveDuties({assignmentIds,onResolved}:{assignmentIds:number[];onResolved:()=>void}){
  const [duties,setDuties]=useState<Assignment[]>();
  const [kind,setKind]=useState<'NOT_PERFORMED'|'RECORD_ERROR'>('NOT_PERFORMED');
  const [reason,setReason]=useState('');
  const [adjustment,setAdjustment]=useState('');
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  const key=assignmentIds.join(',');
  useEffect(()=>{
    let current=true;  // a late answer must not show other duties
    setDuties(undefined);setError('');
    api('/assignments?'+assignmentIds.map(id=>`ids=${id}`).join('&')).then((rows:Assignment[])=>{if(current)setDuties(rows)}).catch((e:any)=>{if(current)setError(e.message)});
    return ()=>{current=false};
  },[key]);
  if(!duties) return error?<Alert severity="error" sx={{mt:1}}>{error}</Alert>:<CircularProgress size={20} sx={{mt:1}}/>;
  const annulled=duties.filter(d=>d.resolution==='ANNUL'),released=duties.filter(d=>d.resolution==='RELEASE');
  const adjustable=[...annulled,...released].filter(d=>d.adjustable);
  const amount=Number(adjustment.replace(',','.')),amountOk=!adjustment.trim()||(Number.isFinite(amount)&&amount!==0);
  const resolve=async()=>{
    try{
      setSaving(true);setError('');
      // Repeating one that was already corrected changes nothing, so a retry is safe.
      for(const d of [...annulled,...released]) await api(`/assignments/${d.id}/${d.resolution==='ANNUL'?'annul':'release'}`,{method:'POST',body:JSON.stringify({
        ...(d.resolution==='ANNUL'?{annulled_reason:kind}:{}),reason,...(d.adjustable&&adjustment.trim()?{load_adjustment:amount}:{})})});
      onResolved();
    }catch(e:any){setError(e.message)}finally{setSaving(false)}
  };
  if(annulled.length+released.length===0) return <Alert severity="info" sx={{mt:1}} action={<Button color="inherit" size="small" onClick={onResolved}>Continuar</Button>}>Ya no hay ninguna guardia que corregir.</Alert>;
  return <Stack spacing={1.25} sx={{mt:1}}>
    {annulled.length>0&&<Typography variant="body2">Tiene {list(annulled)} de una sesión ya terminada. Si no la hizo, corrígelo aquí: dejará de figurar como suya y se le avisará por correo.</Typography>}
    {released.length>0&&<Typography variant="body2">Tiene {list(released)} del historial importado en una sesión que no ha terminado. Al liberarla, lo que cubría queda sin asignar.</Typography>}
    <Stack direction={{xs:'column',sm:'row'}} spacing={1}>
      {annulled.length>0&&<TextField select size="small" label="Qué ocurrió" value={kind} onChange={e=>setKind(e.target.value as typeof kind)} sx={{minWidth:200}}><MenuItem value="NOT_PERFORMED">No hizo la guardia</MenuItem><MenuItem value="RECORD_ERROR">Error de registro</MenuItem></TextField>}
      <TextField size="small" fullWidth required label="Motivo" value={reason} onChange={e=>setReason(e.target.value)} inputProps={{maxLength:500}}/>
      <Button variant="outlined" onClick={resolve} disabled={saving||!reason.trim()||!amountOk} startIcon={saving?<CircularProgress size={16} color="inherit"/>:undefined}>{annulled.length>0?'Corregir':'Liberar'}</Button>
    </Stack>
    {adjustable.length===1&&<TextField size="small" label="Ajuste de carga (opcional)" value={adjustment} onChange={e=>setAdjustment(e.target.value)} error={!amountOk} inputProps={{inputMode:'decimal'}} helperText="Las sustituciones importadas no descuentan carga al corregirlas. Para restar una guardia escribe, por ejemplo, -1."/>}
    {error&&<Alert severity="error">{error}</Alert>}
  </Stack>;
}
