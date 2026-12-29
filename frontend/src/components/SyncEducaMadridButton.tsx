import {useState} from 'react';
import {SyncRounded} from '@mui/icons-material';
import {Alert,Avatar,Box,Button,CircularProgress,Paper,Stack,Typography} from '@mui/material';
import {api} from '../services/api';
import {SyncPending} from './SyncPending';

export function SyncEducaMadridButton({onImported}:{onImported:()=>void}){
  const [loading,setLoading]=useState(false);
  const [result,setResult]=useState<any>();
  const [error,setError]=useState('');
  const [version,setVersion]=useState(0);
  const run=async()=>{
    try{
      setLoading(true);setError('');setResult(undefined);
      const data=await api('/admin/sync-educamadrid',{method:'POST'});
      setResult(data);
      if(data.imported>0) onImported();
    }catch(e:any){setError(e.message)}finally{setLoading(false);setVersion(v=>v+1)}
  };
  return <Paper sx={{p:{xs:2,sm:3},borderRadius:3}}>
    <Stack direction={{xs:'column',sm:'row'}} spacing={1.5} alignItems={{sm:'center'}} justifyContent="space-between">
      <Stack direction="row" spacing={1.5} alignItems="center">
        <Avatar variant="rounded" sx={{bgcolor:'#eef2ff',color:'primary.main'}}><SyncRounded/></Avatar>
        <Box><Typography variant="h6">Sincronizar EducaMadrid</Typography><Typography variant="body2" color="text.secondary">Descarga las respuestas nuevas del formulario y las añade como sustituciones.</Typography></Box>
      </Stack>
      <Button variant="contained" onClick={run} disabled={loading} startIcon={loading?<CircularProgress size={16} color="inherit"/>:<SyncRounded/>}>{loading?'Sincronizando…':'Sincronizar ahora'}</Button>
    </Stack>
    {error&&<Alert severity="error" sx={{mt:2}} onClose={()=>setError('')}>{error}</Alert>}
    {result&&<Alert severity={result.pending>0?'warning':'success'} sx={{mt:2}} onClose={()=>setResult(undefined)}>
      {`Se han descargado ${result.fetched} respuestas (${result.complete} completadas). Se importaron ${result.imported} sustituciones nuevas.`}{result.pending>0?` ${result.pending} se quedaron pendientes de revisión.`:''}
    </Alert>}
    <SyncPending version={version}/>
  </Paper>;
}
