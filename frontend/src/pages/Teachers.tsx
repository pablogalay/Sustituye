import {useState} from 'react';
import {AddRounded,CloseRounded,PeopleAltRounded} from '@mui/icons-material';
import {Alert,Avatar,Box,Button,Chip,Divider,IconButton,Paper,Stack,TextField,Tooltip,Typography} from '@mui/material';
import type {Teacher} from '../types/index';
import {api} from '../services/api';
import {Empty} from '../components/Feedback';

export function Teachers({teachers,reload}:{teachers:Teacher[];reload:()=>void}){
  const empty={first_name:'',last_name:'',email:'',password:'',active:true,duty_weight:'1'};
  const [form,setForm]=useState(empty),[reset,setReset]=useState<Record<number,string>>({}),[weight,setWeight]=useState<Record<number,string>>({}),[notice,setNotice]=useState(''),[error,setError]=useState('');
  const validWeight=(v:string)=>{const n=Number(v.replace(',','.'));return Number.isFinite(n)&&n>0};
  const save=async()=>{try{setError('');await api('/teachers',{method:'POST',body:JSON.stringify({...form,duty_weight:Number(form.duty_weight.replace(',','.'))})});setForm(empty);setNotice('Profesor añadido correctamente.');reload()}catch(e:any){setError(e.message)}};
  const changePassword=async(t:Teacher)=>{try{setError('');await api('/teachers/'+t.id,{method:'PUT',body:JSON.stringify({...t,password:reset[t.id]})});setReset({...reset,[t.id]:''});setNotice(`Contraseña actualizada para ${t.first_name}.`)}catch(e:any){setError(e.message)}};
  const updateWeight=async(t:Teacher)=>{const raw=weight[t.id];if(!validWeight(raw))return;try{setError('');await api('/teachers/'+t.id,{method:'PUT',body:JSON.stringify({...t,duty_weight:Number(raw.replace(',','.'))})});setWeight({...weight,[t.id]:''});setNotice(`Peso de guardia actualizado para ${t.first_name}.`);reload()}catch(e:any){setError(e.message)}};
  const deleteTeacher=async(id:number)=>{try{setError('');setNotice('');await api('/teachers/'+id,{method:'DELETE'});setNotice('Profesor eliminado correctamente.');reload()}catch(e:any){setError(e.message)}};
  return <Stack spacing={3}>
    <Paper sx={{p:{xs:2,sm:3},borderRadius:3}}>
      <Stack direction={{xs:'column',sm:'row'}} justifyContent="space-between" spacing={1} sx={{mb:2.5}}><Box><Typography variant="h6">Añadir profesor</Typography><Typography variant="body2" color="text.secondary">La contraseña debe tener al menos 8 caracteres. El peso de guardia multiplica lo que cuenta cada guardia realizada: usa más de 1 (por ejemplo 1,5) para quien trabaje a media jornada, así se le asignan menos.</Typography></Box><Chip label={`${teachers.length} cuentas`} color="primary" variant="outlined"/></Stack>
      <Box sx={{display:'grid',gridTemplateColumns:{xs:'1fr',sm:'repeat(2,1fr)',lg:'1fr 1fr 1.3fr 1.1fr 0.8fr auto'},gap:1.25,alignItems:'center'}}>
        <TextField label="Nombre" value={form.first_name} onChange={e=>setForm({...form,first_name:e.target.value})}/>
        <TextField label="Apellidos" value={form.last_name} onChange={e=>setForm({...form,last_name:e.target.value})}/>
        <TextField label="Correo electrónico" value={form.email} onChange={e=>setForm({...form,email:e.target.value})}/>
        <TextField label="Contraseña" type="password" value={form.password} onChange={e=>setForm({...form,password:e.target.value})}/>
        <TextField label="Peso de guardia" type="number" inputProps={{step:0.1,min:0.1}} value={form.duty_weight} onChange={e=>setForm({...form,duty_weight:e.target.value})}/>
        <Button variant="contained" startIcon={<AddRounded/>} onClick={save} disabled={!form.first_name||!form.last_name||!form.email||form.password.length<8||!validWeight(form.duty_weight)}>Añadir</Button>
      </Box>
      {(notice||error)&&<Alert severity={error?'error':'success'} sx={{mt:2}} onClose={()=>{setError('');setNotice('')}}>{error||notice}</Alert>}
    </Paper>
    <Paper sx={{borderRadius:3,overflow:'hidden'}}>
      <Box sx={{p:2.5,borderBottom:'1px solid #eceef4'}}><Typography variant="h6">Cuentas del profesorado</Typography></Box>
      {teachers.length===0?<Empty icon={<PeopleAltRounded/>} text="Aún no se han creado cuentas de profesor."/>:<Stack divider={<Divider flexItem/>}>{teachers.map(t=>
        <Box key={t.id} sx={{p:{xs:2,sm:2.5}}}>
          <Stack direction={{xs:'column',md:'row'}} spacing={1.5} alignItems={{md:'center'}} justifyContent="space-between">
            <Stack direction="row" spacing={1.5} alignItems="center">
              <Avatar sx={{bgcolor:'#eef2ff',color:'primary.main',fontWeight:800}}>{t.first_name[0]}{t.last_name[0]}</Avatar>
              <Box>
                <Stack direction="row" spacing={1} alignItems="center">
                  <Typography fontWeight={750}>{t.first_name} {t.last_name}</Typography>
                  {t.duty_weight!==1&&<Chip size="small" color="secondary" variant="outlined" label={`Peso ${t.duty_weight}`}/>}
                </Stack>
                <Typography variant="body2" color="text.secondary">{t.email}</Typography>
              </Box>
            </Stack>
            <Stack direction={{xs:'column',sm:'row'}} spacing={1}>
              <TextField size="small" label="Peso de guardia" type="number" inputProps={{step:0.1,min:0.1}} sx={{width:{sm:130}}} value={weight[t.id]??String(t.duty_weight)} onChange={e=>setWeight({...weight,[t.id]:e.target.value})}/>
              <Button variant="outlined" onClick={()=>updateWeight(t)} disabled={!validWeight(weight[t.id]??String(t.duty_weight))||Number((weight[t.id]??String(t.duty_weight)).replace(',','.'))===t.duty_weight}>Guardar peso</Button>
              <TextField size="small" label="Nueva contraseña" type="password" value={reset[t.id]||''} onChange={e=>setReset({...reset,[t.id]:e.target.value})}/>
              <Button variant="outlined" onClick={()=>changePassword(t)} disabled={(reset[t.id]||'').length<8}>Actualizar</Button>
              <Tooltip title="Eliminar profesor"><IconButton color="error" onClick={()=>deleteTeacher(t.id)}><CloseRounded/></IconButton></Tooltip>
            </Stack>
          </Stack>
        </Box>
      )}</Stack>}
    </Paper>
  </Stack>
}
