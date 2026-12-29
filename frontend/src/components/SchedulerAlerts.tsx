import {useEffect,useState} from 'react';
import {Alert,Button,Stack} from '@mui/material';
import type {SchedulerRun} from '../types/index';
import {api} from '../services/api';
import {formatActivityDate,formatInstant} from '../utils/dates';
import {ResolveDuties} from './ResolveDuties';

const JOB:Record<SchedulerRun['job'],string>={
  DAILY_GENERATION:'La generación diaria de pasillos',
  SESSION_CLOSE:'El cierre de las sesiones terminadas',
  DAILY_FINALIZE:'El cierre diario de sesiones',
  IDEMPOTENCY_CLEANUP:'La limpieza semanal de claves',
};
const message=(run:SchedulerRun,code:SchedulerRun['attention'][number])=>{
  const day=formatActivityDate(run.run_date);
  if(code==='SYNC_FAILED') return `Los pasillos del ${day} se generaron sin las ausencias de EducaMadrid, porque la sincronización falló. Vuelve a sincronizar: cada ausencia que entre recalcula su sesión.`;
  if(code==='BLOCKED') return `En los pasillos del ${day} hay ${run.detail.blocked_assignments?.length===1?'una guardia':`${run.detail.blocked_assignments?.length} guardias`} que solo puede corregir un administrador, y sus sesiones han quedado sin recalcular.`;
  return `${JOB[run.job]} falló (${formatInstant(run.started_at)}, ${run.detail.code||'sin código'}). El motivo está en el registro del servidor.`;
};

// Frees the teachers of the duties that stopped the generation, and staffs that day again.
function BlockedDuties({run}:{run:SchedulerRun}){
  const [open,setOpen]=useState(false),[done,setDone]=useState(false),[error,setError]=useState('');
  const generate=async()=>{try{setError('');await api('/hallway-duties/generate?day='+run.run_date,{method:'POST'});setDone(true)}catch(e:any){setError(e.message)}};
  if(done) return <Alert severity="success" sx={{mt:1}}>Corregido. Los pasillos de ese día se han vuelto a repartir.</Alert>;
  if(!open) return <Button size="small" color="inherit" onClick={()=>setOpen(true)}>Corregir</Button>;
  return <>{error&&<Alert severity="error" sx={{mt:1}}>{error}</Alert>}<ResolveDuties assignmentIds={run.detail.blocked_assignments!} onResolved={generate}/></>;
}

// Scheduled jobs that need someone to look at them (D-20). Nothing is shown when all went well.
export function SchedulerAlerts(){
  const [runs,setRuns]=useState<SchedulerRun[]>([]);
  const [error,setError]=useState('');
  useEffect(()=>{api('/admin/scheduler-runs').then(setRuns).catch((e:any)=>setError(e.message))},[]);
  if(error) return <Alert severity="warning">No se ha podido comprobar el estado de las tareas programadas: {error}</Alert>;
  const seen=new Set<string>();
  const alerts=runs.flatMap(run=>run.attention.map(code=>({run,code,key:`${run.job}-${run.run_date}-${code}`}))).filter(({key})=>!seen.has(key)&&seen.add(key));
  if(alerts.length===0) return null;
  return <Stack spacing={1}>{alerts.map(({run,code,key})=><Alert key={key} severity={code==='FAILED'?'error':'warning'}>{message(run,code)}{code==='BLOCKED'&&<BlockedDuties run={run}/>}</Alert>)}</Stack>;
}
