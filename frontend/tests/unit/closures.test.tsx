import {act,fireEvent,render,screen,waitFor} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {describe,expect,it} from 'vitest';
import {HallwayToday} from '../../src/components/HallwayToday';
import {Closures} from '../../src/pages/Closures';
import {Hallway} from '../../src/pages/Hallway';
import {duty,FUTURE,PAST,slots,teachers} from './fixtures';
import {server} from './server';

const user=userEvent.setup();
const closure=(over={})=>({id:5,date:FUTURE,reason:'Festivo local',...over});

describe('the days without class (017)',()=>{
  const fill=async(label:RegExp,value:string)=>{await user.type(await screen.findByLabelText(label),value)};

  it('marks a range with its reason and shows it',async()=>{
    const api=server({'GET /school-closures':[{body:[]},{body:[]},{body:[closure(),closure({id:6,date:'2099-09-08'})]}],'POST /school-closures':{status:201,body:[closure(),closure({id:6})]}});
    render(<Closures/>);
    expect(await screen.findByText('No hay días sin clase marcados.')).toBeInTheDocument();
    expect(screen.getByRole('button',{name:'Marcar'})).toBeDisabled();
    await fill(/^Desde/,FUTURE);await fill(/^Hasta/,'2099-09-08');await fill(/^Motivo/,'Festivo local');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText('Marcados 2 días sin clase.')).toBeInTheDocument();
    expect(screen.getAllByText('Festivo local')).toHaveLength(2);
    expect(api.sent('POST')[0].body).toEqual({starts_on:FUTURE,ends_on:'2099-09-08',reason:'Festivo local'});
  });
  it('says which days were already marked and keep their reason (V-08)',async()=>{
    server({'GET /school-closures':{body:[closure()]},'POST /school-closures':[{status:201,body:[closure()]},{status:201,body:[closure(),closure({id:6,date:'2099-09-08',reason:'Obras'})]}]});
    render(<Closures/>);
    await fill(/^Desde/,FUTURE);await fill(/^Motivo/,'Obras');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText(/^Ya estaban marcados y conservan su motivo: .*\(Festivo local\)/)).toBeInTheDocument();
    await fill(/^Desde/,FUTURE);await fill(/^Hasta/,'2099-09-08');await fill(/^Motivo/,' Obras ');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText(/^Día marcado como día sin clase\. Ya estaban marcados .*\(Festivo local\)\. Para cambiarlo/)).toBeInTheDocument();
  });
  it('does not count as marked a day that already had that same reason',async()=>{
    server({'GET /school-closures':{body:[closure()]},'POST /school-closures':[{status:201,body:[closure()]},{status:201,body:[closure(),closure({id:6,date:'2099-09-08'})]}]});
    render(<Closures/>);
    await screen.findByText('Festivo local');
    await fill(/^Desde/,FUTURE);await fill(/^Motivo/,'Festivo local');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText(/^Ya estaban marcados y conservan su motivo/)).toBeInTheDocument();
    await fill(/^Desde/,FUTURE);await fill(/^Hasta/,'2099-09-08');await fill(/^Motivo/,'Festivo local');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText(/^Día marcado como día sin clase\. Ya estaban marcados/)).toBeInTheDocument();
  });
  it('does not count as marked a day someone else marked, with that same reason, after the page was opened',async()=>{
    const api=server({'GET /school-closures':[{body:[]},{body:[closure()]}],'POST /school-closures':{status:201,body:[closure(),closure({id:6,date:'2099-09-08'})]}});
    render(<Closures/>);
    expect(await screen.findByText('No hay días sin clase marcados.')).toBeInTheDocument();
    await fill(/^Desde/,FUTURE);await fill(/^Hasta/,'2099-09-08');await fill(/^Motivo/,'Festivo local');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText(/^Día marcado como día sin clase\. Ya estaban marcados y conservan su motivo: .*\(Festivo local\)/)).toBeInTheDocument();
    expect(api.sent('POST')).toHaveLength(1);
  });
  it('does not mark anything if the list cannot be read again',async()=>{
    const api=server({'GET /school-closures':[{body:[]},{status:500,body:{detail:'No disponible'}}]});
    render(<Closures/>);
    await fill(/^Desde/,FUTURE);await fill(/^Motivo/,'Festivo');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText(/No disponible/)).toBeInTheDocument();
    expect(api.sent('POST')).toHaveLength(0);
    expect(screen.getByLabelText(/^Motivo/)).toHaveValue('Festivo');
  });
  it('does not send a range that ends before it starts or is too long',async()=>{
    server({'GET /school-closures':{body:[]}});
    render(<Closures/>);
    await fill(/^Desde/,FUTURE);await fill(/^Motivo/,'Obras');await fill(/^Hasta/,PAST);
    expect(screen.getByText('Es anterior a «Desde»')).toBeInTheDocument();
    expect(screen.getByRole('button',{name:'Marcar'})).toBeDisabled();
    await user.clear(screen.getByLabelText(/^Hasta/));await fill(/^Hasta/,'2100-06-30');
    expect(screen.getByText('Como mucho, 120 días')).toBeInTheDocument();
  });
  it('says why a day cannot be marked and keeps what was written',async()=>{
    server({'GET /school-closures':{body:[]},'POST /school-closures':{status:409,body:{detail:'Hay ausencias o guardias de pasillo en estos días',code:'day_has_activity'}}});
    render(<Closures/>);
    await fill(/^Desde/,FUTURE);await fill(/^Motivo/,'Festivo');
    await user.click(screen.getByRole('button',{name:'Marcar'}));
    expect(await screen.findByText(/Hay ausencias o guardias/)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Motivo/)).toHaveValue('Festivo');
  });
  it('removes one still to come, never a past one',async()=>{
    const api=server({'GET /school-closures':[{body:[closure({id:4,date:PAST}),closure()]},{body:[closure({id:4,date:PAST})]}],'DELETE /school-closures/5':{status:204}});
    render(<Closures/>);
    expect(await screen.findByText(/Ya pasados: 7\/9\/2020 \(Festivo local\)/)).toBeInTheDocument();
    await user.click(screen.getByRole('button',{name:/^Quitar/}));
    expect(await screen.findByText(/vuelve a tener clase/)).toBeInTheDocument();
    expect(api.sent('DELETE')).toHaveLength(1);
  });
});

describe('the corridors of a day without class',()=>{
  const roster=(over={},duties:object[]=[])=>({date:FUTURE,closed_reason:null,posts:[{post:'GROUND',label:'Planta baja'}],pending_count:0,duties,...over});
  const post=(over={})=>({id:1,date:FUTURE,timeslot_id:1,post:'GROUND',label:'Planta baja',teacher_id:2,generated:true,cancelled:false,...over});
  const open=async(answers:object|object[],more={})=>{
    const today=/^GET \/hallway-duties\?day=/,api=server(new Proxy({[`GET /hallway-duties?day=${FUTURE}`]:answers,...more} as any,{get:(t,k)=>typeof k==='string'&&today.test(k)&&!(k in t)?{body:roster()}:t[k as string]}));
    render(<Hallway admin teachers={teachers} slots={slots}/>);
    const day=await screen.findByLabelText('Día');await user.clear(day);await user.type(day,FUTURE);
    return api;
  };

  it('says why there are none and offers nothing',async()=>{
    await open({body:roster({closed_reason:'Festivo local'})});
    expect(await screen.findByText('Ese día no hay clase: Festivo local.')).toBeInTheDocument();
    expect(screen.queryByRole('button',{name:/pasillo/})).toBeNull();
  });
  it('cancels those of the day after confirming it',async()=>{
    const api=await open([{body:roster({},[post()])},{body:roster({},[post({teacher_id:null,cancelled:true})])}],{[`DELETE /hallway-duties?day=${FUTURE}`]:{status:204}});
    await user.click(await screen.findByRole('button',{name:'Anular los pasillos del día'}));
    expect(api.sent('DELETE')).toHaveLength(0);
    await user.click(screen.getByRole('button',{name:'Anular pasillos'}));
    expect(await screen.findByText('Anulado')).toBeInTheDocument();
    expect(screen.queryByText('Sin cubrir')).toBeNull();
    expect(screen.getByText('Anuladas')).toBeInTheDocument();
    await waitFor(()=>expect(screen.queryByRole('button',{name:'Anular los pasillos del día'})).toBeNull());
  });
  it('offers to correct the duty that prevents it, and goes on',async()=>{
    const api=await open([{body:roster({},[post()])},{body:roster()}],{[`DELETE /hallway-duties?day=${FUTURE}`]:[{status:409,body:{detail:'Hay asignaciones importadas',assignment_ids:[31]}},{status:204}],
      'GET /assignments?ids=31':{body:[duty({ended:false,resolution:'RELEASE'})]},'POST /assignments/31/release':{status:204}});
    await user.click(await screen.findByRole('button',{name:'Anular los pasillos del día'}));
    await user.click(screen.getByRole('button',{name:'Anular pasillos'}));
    await user.type(await screen.findByLabelText(/^Motivo/),'Festivo');
    await user.click(screen.getByRole('button',{name:'Liberar'}));
    await waitFor(()=>expect(api.sent('DELETE')).toHaveLength(2));
  });
  it('offers to cover a post left empty after generating the day',async()=>{
    const api=await open([{body:roster({},[post({teacher_id:null})])},{body:roster({},[post()])}],{[`POST /hallway-duties/generate?day=${FUTURE}`]:{body:{}}});
    await user.click(await screen.findByRole('button',{name:'Cubrir los puestos vacíos'}));
    expect(await screen.findByText('Todo cubierto')).toBeInTheDocument();
    expect(api.sent('POST')).toHaveLength(1);
    expect(screen.queryByRole('button',{name:'Cubrir los puestos vacíos'})).toBeNull();
  });
  it('ignores the late answer of a day no longer chosen',async()=>{
    let late:(r:Response)=>void=()=>{};
    const json=(body:object)=>new Response(JSON.stringify(body),{status:200,headers:{'Content-Type':'application/json'}});
    const real=globalThis.fetch;
    globalThis.fetch=((url:any)=>String(url).endsWith(FUTURE)?Promise.resolve(json(roster({closed_reason:'Festivo local'}))):new Promise<Response>(r=>{late=r})) as any;
    try{
      render(<Hallway admin teachers={teachers} slots={slots}/>);
      fireEvent.change(screen.getByLabelText('Día'),{target:{value:FUTURE}});
      await screen.findByText('Ese día no hay clase: Festivo local.');
      await act(async()=>{late(json(roster({},[post()])));await new Promise(r=>setTimeout(r,20))});
      expect(screen.getByText('Ese día no hay clase: Festivo local.')).toBeInTheDocument();
      expect(screen.queryByRole('button',{name:'Anular los pasillos del día'})).toBeNull();
    }finally{globalThis.fetch=real}
  });
  it('is said in the summary of today',()=>{
    render(<HallwayToday day={FUTURE} closedReason="Festivo local" duties={[]} teachers={teachers} slots={slots} onGenerated={()=>{}}/>);
    expect(screen.getByText('Hoy no hay clase: Festivo local.')).toBeInTheDocument();
  });
});
