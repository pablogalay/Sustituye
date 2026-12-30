import {useState} from 'react';
import {DeleteForeverRounded} from '@mui/icons-material';
import {Alert,Avatar,Box,Button,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle,Paper,Stack,TextField,Typography} from '@mui/material';
import {api} from '../services/api';

export function ResetYearData(){
  const CONFIRM_WORD='ELIMINAR';
  const [open,setOpen]=useState(false);
  const [step,setStep]=useState(1);
  const [confirmText,setConfirmText]=useState('');
  const [loading,setLoading]=useState(false);
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');
  const close=()=>{setOpen(false);setStep(1);setConfirmText('');setError('')};
  const confirm=async()=>{
    try{
      setLoading(true);setError('');
      const result=await api('/admin/reset-year',{method:'POST'});
      setNotice(`Se han eliminado ${result.absences_deleted} sustituciones y ${result.statistics_deleted} registros de estadísticas. El profesorado, su disponibilidad, los grupos y las aulas se han mantenido.`);
      close();
    }catch(e:any){setError(e.message)}finally{setLoading(false)}
  };
  return <Paper sx={{p:{xs:2,sm:3},borderRadius:3,maxWidth:900,border:'1px solid #fecdd3'}}>
    <Stack direction="row" spacing={1.5} alignItems="center">
      <Avatar variant="rounded" sx={{bgcolor:'#fef2f2',color:'#dc2626'}}><DeleteForeverRounded/></Avatar>
      <Box><Typography variant="h6">Empezar nuevo curso académico</Typography><Typography variant="body2" color="text.secondary">Elimina permanentemente las sustituciones registradas y las estadísticas de asignación. El profesorado, su disponibilidad, los grupos y las aulas configuradas se mantienen.</Typography></Box>
    </Stack>
    {notice&&<Alert severity="success" sx={{mt:2}} onClose={()=>setNotice('')}>{notice}</Alert>}
    <Box sx={{display:'flex',justifyContent:'flex-end',mt:2}}>
      <Button color="error" variant="outlined" startIcon={<DeleteForeverRounded/>} onClick={()=>setOpen(true)}>Eliminar sustituciones y estadísticas</Button>
    </Box>
    <Dialog open={open} onClose={close} maxWidth="xs" fullWidth>
      {step===1?<>
        <DialogTitle>¿Eliminar los datos del curso?</DialogTitle>
        <DialogContent><DialogContentText>Esta acción eliminará permanentemente todas las sustituciones registradas y las estadísticas de asignación de todo el centro. No se puede deshacer. El profesorado, su disponibilidad, los grupos y las aulas configuradas no se verán afectados.</DialogContentText></DialogContent>
        <DialogActions><Button onClick={close}>Cancelar</Button><Button color="error" variant="contained" onClick={()=>setStep(2)}>Continuar</Button></DialogActions>
      </>:<>
        <DialogTitle>Confirmación final</DialogTitle>
        <DialogContent>
          <DialogContentText sx={{mb:2}}>Para confirmar, escribe <strong>{CONFIRM_WORD}</strong> en el siguiente campo.</DialogContentText>
          <TextField fullWidth autoFocus value={confirmText} onChange={e=>setConfirmText(e.target.value)} placeholder={CONFIRM_WORD}/>
          {error&&<Alert severity="error" sx={{mt:2}}>{error}</Alert>}
        </DialogContent>
        <DialogActions>
          <Button onClick={close} disabled={loading}>Cancelar</Button>
          <Button color="error" variant="contained" disabled={confirmText!==CONFIRM_WORD||loading} onClick={confirm} startIcon={loading?<CircularProgress size={16} color="inherit"/>:<DeleteForeverRounded/>}>Eliminar definitivamente</Button>
        </DialogActions>
      </>}
    </Dialog>
  </Paper>;
}
