import {useEffect,useState} from 'react';
import {Alert,Box,Divider,Stack,Typography} from '@mui/material';
import type {SyncPendingEntry} from '../types/index';
import {api} from '../services/api';
import {ResolveDuties} from './ResolveDuties';

const CAUSE:Record<string,string>={
  COMMITMENT_REQUIRES_ADMIN:'La persona ausente tiene una guardia registrada en esa sesión',
  MAPPING:'La respuesta no coincide con los datos de la aplicación',
  IDEMPOTENCY_KEY_REUSED:'Esta respuesta ya se importó con otros datos',
  NOT_TRIED:'Todavía no se ha intentado importar',
  NO_ANSWER:'La aplicación tardó demasiado en responder; se vuelve a intentar en la próxima sincronización',
  UNEXPECTED:'Error inesperado: consulta el registro del servicio de sincronización',
};

// Answers of the form that were not imported. Each sync tries them again.
export function SyncPending({version}:{version:number}){
  const [rows,setRows]=useState<SyncPendingEntry[]>([]);
  const [error,setError]=useState('');
  const [resolved,setResolved]=useState<string[]>([]);
  useEffect(()=>{setResolved([]);api('/admin/sync-pending').then((x:SyncPendingEntry[])=>{setRows(x);setError('')}).catch((e:any)=>setError(e.message))},[version]);
  if(error) return <Typography variant="body2" color="text.secondary" sx={{mt:2}}>Respuestas pendientes de revisión: {error}</Typography>;
  if(rows.length===0) return null;
  return <Box sx={{mt:2}}>
    <Typography fontWeight={750}>Respuestas pendientes de revisión ({rows.length})</Typography>
    <Typography variant="body2" color="text.secondary">Se vuelven a intentar en cada sincronización.</Typography>
    <Stack divider={<Divider flexItem/>} sx={{mt:1}}>{rows.map(row=><Box key={row.response_id} sx={{py:1.25}}>
      <Typography variant="body2" fontWeight={700}>{[row.username||'Sin usuario',row.date?.split(' ')[0],row.period,row.class_group].filter(Boolean).join(' · ')}</Typography>
      <Typography variant="body2" color="text.secondary">{CAUSE[row.code]||row.detail||`La aplicación la rechazó (${row.code})`}{row.code==='MAPPING'&&row.detail?`: ${row.detail}`:''}</Typography>
      {row.assignment_ids.length>0&&(resolved.includes(row.response_id)
        ?<Alert severity="success" sx={{mt:1}}>Corregido. Se importará en la próxima sincronización.</Alert>
        :<ResolveDuties assignmentIds={row.assignment_ids} onResolved={()=>setResolved(ids=>[...ids,row.response_id])}/>)}
    </Box>)}</Stack>
  </Box>;
}
