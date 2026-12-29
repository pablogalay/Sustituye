import {useEffect,useState} from 'react';
import {EventBusyRounded} from '@mui/icons-material';
import {Alert,Box,Button,Divider,Paper,Stack,TextField,Typography} from '@mui/material';
import type {SchoolClosure} from '../types/index';
import {api} from '../services/api';
import {formatActivityDate,todayIso} from '../utils/dates';
import {Empty,Loading} from '../components/Feedback';

const LONG:Intl.DateTimeFormatOptions={weekday:'long',day:'numeric',month:'long',year:'numeric'};

// Days without class: no corridor is generated and no absence is registered on them.
export function Closures(){
  const [rows,setRows]=useState<SchoolClosure[]>();
  const [start,setStart]=useState(''),[end,setEnd]=useState(''),[reason,setReason]=useState('');
  const [saving,setSaving]=useState(false),[error,setError]=useState(''),[done,setDone]=useState('');
  const load=()=>api('/school-closures').then(setRows).catch((e:any)=>setError(e.message));
  useEffect(()=>{load()},[]);
  const send=async(action:()=>Promise<string>)=>{try{setSaving(true);setError('');setDone('');setDone(await action());await load()}catch(e:any){setError(e.message)}finally{setSaving(false)}};
  const mark=()=>send(async()=>{
    const known=new Set((await api('/school-closures') as SchoolClosure[]).map(x=>x.id));
    const marked:SchoolClosure[]=await api('/school-closures',{method:'POST',body:JSON.stringify({starts_on:start,ends_on:end||null,reason})});
    // A day already marked keeps the reason it had: the new one is not saved. The API returns every
    // day of the range, without saying which are new: the list is read again just before marking, as
    // someone else may have marked some since the page was opened. The reason covers that last instant.
    const kept=marked.filter(x=>known.has(x.id)||x.reason!==reason.trim()),added=marked.length-kept.length;
    setStart('');setEnd('');setReason('');
    return [added===1?'Día marcado como día sin clase.':added>1?`Marcados ${added} días sin clase.`:'',
      kept.length?`Ya estaban marcados y conservan su motivo: ${kept.map(x=>`${formatActivityDate(x.date)} (${x.reason})`).join(', ')}. Para cambiarlo, quítalos y vuelve a marcarlos.`:''].filter(Boolean).join(' ');
  });
  const remove=(row:SchoolClosure)=>send(async()=>{await api('/school-closures/'+row.id,{method:'DELETE'});return `El ${formatActivityDate(row.date,LONG)} vuelve a tener clase.`});
  const wrongEnd=!!start&&!!end&&(end<start?'Es anterior a «Desde»':Date.parse(end)-Date.parse(start)>120*86400000?'Como mucho, 120 días':'');
  const today=todayIso(),upcoming=rows?.filter(x=>x.date>=today)??[],past=rows?.filter(x=>x.date<today)??[];
  return <Stack spacing={3}>
    <Paper sx={{p:{xs:2,sm:3},borderRadius:3}}>
      <Typography variant="h6">Marcar días sin clase</Typography>
      <Typography variant="body2" color="text.secondary">Esos días no se generan pasillos ni se registran ausencias. Los fines de semana no hace falta marcarlos.</Typography>
      <Stack direction={{xs:'column',md:'row'}} spacing={2} sx={{mt:2.5}} alignItems={{md:'flex-start'}}>
        <TextField required label="Desde" type="date" value={start} onChange={e=>setStart(e.target.value)} slotProps={{inputLabel:{shrink:true},htmlInput:{min:today}}}/>
        <TextField label="Hasta" type="date" value={end} onChange={e=>setEnd(e.target.value)} error={!!wrongEnd} helperText={wrongEnd||'Vacío: un solo día'} slotProps={{inputLabel:{shrink:true},htmlInput:{min:start||today}}}/>
        <TextField required label="Motivo" value={reason} onChange={e=>setReason(e.target.value)} helperText="Lo ve todo el profesorado" slotProps={{htmlInput:{maxLength:200}}} sx={{flex:1}}/>
        <Button variant="contained" onClick={mark} disabled={saving||!start||!!wrongEnd||!reason.trim()} sx={{mt:{md:1}}}>Marcar</Button>
      </Stack>
      {error&&<Alert severity="error" sx={{mt:2}}>{error}</Alert>}
      {done&&<Alert severity="success" sx={{mt:2}}>{done}</Alert>}
    </Paper>
    <Paper sx={{p:{xs:2,sm:3},borderRadius:3}}>
      <Typography variant="h6" sx={{mb:1}}>Próximos días sin clase</Typography>
      {!rows?(error?null:<Loading/>):upcoming.length===0?<Empty icon={<EventBusyRounded/>} text="No hay días sin clase marcados."/>:
        <Stack divider={<Divider flexItem/>}>{upcoming.map(row=><Stack key={row.id} direction="row" alignItems="center" justifyContent="space-between" sx={{py:1.25}}>
          <Box><Typography fontWeight={700}>{formatActivityDate(row.date,LONG)}</Typography><Typography variant="body2" color="text.secondary">{row.reason}</Typography></Box>
          <Button size="small" disabled={saving} onClick={()=>remove(row)} aria-label={`Quitar ${formatActivityDate(row.date)}`}>Quitar</Button>
        </Stack>)}</Stack>}
      {past.length>0&&<Typography variant="body2" color="text.secondary" sx={{mt:2}}>Ya pasados: {past.map(x=>`${formatActivityDate(x.date)} (${x.reason})`).join(', ')}</Typography>}
    </Paper>
  </Stack>;
}
