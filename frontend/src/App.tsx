import React,{useEffect,useState} from 'react';
import {AddRounded,AnalyticsRounded,CalendarMonthRounded,CheckCircleRounded,DashboardRounded,EventBusyRounded,HistoryRounded,MailOutlineRounded,MeetingRoomRounded,MenuRounded,PeopleAltRounded,ShieldRounded} from '@mui/icons-material';
import {AppBar,Avatar,Box,Chip,CircularProgress,Drawer,IconButton,Stack,Toolbar,Typography,useMediaQuery} from '@mui/material';
import type {Teacher,Group,Classroom,Slot,User,Absence} from './types/index';
import {drawerWidth,pageTitles} from './constants';
import {api} from './services/api';
import {theme} from './theme';
import {Sidebar} from './layouts/Sidebar';
import {Login} from './pages/Login';
import {Dashboard} from './pages/Dashboard';
import {Teachers} from './pages/Teachers';
import {Availability} from './pages/Availability';
import {AbsenceForm} from './pages/AbsenceForm';
import {Substitutions} from './pages/Substitutions';
import {Hallway} from './pages/Hallway';
import {Closures} from './pages/Closures';
import {EmailLogs} from './pages/EmailLogs';
import {History} from './pages/History';
import {Stats} from './pages/Stats';

export function App(){
  const compact=useMediaQuery(theme.breakpoints.down('md'));
  const [token,setToken]=useState(localStorage.token||''),[user,setUser]=useState<User|null>(null),[page,setPage]=useState('Dashboard'),[mobileOpen,setMobileOpen]=useState(false),[teachers,setTeachers]=useState<Teacher[]>([]),[slots,setSlots]=useState<Slot[]>([]),[groups,setGroups]=useState<Group[]>([]),[classrooms,setClassrooms]=useState<Classroom[]>([]);
  const refresh=async(current:User)=>{const [loadedSlots,loadedGroups,loadedClassrooms,loadedTeachers]=await Promise.all([api('/timeslots'),api('/groups'),api('/classrooms'),api('/teachers')]);setSlots(loadedSlots);setGroups(loadedGroups);setClassrooms(loadedClassrooms);setTeachers(loadedTeachers);};
  useEffect(()=>{if(!token)return;api('/auth/me').then((current:User)=>{setUser(current);setPage(current.role==='teacher'?'Substitutions':'Dashboard');return refresh(current)}).catch(()=>{localStorage.removeItem('token');setToken('');setUser(null)})},[token]);
  const logout=()=>{localStorage.removeItem('token');setToken('');setUser(null);setMobileOpen(false)};
  if(!token)return <Login onLogin={x=>{localStorage.token=x;setToken(x)}}/>;
  if(!user)return <Box sx={{minHeight:'100vh',display:'grid',placeItems:'center'}}><CircularProgress/></Box>;
  const admin=user.role==='admin'; const nav:[string,string,React.ReactNode][]=admin?[['Dashboard','Resumen',<DashboardRounded/>],['Teachers','Profesorado',<PeopleAltRounded/>],['Availability','Disponibilidad',<CalendarMonthRounded/>],['Absence','Comunicar ausencia',<AddRounded/>],['Substitutions','Sustituciones',<CheckCircleRounded/>],['Hallway','Guardias de pasillo',<MeetingRoomRounded/>],['Closures','Días sin clase',<EventBusyRounded/>],['History','Historial',<HistoryRounded/>],['Statistics','Estadísticas',<AnalyticsRounded/>],['EmailLogs','Registro de correos',<MailOutlineRounded/>]]:[['Absence','Comunicar ausencia',<AddRounded/>],['Substitutions','Sustituciones',<CheckCircleRounded/>],['Hallway','Guardias de pasillo',<MeetingRoomRounded/>],['History','Historial',<HistoryRounded/>],['Statistics','Estadísticas',<AnalyticsRounded/>]];
  const sidebar=<Sidebar admin={admin} nav={nav} page={page} setPage={p=>{setPage(p);setMobileOpen(false)}} logout={logout}/>;
  const [title,subtitle]=pageTitles[page];
  return <Box sx={{minHeight:'100vh',bgcolor:'background.default'}}>{compact?<><AppBar elevation={0} position="sticky" sx={{bgcolor:'#fff',color:'text.primary',borderBottom:'1px solid #e9eaf2'}}><Toolbar><IconButton onClick={()=>setMobileOpen(true)} aria-label="Abrir navegación"><MenuRounded/></IconButton><Box sx={{ml:1.5,flex:1}}><Typography fontWeight={800}>Sustituye</Typography><Typography variant="caption" color="text.secondary">Gestión docente</Typography></Box><Avatar sx={{width:34,height:34,bgcolor:'primary.main',fontSize:14}}>{user.sub[0].toUpperCase()}</Avatar></Toolbar></AppBar><Drawer open={mobileOpen} onClose={()=>setMobileOpen(false)} PaperProps={{sx:{width:drawerWidth,border:0}}}>{sidebar}</Drawer></>:<Drawer variant="permanent" PaperProps={{sx:{width:drawerWidth,border:0,borderRight:'1px solid #e9eaf2'}}}>{sidebar}</Drawer>}<Box component="main" sx={{ml:{md:`${drawerWidth}px`},p:{xs:2,sm:3,lg:4},maxWidth:{xl:1640},mx:'auto'}}><Stack direction="row" alignItems="flex-start" justifyContent="space-between" sx={{mb:3.5}}><Box><Typography variant="h4">{title}</Typography><Typography color="text.secondary" sx={{mt:.65}}>{subtitle}</Typography></Box>{page==='Absence'&&<Chip icon={<ShieldRounded/>} label={admin?'Acceso administrativo':'Solo tu propia ausencia'} color="primary" variant="outlined"/>}</Stack>{page==='Dashboard'&&admin&&<Dashboard teachers={teachers} slots={slots}/>} {page==='Teachers'&&admin&&<Teachers teachers={teachers} reload={()=>refresh(user)}/>} {page==='Availability'&&admin&&<Availability teachers={teachers} slots={slots}/>} {page==='Absence'&&<AbsenceForm teachers={teachers} slots={slots} groups={groups} classrooms={classrooms} currentTeacherId={user.teacher_id}/>} {page==='Substitutions'&&<Substitutions admin={admin} teachers={teachers} slots={slots} groups={groups} classrooms={classrooms} currentTeacherId={user.teacher_id}/>} {page==='Hallway'&&<Hallway admin={admin} teachers={teachers} slots={slots} currentTeacherId={user.teacher_id}/>} {page==='History'&&<History admin={admin} teachers={teachers} slots={slots} groups={groups} classrooms={classrooms}/>} {page==='Statistics'&&<Stats admin={admin} slots={slots} currentTeacherId={user.teacher_id}/>} {page==='Closures'&&admin&&<Closures/>} {page==='EmailLogs'&&admin&&<EmailLogs/>}</Box></Box>;
}
