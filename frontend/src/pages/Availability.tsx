import {useEffect,useState} from 'react';
import {Box,Chip,Paper,Stack,Table,TableBody,TableCell,TableContainer,TableHead,TableRow,Typography} from '@mui/material';
import {alpha} from '@mui/material/styles';
import type {Teacher,Slot} from '../types/index';
import {api} from '../services/api';
import {theme} from '../theme';
import {dayShort,slotStart,slotRange} from '../utils/dates';

// Sticky first column keeps the teacher name visible while scrolling horizontally through the week;
// it needs a solid theme background (not the alpha-tinted zebra color) so scrolling cells don't bleed through it.
export const stickyHeadCellSx={position:'sticky' as const,left:0,zIndex:2,bgcolor:'#f8f9fc',p:1.25,fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap' as const,textAlign:'left' as const,borderBottom:'1px solid #e9eaf2'};
export const headCellSx={p:1.25,bgcolor:'#f8f9fc',fontSize:12,color:'text.secondary',fontWeight:800,whiteSpace:'nowrap' as const,textAlign:'center' as const,borderBottom:'1px solid #e9eaf2'};
export const stickyBodyCellSx={position:'sticky' as const,left:0,zIndex:1,bgcolor:'background.paper',p:1,fontWeight:700,whiteSpace:'nowrap' as const,borderBottom:'1px solid #f0f1f5'};
export function Availability({teachers,slots}:{teachers:Teacher[];slots:Slot[]}){
  const [rows,setRows]=useState<any[]>([]);
  // A teacher's whole row is locked while their own save is in flight. set_availability
  // replaces that teacher's entire duty list in one PUT, so a second click on the same
  // row before the first request resolves would compute its `entries` from the same
  // stale `rows` snapshot and silently overwrite the first change when it lands.
  const [savingTeacherIds,setSavingTeacherIds]=useState<Set<number>>(new Set());
  useEffect(()=>{api('/availability').then(setRows)},[]);
  const selected=(id:number)=>rows.filter(x=>x.teacher_id===id);
  const save=async(t:number,s:number,type:string)=>{
    setSavingTeacherIds(prev=>new Set(prev).add(t));
    try{
      const entries=selected(t).filter(x=>x.timeslot_id!==s).concat(type?[{timeslot_id:s,duty_type:type}]:[]).map(x=>({timeslot_id:x.timeslot_id,duty_type:x.duty_type}));
      await api('/availability',{method:'PUT',body:JSON.stringify({teacher_id:t,entries})});
      setRows(await api('/availability'));
    } finally {
      setSavingTeacherIds(prev=>{const next=new Set(prev);next.delete(t);return next});
    }
  };
  return <Paper sx={{borderRadius:3,overflow:'hidden'}}>
    <Box sx={{p:2.5,borderBottom:'1px solid #eceef4'}}>
      <Typography variant="h6">Planificación semanal</Typography>
      <Stack direction="row" spacing={1} sx={{mt:1}}>
        <Chip label="G · Guardia" size="small" color="primary" variant="outlined"/>
        <Chip label="A · Apoyo" size="small" color="secondary" variant="outlined"/>
      </Stack>
    </Box>
    <TableContainer sx={{overflowX:'auto'}}>
      <Table sx={{minWidth:980,borderCollapse:'separate',borderSpacing:0}}>
        <TableHead>
          <TableRow>
            <TableCell sx={stickyHeadCellSx}>Profesor/a</TableCell>
            {slots.map(s=><TableCell key={s.id} sx={headCellSx}>{dayShort[s.weekday]}<br/>{slotStart(s)}</TableCell>)}
          </TableRow>
        </TableHead>
        <TableBody>
          {teachers.map(t=>
            <TableRow key={t.id} sx={{
              '&:nth-of-type(odd)':{bgcolor:theme=>alpha(theme.palette.primary.main,0.04)},
              '&:hover':{bgcolor:theme=>alpha(theme.palette.primary.main,0.08)},
            }}>
              <TableCell sx={stickyBodyCellSx}>{t.first_name} {t.last_name}</TableCell>
              {slots.map(s=>{
                const value=selected(t.id).find(x=>x.timeslot_id===s.id)?.duty_type||'';
                const rowSaving=savingTeacherIds.has(t.id);
                return <TableCell key={s.id} align="center" sx={{p:1,borderBottom:'1px solid #f0f1f5'}}>
                  <select aria-label={`${t.last_name} ${s.weekday} sesión ${slotRange(s)}`} value={value} disabled={rowSaving} onChange={e=>save(t.id,s.id,e.target.value)} style={{border:'1px solid #e1e5ee',borderRadius:7,padding:'5px',background:rowSaving?'#f3f4f6':'#fff',fontWeight:700,color:value==='GUARD'?'#4338ca':value==='SUPPORT'?'#0f766e':'#98a2b3',opacity:rowSaving?.6:1,cursor:rowSaving?'wait':'pointer'}}>
                    <option value="">—</option>
                    <option value="GUARD">G</option>
                    <option value="SUPPORT">A</option>
                  </select>
                </TableCell>;
              })}
            </TableRow>
          )}
        </TableBody>
      </Table>
    </TableContainer>
  </Paper>;
}
