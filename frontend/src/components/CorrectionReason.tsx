import {Alert,TextField} from '@mui/material';

// The session has ended: the change is a correction of the history and needs a reason (D-05).
export function CorrectionReason({value,onChange}:{value:string;onChange:(value:string)=>void}){
  return <>
    <Alert severity="warning">La sesión ya ha terminado. El cambio corrige el historial y la carga del profesorado, y queda registrado con su motivo.</Alert>
    <TextField fullWidth required label="Motivo de la corrección" value={value} onChange={e=>onChange(e.target.value)} inputProps={{maxLength:500}}/>
  </>;
}
