import {useEffect,useState} from 'react';
import {AnalyticsRounded,TuneRounded} from '@mui/icons-material';
import {Box,Chip,IconButton,Paper,Stack,Tooltip,Typography} from '@mui/material';
import type {Slot} from '../types/index';
import {api} from '../services/api';
import {StatCard} from '../components/StatCard';
import {DatabaseBackup} from '../components/DatabaseBackup';
import {LoadAdjustmentDialog} from '../components/LoadAdjustmentDialog';
import {ResetYearData} from '../components/ResetYearData';
import {Empty} from '../components/Feedback';

export function Stats({admin,slots,currentTeacherId}:{admin:boolean;slots:Slot[];currentTeacherId?:number}){
  const [rows,setRows]=useState<any[]>([]);const [adjusting,setAdjusting]=useState<{id:number;name:string}|null>(null);const reload=()=>api('/statistics').then(setRows);useEffect(()=>{reload()},[]);
  const round1=(n:number)=>Math.round(n*10)/10;
  const maximum=Math.max(...rows.map(x=>x.total),1);
  const own=rows.find(x=>x.teacher.id===currentTeacherId);
  return admin
    ? <Stack spacing={3}>
        <Paper sx={{p:{xs:2,sm:3},borderRadius:3,maxWidth:900}}>
          <Typography variant="h6">Carga de guardias</Typography>
          <Typography variant="body2" color="text.secondary" sx={{mb:3}}>Total ponderado por el peso de guardia de cada profesor/a (quien tiene un peso mayor de 1 acumula más carga por cada guardia realizada, así se le asignan menos).</Typography>
          {rows.length===0?<Empty icon={<AnalyticsRounded/>} text="Aún no hay datos estadísticos."/>:<Stack spacing={2}>{rows.map(x=>
            <Box key={x.teacher.id}>
              <Stack direction="row" justifyContent="space-between" alignItems="center" sx={{mb:.65}}>
                <Stack direction="row" spacing={1} alignItems="center">
                  <Typography fontWeight={700}>{x.teacher.name}</Typography>
                  {x.teacher.duty_weight!==1&&<Chip size="small" variant="outlined" label={`Peso ${x.teacher.duty_weight}`}/>}
                </Stack>
                <Typography color="text.secondary" variant="body2">{round1(x.total)} sustituciones (pond.) · {round1(x.hallway_total)} pasillo<Tooltip title="Ajustar carga"><IconButton size="small" aria-label={`Ajustar la carga de ${x.teacher.name}`} onClick={()=>setAdjusting(x.teacher)}><TuneRounded fontSize="small"/></IconButton></Tooltip></Typography>
              </Stack>
              <Box sx={{height:8,bgcolor:'#eef0f6',borderRadius:99,overflow:'hidden'}}><Box sx={{height:'100%',width:`${(x.total/maximum)*100}%`,bgcolor:'primary.main',borderRadius:99}}/></Box>
            </Box>
          )}</Stack>}
        </Paper>
        <LoadAdjustmentDialog teacher={adjusting} slots={slots} onClose={()=>setAdjusting(null)} onSaved={()=>{setAdjusting(null);reload()}}/>
        <DatabaseBackup/>
        <ResetYearData/>
      </Stack>
    : <Box sx={{maxWidth:340}}><StatCard label="Sustituciones realizadas" value={own?round1(own.total):0} detail="Total ponderado de coberturas que has hecho" tone="indigo" icon={<AnalyticsRounded/>}/></Box>;
}
