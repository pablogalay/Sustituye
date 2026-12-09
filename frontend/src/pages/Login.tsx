import {useState} from 'react';
import {ArrowForwardRounded,SchoolRounded,ShieldRounded} from '@mui/icons-material';
import {Alert,Avatar,Box,Button,Chip,CircularProgress,Paper,Stack,TextField,Typography} from '@mui/material';
import {api} from '../services/api';

export function Login({onLogin}:{onLogin:(s:string)=>void}){
  const [email,setEmail]=useState('');
  const [password,setPassword]=useState('');
  const [error,setError]=useState('');
  const [loading,setLoading]=useState(false);

  const submit=async()=>{
    setError('');
    setLoading(true);
    try{
      onLogin((await api('/auth/login',{method:'POST',body:JSON.stringify({email,password})})).access_token)
    }catch(e:any){
      setError(e.message)
    }finally{
      setLoading(false)
    }
  };

  return (
    <Box sx={{minHeight:'100vh',display:'grid',gridTemplateColumns:{md:'1.1fr .9fr'},bgcolor:'#f7f7fc'}}>
      <Box sx={{display:{xs:'none',md:'flex'},flexDirection:'column',justifyContent:'space-between',p:7,color:'#fff',background:'radial-gradient(circle at 15% 25%,#7c73ff 0,#4f46e5 38%,#28225f 100%)'}}>
        <Stack direction="row" spacing={1.25} alignItems="center">
          <Avatar variant="rounded" sx={{bgcolor:'rgba(255,255,255,.18)'}}>
            <SchoolRounded/>
          </Avatar>
          <Typography fontWeight={800} fontSize={20}>Sustituye</Typography>
        </Stack>

        <Box>
          <Chip label="GESTIÓN DOCENTE" sx={{bgcolor:'rgba(255,255,255,.14)',color:'#fff',fontWeight:800,fontSize:11,letterSpacing:1}}/>
          <Typography variant="h3" sx={{mt:2.5,fontWeight:800,maxWidth:520,lineHeight:1.06}}>Organiza las ausencias con claridad.</Typography>
          <Typography sx={{mt:2,maxWidth:420,opacity:.78,fontSize:17}}>Un espacio sencillo para coordinar al equipo docente y las sustituciones.</Typography>
        </Box>

        <Typography sx={{opacity:.65,fontSize:13}}>Acceso seguro para administración y profesorado</Typography>
      </Box>

      <Box sx={{display:'grid',placeItems:'center',p:{xs:3,sm:6}}}>
        <Paper sx={{width:'100%',maxWidth:420,p:{xs:3,sm:4},borderRadius:4,boxShadow:'0 20px 55px rgba(31,36,80,.1)'}}>
          <Avatar variant="rounded" sx={{bgcolor:'#eef2ff',color:'primary.main',mb:2}}>
            <ShieldRounded/>
          </Avatar>
          <Typography variant="h5">Bienvenido/a</Typography>
          <Typography color="text.secondary" sx={{mt:.75,mb:3}}>Introduce tus credenciales para continuar.</Typography>
          <Stack spacing={2}>
            <TextField label="Correo electrónico" type="email" autoComplete="email" value={email} onChange={e=>setEmail(e.target.value)} onKeyDown={e=>e.key==='Enter'&&submit()}/>
            <TextField label="Contraseña" type="password" autoComplete="current-password" value={password} onChange={e=>setPassword(e.target.value)} onKeyDown={e=>e.key==='Enter'&&submit()}/>
            {error&&<Alert severity="error">{error}</Alert>}
            <Button size="large" variant="contained" endIcon={loading ? <CircularProgress size={17} color="inherit"/> : <ArrowForwardRounded/>} disabled={loading||!email||!password} onClick={submit}>
              Acceder
            </Button>
          </Stack>
        </Paper>
      </Box>
    </Box>
  );
}
