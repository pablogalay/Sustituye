import type {Absence,TeacherAvailabilityStatus} from './types/index';
import {Dashboard} from './pages/Dashboard';
import {Teachers} from './pages/Teachers';
import {Availability} from './pages/Availability';
import {Substitutions} from './pages/Substitutions';
import {Hallway} from './pages/Hallway';
import {EmailLogs} from './pages/EmailLogs';
import {History} from './pages/History';

export const STATUS_LABEL:Record<TeacherAvailabilityStatus,string>={GUARD:'Guardia',SUPPORT:'Apoyo',BUSY:'Ocupado/a (cubriendo otra clase)',ABSENT:'Ausente en esta sesión',UNAVAILABLE:'Sin disponibilidad'};
export const STATUS_COLOR:Record<TeacherAvailabilityStatus,'primary'|'secondary'|'warning'|'error'|'default'>={GUARD:'primary',SUPPORT:'secondary',BUSY:'warning',ABSENT:'error',UNAVAILABLE:'default'};
export const STATUS_GROUP=(status:TeacherAvailabilityStatus)=>status==='GUARD'||status==='SUPPORT'?'Recomendados (Guardia/Apoyo)':'Forzar asignación (sin disponibilidad u ocupados)';
export const STATUS_PRIORITY:Record<TeacherAvailabilityStatus,number>={GUARD:0,SUPPORT:1,BUSY:2,UNAVAILABLE:3,ABSENT:4};
export const drawerWidth=272;
export const pageTitles:Record<string,[string,string]>={Dashboard:['Resumen del día','Una vista rápida de las sustituciones y ausencias.'],Teachers:['Equipo docente','Gestiona las cuentas de acceso del profesorado.'],Availability:['Disponibilidad','Configura guardias y apoyos por sesión.'],Absence:['Comunicar ausencia','Indica los datos necesarios para asignar una sustitución.'],Substitutions:['Sustituciones','Revisa las coberturas que te han asignado.'],Hallway:['Guardias de pasillo','Tres puestos por sesión: planta baja, primera y segunda planta.'],History:['Historial','Consulta las ausencias y coberturas registradas.'],Statistics:['Estadísticas','Distribución de sustituciones por docente.'],Closures:['Días sin clase','Festivos y otros días en los que no hay que organizar guardias.'],EmailLogs:['Registro de correos','Auditoría de las notificaciones enviadas por la plataforma.']};

