import {render,screen,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {describe,expect,it,vi} from 'vitest';
import {LoadAdjustmentDialog} from '../../src/components/LoadAdjustmentDialog';
import {SchedulerAlerts} from '../../src/components/SchedulerAlerts';
import {SyncPending} from '../../src/components/SyncPending';
import {duty,slots} from './fixtures';
import {server} from './server';

const user=userEvent.setup();

describe('the review list of the synchronisation (D-19)',()=>{
  const row=(over={})=>({response_id:'7',username:'docente1',date:'2099-09-07 00:00',period:'1ª',class_group:'1A',code:'MAPPING',detail:'Sesión desconocida',assignment_ids:[],...over});

  it('says who, when and why, and nothing to correct when no duty prevents it',async()=>{
    server({'GET /admin/sync-pending':{body:[row(),row({response_id:'8',code:'NO_ANSWER',detail:null})]}});
    render(<SyncPending version={0}/>);
    expect(await screen.findByText('Respuestas pendientes de revisión (2)')).toBeInTheDocument();
    expect(screen.getAllByText('docente1 · 2099-09-07 · 1ª · 1A')).toHaveLength(2);
    expect(screen.getByText(/no coincide con los datos de la aplicación: Sesión desconocida/)).toBeInTheDocument();
    expect(screen.getByText(/tardó demasiado en responder/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^Motivo/)).toBeNull();
  });
  it.each([['ANNUL','annul','Corregir'],['RELEASE','release','Liberar']] as const)('offers the correction the duty admits: %s',async(resolution,route,label)=>{
    const api=server({'GET /admin/sync-pending':{body:[row({code:'COMMITMENT_REQUIRES_ADMIN',assignment_ids:[31]})]},'GET /assignments?ids=31':{body:[duty({resolution})]},[`POST /assignments/31/${route}`]:{body:{}}});
    render(<SyncPending version={0}/>);
    await user.type(await screen.findByLabelText(/^Motivo/),'Revisado');
    await user.click(screen.getByRole('button',{name:label}));
    expect(await screen.findByText(/Se importará en la próxima sincronización/)).toBeInTheDocument();
    expect(api.sent('POST')).toHaveLength(1);
  });
  it('shows nothing when nothing is pending',async()=>{
    const api=server({'GET /admin/sync-pending':{body:[]}});
    const {container}=render(<SyncPending version={0}/>);
    await waitFor(()=>expect(api.calls).toHaveLength(1));
    expect(container).toBeEmptyDOMElement();
  });
});

describe('the alerts of the scheduled jobs (D-20)',()=>{
  const run=(over={})=>({id:1,job:'DAILY_GENERATION',run_date:'2099-09-07',trigger:'SCHEDULED',status:'SUCCESS',started_at:'2099-09-07T05:20:00Z',finished_at:null,detail:{},attention:[],...over});

  it('says what failed and what to do, once per day and cause',async()=>{
    server({'GET /admin/scheduler-runs':{body:[
      run({id:4,attention:['SYNC_FAILED','BLOCKED'],detail:{blocked_assignments:[1,2]}}),
      run({id:3,job:'SESSION_CLOSE',status:'FAILED',detail:{code:'ERROR'},attention:['FAILED']}),
      run({id:2,job:'SESSION_CLOSE',status:'FAILED',detail:{code:'ERROR'},attention:['FAILED']}),run()]}});
    render(<SchedulerAlerts/>);
    expect(await screen.findAllByRole('alert')).toHaveLength(3);
    expect(screen.getByText(/porque la sincronización falló/)).toBeInTheDocument();
    expect(screen.getByText(/hay 2 guardias que solo puede corregir un administrador/)).toBeInTheDocument();
    expect(screen.getByText(/El cierre de las sesiones terminadas falló \(7\/9\/99, 7:20, ERROR\)/)).toBeInTheDocument();
  });
  it('shows nothing when all went well, and says so when it cannot know',async()=>{
    const api=server({'GET /admin/scheduler-runs':[{body:[run()]},{status:500,body:{detail:'Fallo'}}]});
    const {container,unmount}=render(<SchedulerAlerts/>);
    await waitFor(()=>expect(api.calls).toHaveLength(1));
    expect(container).toBeEmptyDOMElement();
    unmount();render(<SchedulerAlerts/>);
    expect(await screen.findByRole('alert')).toHaveTextContent('No se ha podido comprobar el estado de las tareas programadas: Fallo');
  });
});

describe('a load adjustment',()=>{
  const open=()=>{const saved=vi.fn();render(<LoadAdjustmentDialog teacher={{id:2,name:'Docente 2'}} slots={slots} onClose={vi.fn()} onSaved={saved}/>);return saved};
  const save=()=>screen.getByRole('button',{name:'Guardar ajuste'});

  it('needs an amount other than zero and a reason',async()=>{
    server({});open();
    expect(save()).toBeDisabled();
    await user.type(screen.getByLabelText(/^Motivo/),'Acuerdo');
    await user.type(screen.getByLabelText(/^Carga/),'0');
    expect(save()).toBeDisabled();
    await user.type(screen.getByLabelText(/^Carga/),',5');
    expect(save()).toBeEnabled();
  });
  it('repeats the same key after a failure, and changes it with the data',async()=>{
    const api=server({'POST /load-adjustments':[{status:503,body:{detail:'Inténtalo otra vez'}},{status:503,body:{detail:'x'}},{status:201,body:{}}]});
    const saved=open();
    await user.type(screen.getByLabelText(/^Carga/),'-1');
    await user.type(screen.getByLabelText(/^Motivo/),'Acuerdo');
    await user.click(save());
    expect(await screen.findByText('Inténtalo otra vez')).toBeInTheDocument();
    await user.click(save());
    await waitFor(()=>expect(api.calls).toHaveLength(2));
    await waitFor(()=>expect(save()).toBeEnabled());
    await user.type(screen.getByLabelText(/^Motivo/),'!');
    await user.click(save());
    await waitFor(()=>expect(saved).toHaveBeenCalledOnce());
    const keys=api.calls.map(c=>c.headers['Idempotency-Key']);
    expect(keys[0]).toBe(keys[1]);expect(keys[2]).not.toBe(keys[1]);
    expect(api.calls[2].body).toEqual({teacher_id:2,amount:-1,reason:'Acuerdo!',activity_type:'HALLWAY'});
  });
  it('says the session of a substitution',async()=>{
    const api=server({'POST /load-adjustments':{status:201,body:{}}});
    const saved=open();
    await user.click(screen.getByLabelText('Tipo de guardia'));
    await user.click(screen.getByRole('option',{name:/Sustitución · Lun/}));
    await user.type(screen.getByLabelText(/^Carga/),'1');
    await user.type(screen.getByLabelText(/^Motivo/),'x');
    await user.click(save());
    await waitFor(()=>expect(saved).toHaveBeenCalledOnce());
    expect(api.calls[0].body).toMatchObject({activity_type:'SUBSTITUTION',timeslot_id:1});
  });
});
