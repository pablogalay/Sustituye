import React from 'react';
import {LogoutRounded,PeopleAltRounded,SchoolRounded,ShieldRounded} from '@mui/icons-material';
import {Avatar,Box,Button,Chip,List,ListItemButton,ListItemIcon,ListItemText,Stack,Typography} from '@mui/material';

export function Sidebar({admin,nav,page,setPage,logout}:{admin:boolean;nav:[string,string,React.ReactNode][];page:string;setPage:(p:string)=>void;logout:()=>void}){
  return (
    <Box sx={{height:'100%',display:'flex',flexDirection:'column',p:2}}>
      <Stack direction="row" alignItems="center" spacing={1.25} sx={{px:1,py:1.5,mb:3}}>
        <Avatar variant="rounded" sx={{bgcolor:'primary.main',width:40,height:40}}>
          <SchoolRounded/>
        </Avatar>
        <Box>
          <Typography fontWeight={850} letterSpacing="-.03em">Sustituye</Typography>
          <Typography variant="caption" color="text.secondary">Gestión docente</Typography>
        </Box>
      </Stack>

      <Chip
        icon={admin ? <ShieldRounded/> : <PeopleAltRounded/>}
        label={admin ? 'Administración' : 'Portal del profesor'}
        size="small"
        sx={{alignSelf:'flex-start',mx:1,mb:2,bgcolor:admin?'#eef2ff':'#ecfdf5',color:admin?'#4338ca':'#047857'}}
      />

      <List disablePadding>
        {nav.map(([id, label, icon]) => (
          <ListItemButton
            key={id}
            selected={page===id}
            onClick={()=>setPage(id)}
            sx={{
              borderRadius:2.5,
              mb:.5,
              '&.Mui-selected': {
                bgcolor:'#eef2ff',
                color:'primary.main',
                '& .MuiListItemIcon-root': {color:'primary.main'},
              },
              '&:hover': {bgcolor:'#f4f5fb'},
            }}
          >
            <ListItemIcon sx={{minWidth:39,color:page===id?'primary.main':'#667085'}}>{icon}</ListItemIcon>
            <ListItemText primary={label} primaryTypographyProps={{fontWeight:page===id?750:600,fontSize:14}}/>
          </ListItemButton>
        ))}
      </List>

      <Box sx={{mt:'auto',p:1.5,bgcolor:'#f8f8fc',borderRadius:3}}>
        <Typography variant="caption" color="text.secondary">Sesión activa</Typography>
        <Typography variant="body2" fontWeight={700} noWrap>{admin ? 'Administrador' : 'Profesor/a'}</Typography>
        <Button onClick={logout} startIcon={<LogoutRounded/>} size="small" color="inherit" sx={{mt:1,p:0,color:'text.secondary'}}>
          Cerrar sesión
        </Button>
      </Box>
    </Box>
  );
}

