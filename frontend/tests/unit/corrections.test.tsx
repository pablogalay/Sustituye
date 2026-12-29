import {render,screen,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {describe,expect,it,vi} from 'vitest';
import {AdminEditAbsenceDialog} from '../../src/components/AdminEditAbsenceDialog';
import {CancelAbsenceDialog} from '../../src/components/CancelAbsenceDialog';
import {DutyDialog} from '../../src/components/DutyDialog';
import {ResolveDuties} from '../../src/components/ResolveDuties';
import {absence,duty,PAST,slots,teachers} from './fixtures';
import {server} from './server';

const user=userEvent.setup();
const button=(name:string|RegExp)=>screen.getByRole('button',{name});
const refusal={status:409,body:{detail:'Tiene una guardia',code:'COMMITMENT_REQUIRES_ADMIN',assignment_ids:[31]}};

describe('cancelling an absence',()=>{
  const open=(admin:boolean)=>{const done=vi.fn();render(<CancelAbsenceDialog absence={absence()} admin={admin} summary="Lunes" onClose={vi.fn()} onCancelled={done}/>);return done};

  it('cancels it and says so to whoever opened the dialog',async()=>{
    const api=server({'DELETE /absences/10':{status:204}});
    const done=open(false);
    await user.click(button('Anular ausencia'));
    await waitFor(()=>expect(done).toHaveBeenCalledOnce());
    expect(api.calls).toHaveLength(1);
  });
  it('lets an administrator correct the duty that prevents it, and then cancels',async()=>{
    const api=server({'DELETE /absences/10':[refusal,{status:204}],'GET /assignments?ids=31':{body:[duty()]},'POST /assignments/31/annul':{body:{}}});
    const done=open(true);
    await user.click(button('Anular ausencia'));
    await user.type(await screen.findByLabelText(/^Motivo/),'No vino');
    await user.click(button('Corregir'));
    await waitFor(()=>expect(done).toHaveBeenCalledOnce());
    expect(api.sent('POST')[0].body).toEqual({annulled_reason:'NOT_PERFORMED',reason:'No vino'});
    expect(api.sent('DELETE')).toHaveLength(2);
  });
  it('only tells a teacher why it is refused',async()=>{
    const api=server({'DELETE /absences/10':refusal});
    const done=open(false);
    await user.click(button('Anular ausencia'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Tiene una guardia');
    expect(screen.queryByLabelText(/^Motivo/)).toBeNull();
    expect(api.calls).toHaveLength(1);expect(done).not.toHaveBeenCalled();
  });
});

describe('resolving duties',()=>{
  const open=(ids=[31])=>{const done=vi.fn();render(<ResolveDuties assignmentIds={ids} onResolved={done}/>);return done};

  it('releases an imported duty to come, adjusting the load if asked',async()=>{
    const api=server({'GET /assignments?ids=31':{body:[duty({mode:'LEGACY',status:'ASSIGNED',ended:false,resolution:'RELEASE',adjustable:true})]},'POST /assignments/31/release':{body:{}}});
    const done=open();
    await user.type(await screen.findByLabelText(/^Motivo/),'Error');
    await user.type(screen.getByLabelText(/^Ajuste de carga/),'-1,5');
    await user.click(button('Liberar'));
    await waitFor(()=>expect(done).toHaveBeenCalledOnce());
    expect(api.sent('POST')[0].body).toEqual({reason:'Error',load_adjustment:-1.5});
  });
  it.each(['0','abc'])('does not accept %s as an adjustment',async(amount)=>{
    server({'GET /assignments?ids=31':{body:[duty({adjustable:true})]}});
    open();
    await user.type(await screen.findByLabelText(/^Motivo/),'Error');
    expect(button('Corregir')).toBeEnabled();
    await user.type(screen.getByLabelText(/^Ajuste de carga/),amount);
    expect(button('Corregir')).toBeDisabled();
  });
  it('needs a reason, and does not offer an adjustment for a duty that already returns its load',async()=>{
    server({'GET /assignments?ids=31':{body:[duty()]}});
    open();
    await screen.findByLabelText(/^Motivo/);
    expect(button('Corregir')).toBeDisabled();
    expect(screen.queryByLabelText(/^Ajuste de carga/)).toBeNull();
  });
  it('stays there with the reason when the server refuses',async()=>{
    server({'GET /assignments?ids=31':{body:[duty()]},'POST /assignments/31/annul':{status:409,body:{detail:'Curso cerrado'}}});
    const done=open();
    await user.type(await screen.findByLabelText(/^Motivo/),'No vino');
    await user.click(button('Corregir'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Curso cerrado');
    expect(screen.getByLabelText(/^Motivo/)).toHaveValue('No vino');
    expect(done).not.toHaveBeenCalled();
  });
  it('goes on when somebody already corrected them',async()=>{
    server({'GET /assignments?ids=31':{body:[duty({status:'ANNULLED',resolution:null})]}});
    const done=open();
    await user.click(await screen.findByRole('button',{name:'Continuar'}));
    expect(done).toHaveBeenCalledOnce();
  });
});

describe('the duty of an ended session',()=>{
  const open=()=>render(<DutyDialog absence={absence({date:PAST})} summary="Lunes" onClose={vi.fn()} onChanged={vi.fn()}/>);

  it('can be confirmed, without obliging anybody to',async()=>{
    const api=server({'GET /assignments?absence_id=10':{body:[duty({id:30,status:'ANNULLED'}),duty()]},'GET /assignments?ids=31':{body:[duty()]},
      'POST /assignments/31/confirm':{body:duty({completion_evidence:'ADMIN_CONFIRMED'})}});
    open();
    await user.click(await screen.findByRole('button',{name:'Confirmar que se hizo'}));
    expect(await screen.findByText('Confirmada por la administración.')).toBeInTheDocument();
    expect(screen.queryByRole('button',{name:'Confirmar que se hizo'})).toBeNull();
    expect(api.sent('POST')).toHaveLength(1);
  });
  it('says when there is none left',async()=>{
    server({'GET /assignments?absence_id=10':{body:[duty({status:'ANNULLED'})]}});
    open();
    expect(await screen.findByText(/ya no tiene ninguna guardia vigente/)).toBeInTheDocument();
  });
});

describe('editing an absence as an administrator',()=>{
  const open=(date?:string)=>{const saved=vi.fn();render(<AdminEditAbsenceDialog absence={absence(date?{date}:{})} teachers={teachers} slots={slots} groups={[]} classrooms={[]} onClose={vi.fn()} onSaved={saved}/>);return saved};
  const statuses=(date:string)=>({[`GET /sessions/${date}/1/teachers-status`]:{body:teachers.map(t=>({...t,status:'GUARD'}))}});
  const choose=async(name:string)=>{await user.click(screen.getByLabelText('Profesor/a sustituto/a'));await user.click(await screen.findByRole('option',{name:new RegExp(name)}))};

  it('asks for a reason to change who covered an ended session, and sends it',async()=>{
    const api=server({...statuses(PAST),'PUT /absences/10':{body:{}}});
    const saved=open(PAST);
    expect(screen.queryByLabelText(/^Motivo de la corrección/)).toBeNull();
    await choose('Docente 3');
    await user.click(button('Guardar cambios'));
    expect(await screen.findByText('Indica el motivo de la corrección.')).toBeInTheDocument();
    expect(api.sent('PUT')).toHaveLength(0);
    await user.type(screen.getByLabelText(/^Motivo de la corrección/),'Fue otro');
    await user.click(button('Guardar cambios'));
    await waitFor(()=>expect(saved).toHaveBeenCalledOnce());
    expect(api.sent('PUT')[0].body).toMatchObject({substitute_id:3,reason:'Fue otro',date:PAST,timeslot_id:1});
  });
  it('does not ask for it when only the task changes, or the session is to come',async()=>{
    const api=server({...statuses(PAST),'PUT /absences/10':{body:{}}});
    const saved=open(PAST);
    await user.type(screen.getByLabelText(/^Tarea/),' más');
    await user.click(button('Guardar cambios'));
    await waitFor(()=>expect(saved).toHaveBeenCalledOnce());
    expect(api.sent('PUT')[0].body).toMatchObject({substitute_id:2,reason:null,task_left:'Leer más'});
  });
  it('offers to correct the duties that prevent the change, and repeats it',async()=>{
    const api=server({...statuses('2099-09-07'),'PUT /absences/10':[refusal,{body:{}}],'GET /assignments?ids=31':{body:[duty()]},'POST /assignments/31/annul':{body:{}}});
    const saved=open();
    await choose('Docente 3');
    await user.click(button('Guardar cambios'));
    await user.type(await screen.findByLabelText(/^Motivo/),'No vino');
    await user.click(button('Corregir'));
    await waitFor(()=>expect(saved).toHaveBeenCalledOnce());
    expect(api.sent('PUT')).toHaveLength(2);
  });
});
