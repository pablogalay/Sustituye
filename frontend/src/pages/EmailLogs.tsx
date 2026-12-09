import {useEffect,useState} from 'react';
import {MailOutlineRounded} from '@mui/icons-material';
import {Alert,Box,Chip,CircularProgress,Paper,Table,TableBody,TableCell,TableContainer,TableHead,TableRow,Tooltip,Typography} from '@mui/material';
import {alpha} from '@mui/material/styles';
import type {EmailLogEntry} from '../types/index';
import {api} from '../services/api';
import {formatInstant} from '../utils/dates';
import {theme} from '../theme';
import {Empty} from '../components/Feedback';

export function EmailLogs(){
  const [rows,setRows]=useState<EmailLogEntry[]|null>(null);
  const [error,setError]=useState('');
  useEffect(()=>{api('/admin/email-logs').then(setRows).catch((e:any)=>setError(e.message))},[]);
  return <Paper sx={{borderRadius:3,overflow:'hidden'}}>
    <Box sx={{p:2.5,borderBottom:'1px solid #eceef4'}}>
      <Typography variant="h6">Correos enviados</Typography>
      <Typography variant="body2" color="text.secondary">Auditoría de las notificaciones por email que envía la plataforma (asignaciones y cancelaciones de sustitución).</Typography>
    </Box>
    {error&&<Box sx={{p:2.5}}><Alert severity="error">{error}</Alert></Box>}
    {!rows?(error?null:<Box sx={{p:5,display:'grid',placeItems:'center'}}><CircularProgress/></Box>):rows.length===0?<Empty icon={<MailOutlineRounded/>} text="Todavía no se ha enviado ningún correo."/>:
      <TableContainer sx={{overflowX:'auto'}}>
        <Table sx={{minWidth:760}}>
          <TableHead>
            <TableRow>
              <TableCell sx={{p:1.25,bgcolor:'#f8f9fc',fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap'}}>Fecha</TableCell>
              <TableCell sx={{p:1.25,bgcolor:'#f8f9fc',fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap'}}>Destinatario</TableCell>
              <TableCell sx={{p:1.25,bgcolor:'#f8f9fc',fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap'}}>Asunto</TableCell>
              <TableCell align="center" sx={{p:1.25,bgcolor:'#f8f9fc',fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap'}}>Estado</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map(row=>
              <TableRow key={row.id} sx={{'&:nth-of-type(odd)':{bgcolor:theme=>alpha(theme.palette.primary.main,0.04)},'&:hover':{bgcolor:theme=>alpha(theme.palette.primary.main,0.08)}}}>
                <TableCell sx={{p:1.25,whiteSpace:'nowrap',borderBottom:'1px solid #f0f1f5'}}>{formatInstant(row.sent_at)}</TableCell>
                <TableCell sx={{p:1.25,borderBottom:'1px solid #f0f1f5'}}>{row.recipient_email}</TableCell>
                <TableCell sx={{p:1.25,borderBottom:'1px solid #f0f1f5'}}>{row.subject}</TableCell>
                <TableCell align="center" sx={{p:1.25,borderBottom:'1px solid #f0f1f5'}}>
                  {row.status==='SUCCESS'
                    ? <Chip size="small" color="success" label="Enviado"/>
                    : <Tooltip title={row.error_message||'Error desconocido'}>
                        <Chip size="small" color="error" label="Fallido"/>
                      </Tooltip>}
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </TableContainer>}
  </Paper>;
}
