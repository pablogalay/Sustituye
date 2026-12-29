import {useEffect,useState} from 'react';
import {Alert,Button,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle,Divider,Stack,Typography} from '@mui/material';
import type {Absence,Assignment} from '../types/index';
import {api} from '../services/api';
import {ResolveDuties} from './ResolveDuties';

const EVIDENCE:Record<string,string>={
  ADMIN_CONFIRMED:'Confirmada por la administración.',
  SESSION_ENDED:'Asignada hasta el final de la sesión. Nadie ha confirmado que se hiciera, y no es obligatorio.',
  LEGACY_RECORD:'Importada del registro anterior y sin verificar.',
};

// What is known of a duty of an ended session: confirm that it was done, or correct it.
export function DutyDialog({absence,summary,onClose,onChanged}:{absence:Absence|null;summary:string;onClose:()=>void;onChanged:()=>void}){
  const [duty,setDuty]=useState<Assignment|null>();
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  useEffect(()=>{
    setDuty(undefined);setError('');
    if(!absence) return;
    let current=true;  // a late answer must not show the duty of another absence
    api(`/assignments?absence_id=${absence.id}`).then((rows:Assignment[])=>{if(current)setDuty(rows.find(x=>x.status==='ASSIGNED'||x.status==='COMPLETED')??null)}).catch((e:any)=>{if(current)setError(e.message)});
    return ()=>{current=false};
  },[absence?.id]);
  const confirm=async()=>{
    if(!duty)return;
    try{setSaving(true);setError('');setDuty(await api(`/assignments/${duty.id}/confirm`,{method:'POST'}))}catch(e:any){setError(e.message)}finally{setSaving(false)}
  };
  const confirmed=duty?.completion_evidence==='ADMIN_CONFIRMED';
  return <Dialog open={!!absence} onClose={()=>!saving&&onClose()} fullWidth maxWidth="sm">
    <DialogTitle>Guardia realizada</DialogTitle>
    <DialogContent>
      <DialogContentText>{summary}</DialogContentText>
      {error&&<Alert severity="error" sx={{mt:2}}>{error}</Alert>}
      {duty===undefined&&!error&&<CircularProgress size={20} sx={{mt:2}}/>}
      {duty===null&&<Alert severity="info" sx={{mt:2}}>Esta ausencia ya no tiene ninguna guardia vigente.</Alert>}
      {duty&&<Stack spacing={2} sx={{mt:2}}>
        <Alert severity={confirmed?'success':'info'} action={confirmed?undefined:<Button color="inherit" size="small" onClick={confirm} disabled={saving}>Confirmar que se hizo</Button>}>
          {EVIDENCE[duty.completion_evidence||'']||'La sesión ha terminado y todavía no se ha cerrado. Se cierra sola.'}
        </Alert>
        <Divider/>
        <Typography fontWeight={750}>¿No se hizo?</Typography>
        <ResolveDuties assignmentIds={[duty.id]} onResolved={onChanged}/>
      </Stack>}
    </DialogContent>
    <DialogActions><Button onClick={onClose} disabled={saving}>Cerrar</Button></DialogActions>
  </Dialog>;
}
