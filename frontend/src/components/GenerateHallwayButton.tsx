import {useState} from 'react';
import {Alert,Button,Stack} from '@mui/material';
import {MeetingRoomRounded} from '@mui/icons-material';
import {api} from '../services/api';
import {ResolveDuties} from './ResolveDuties';

// Explicit write that creates and staffs the corridor posts of a day. Reading a roster never
// does this, so an administrator triggers it when posts are still pending, or uncovered (refill).
export function GenerateHallwayButton({day,refill=false,onGenerated}:{day:string;refill?:boolean;onGenerated:()=>void}){
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[blockedBy,setBlockedBy]=useState<number[]>([]);
  const generate=async()=>{setBusy(true);setError('');setBlockedBy([]);try{await api('/hallway-duties/generate?day='+day,{method:'POST'});onGenerated()}catch(e:any){setError(e.message);setBlockedBy(e.body?.assignment_ids??[])}finally{setBusy(false)}};
  return <Stack spacing={1} alignItems="flex-start">
    <Button size="small" variant="contained" startIcon={<MeetingRoomRounded/>} disabled={busy} onClick={generate}>{busy?'Generando…':refill?'Cubrir los puestos vacíos':'Generar guardias de pasillo'}</Button>
    {error&&<Alert severity="error">{error}</Alert>}
    {blockedBy.length>0&&<ResolveDuties assignmentIds={blockedBy} onResolved={generate}/>}
  </Stack>;
}
