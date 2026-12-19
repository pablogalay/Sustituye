import React,{useState} from 'react';
import {DownloadRounded,StorageRounded,UploadRounded} from '@mui/icons-material';
import {Alert,Avatar,Box,Button,CircularProgress,Dialog,DialogActions,DialogContent,DialogContentText,DialogTitle,Paper,Stack,Typography} from '@mui/material';
import {ApiError,apiDownload,apiUpload} from '../services/api';
import {todayIso} from '../utils/dates';

export function DatabaseBackup(){
  const fileInputRef=React.useRef<HTMLInputElement>(null);
  const [pendingFile,setPendingFile]=useState<File|null>(null);
  const [confirmOpen,setConfirmOpen]=useState(false);
  const [downloading,setDownloading]=useState(false);
  const [restoring,setRestoring]=useState(false);
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');

  const download=async()=>{
    try{
      setError('');setNotice('');setDownloading(true);
      // Format 2, encrypted with the server's public key (BACKUP_RECIPIENT); format 1 is retired.
      await apiDownload('/backup/export/v2',`sustituye-backup-v2-${todayIso()}.json.age`);
      setNotice('Copia de seguridad cifrada descargada correctamente. Solo se puede abrir con la clave privada que guarda el custodio de las copias.');
    }catch(e:any){
      setError(e instanceof ApiError&&e.status===503
        ?'No se puede descargar la copia: falta configurar en el servidor la clave pública de las copias (BACKUP_RECIPIENT). La copia nunca se entrega sin cifrar; avisa a quien administra el servidor.'
        :e.message)
    }finally{setDownloading(false)}
  };

  const pickFile=()=>fileInputRef.current?.click();
  const onFileSelected=(e:React.ChangeEvent<HTMLInputElement>)=>{
    const file=e.target.files?.[0];
    e.target.value='';
    if(!file)return;
    setPendingFile(file);
    setConfirmOpen(true);
  };
  const closeConfirm=()=>{if(restoring)return;setConfirmOpen(false);setPendingFile(null)};
  const confirmRestore=async()=>{
    if(!pendingFile)return;
    try{
      setError('');setNotice('');setRestoring(true);
      await apiUpload('/backup/import',pendingFile);
      setNotice('Base de datos restaurada correctamente. Es posible que necesites recargar la página.');
      setConfirmOpen(false);setPendingFile(null);
    }catch(e:any){setError(e.message)}finally{setRestoring(false)}
  };

  return <Paper sx={{p:{xs:2,sm:3},borderRadius:3,maxWidth:900}}>
    <Stack direction="row" spacing={1.5} alignItems="center">
      <Avatar variant="rounded" sx={{bgcolor:'#eef2ff',color:'primary.main'}}><StorageRounded/></Avatar>
      <Box><Typography variant="h6">Gestión de base de datos</Typography><Typography variant="body2" color="text.secondary">Descarga una copia de seguridad completa y cifrada (formato 2, archivo .json.age) o restaura los datos desde un archivo JSON.</Typography></Box>
    </Stack>
    {(notice||error)&&<Alert severity={error?'error':'success'} sx={{mt:2}} onClose={()=>{setError('');setNotice('')}}>{error||notice}</Alert>}
    <Stack direction={{xs:'column',sm:'row'}} spacing={1.5} sx={{mt:2.5}}>
      <Button variant="contained" onClick={download} disabled={downloading} startIcon={downloading?<CircularProgress size={16} color="inherit"/>:<DownloadRounded/>}>
        {downloading?'Descargando…':'Descargar copia cifrada'}
      </Button>
      <Button variant="outlined" color="error" onClick={pickFile} disabled={restoring} startIcon={<UploadRounded/>}>
        Restaurar base de datos
      </Button>
      <input ref={fileInputRef} type="file" accept="application/json,.json" hidden onChange={onFileSelected}/>
    </Stack>

    <Dialog open={confirmOpen} onClose={closeConfirm} maxWidth="xs" fullWidth>
      <DialogTitle>¿Restaurar base de datos?</DialogTitle>
      <DialogContent>
        <DialogContentText>Vas a restaurar la base de datos desde <strong>{pendingFile?.name}</strong>.</DialogContentText>
        <DialogContentText sx={{mt:1.5,color:'error.main',fontWeight:700}}>
          Esta acción es irreversible y borrará todos los datos actuales.
        </DialogContentText>
        {error&&<Alert severity="error" sx={{mt:2}}>{error}</Alert>}
      </DialogContent>
      <DialogActions>
        <Button onClick={closeConfirm} disabled={restoring}>Cancelar</Button>
        <Button color="error" variant="contained" onClick={confirmRestore} disabled={restoring} startIcon={restoring?<CircularProgress size={16} color="inherit"/>:<UploadRounded/>}>
          {restoring?'Restaurando…':'Restaurar definitivamente'}
        </Button>
      </DialogActions>
    </Dialog>
  </Paper>;
}
