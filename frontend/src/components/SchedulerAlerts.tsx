import {useEffect,useState} from 'react';
import {Alert,Stack} from '@mui/material';
import type {SchedulerRun} from '../types/index';
import {api} from '../services/api';
import {formatActivityDate,formatInstant} from '../utils/dates';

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

// Scheduled jobs that need someone to look at them (D-20). Nothing is shown when all went well.
export function SchedulerAlerts(){
  const [runs,setRuns]=useState<SchedulerRun[]>([]);
  const [error,setError]=useState('');
  useEffect(()=>{api('/admin/scheduler-runs').then(setRuns).catch((e:any)=>setError(e.message))},[]);
  if(error) return <Alert severity="warning">No se ha podido comprobar el estado de las tareas programadas: {error}</Alert>;
  const seen=new Set<string>();
  const alerts=runs.flatMap(run=>run.attention.map(code=>({run,code,key:`${run.job}-${run.run_date}-${code}`}))).filter(({key})=>!seen.has(key)&&seen.add(key));
  if(alerts.length===0) return null;
  return <Stack spacing={1}>{alerts.map(({run,code,key})=><Alert key={key} severity={code==='FAILED'?'error':'warning'}>{message(run,code)}</Alert>)}</Stack>;
}
