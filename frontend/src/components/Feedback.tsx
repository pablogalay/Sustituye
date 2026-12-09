import React from 'react';
import {Avatar,CircularProgress,Paper,Stack,Typography} from '@mui/material';

export function Empty({icon,text}:{icon:React.ReactNode;text:string}){return <Stack alignItems="center" spacing={1.25} sx={{py:6,color:'text.secondary'}}><Avatar sx={{bgcolor:'#f0f1ff',color:'primary.main',width:46,height:46}}>{icon}</Avatar><Typography variant="body2">{text}</Typography></Stack>}
export function Loading(){return <Paper sx={{p:5,borderRadius:3,display:'grid',placeItems:'center'}}><CircularProgress/></Paper>}
