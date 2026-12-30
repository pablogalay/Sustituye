import {expect,test} from '@playwright/test';
import type {APIRequestContext,Locator,Page} from '@playwright/test';

/* One test for each feature of the version before the permanent history (commit 5e43461), runnable
   against that version and against the current one, with the data of regression.sql:

     E2E_VERSION  anterior | nueva (default). Where they differ on purpose, the branch says which decision.
     E2E_SYNC     fake (default): the service of fakes.py. none: the real one, without EducaMadrid account.
     E2E_MAIL     fake (default) | none: the API has no mail server.
     E2E_SHOTS    folder for a picture of every screen; only with synthetic data.

   run.py launches it for the current version; for another one, point E2E_WEB at it. */
const old=process.env.E2E_VERSION==='anterior';
const mail=process.env.E2E_MAIL!=='none';
const ADMIN={email:process.env.E2E_ADMIN_EMAIL!,password:process.env.E2E_ADMIN_PASSWORD!};
const PASSWORD='Clave-sintetica-1';
const A='Ana Regresión-A',B='Bruno Regresión-B',C='Carla Regresión-C',D='Dora Regresión-D',E='Elio Regresión-E',F='Fran Regresión-F';

const madrid=()=>new Date(new Date().toLocaleString('sv-SE',{timeZone:'Europe/Madrid'}).replace(' ','T')+'Z');
const iso=(d:Date)=>d.toISOString().slice(0,10);
// n-th school day after today, or before it if negative. Each test has its own: they do not interfere.
const schoolDay=(n:number)=>{const d=madrid();for(let left=Math.abs(n);left>0;){d.setUTCDate(d.getUTCDate()+Math.sign(n));if(![0,6].includes(d.getUTCDay()))left--}return iso(d)};
const spanish=(day:string)=>{const [y,m,d]=day.split('-').map(Number);return `${d}/${m}/${y}`};
const typed=(day:string)=>{const [y,m,d]=day.split('-');return m+d+y};

type Row={id:number;date:string;absent_teacher_id:number;substitute_teacher_id:number|null;class_group_name:string;task_left:string};
let http:APIRequestContext,headers:Record<string,string>,first:number,second:number;
const ids:Record<string,number>={};
const slotId:Record<string,number>={};
const DAYS=['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];

const token=async(who:{email:string;password:string})=>(await (await http.post('/api/auth/login',{data:who})).json()).access_token as string;
const get=async(path:string)=>{const r=await http.get('/api'+path,{headers});expect(r.status(),path).toBe(200);return r.json()};
const slotOf=(day:string,period:number)=>slotId[DAYS[new Date(day+'T12:00:00Z').getUTCDay()]+period];
const absence=async(who:string,day:string,group:string,period=first):Promise<Row>=>{
  const r=await http.post('/api/absences',{headers,data:{date:day,timeslot_id:slotOf(day,period),absent_teacher_id:ids[who],class_group:group,classroom:'B-1',task_left:'Tarea sintética',observations:''}});
  expect(r.status(),await r.text()).toBe(201);return r.json();
};
// The administrator gives a covered absence to somebody else, as the edit dialog does.
const give=async(a:any,who:string)=>{
  const r=await http.put('/api/absences/'+a.id,{headers,data:{date:a.date,timeslot_id:a.timeslot_id,class_group:a.class_group_name,classroom:'B-1',task_left:a.task_left,observations:null,substitute_id:ids[who]}});
  expect(r.status(),await r.text()).toBe(200);
};
const rowsOf=async(group:string):Promise<Row[]>=>(await get('/absences')).filter((a:Row)=>a.class_group_name===group);
const nameOf=(id:number|null)=>Object.keys(ids).find(n=>ids[n]===id);

test.describe.configure({mode:'default'});
test.beforeAll(async({playwright})=>{
  http=await playwright.request.newContext({baseURL:process.env.E2E_WEB});
  headers={Authorization:'Bearer '+await token(ADMIN)};
  for(const t of await get('/teachers')) if(/^Regresión-[A-F]$/.test(t.last_name)) ids[`${t.first_name} ${t.last_name}`]=t.id;
  const slots=await get('/timeslots');
  second=Math.max(...slots.map((s:any)=>s.period_number));first=second-1;
  for(const s of slots) slotId[s.weekday+s.period_number]=s.id;
  expect(Object.keys(ids)).toHaveLength(6);
});
test.afterAll(async()=>{await http.dispose()});

let crashes:string[];
test.beforeEach(({page})=>{crashes=[];page.on('pageerror',e=>crashes.push(e.message))});
test.afterEach(()=>{expect(crashes).toEqual([])});

const enter=async(page:Page,who=ADMIN)=>{
  await page.goto('/');
  await page.getByLabel('Correo electrónico').fill(who.email);
  await page.getByLabel('Contraseña').fill(who.password);
  await page.getByRole('button',{name:'Acceder'}).click();
  await expect(page.getByRole('button',{name:'Comunicar ausencia',exact:true})).toBeVisible();
};
const menu=(page:Page,name:string)=>page.getByRole('button',{name,exact:true}).first().click();
const shot=async(page:Page,name:string)=>{if(process.env.E2E_SHOTS){await page.waitForTimeout(400);await page.screenshot({path:`${process.env.E2E_SHOTS}/${name}.png`,fullPage:true})}};
// The innermost block with that text and that control.
const block=(page:Page,text:string,control:Locator)=>page.locator('main div').filter({hasText:text}).filter({has:control}).last();
const EDIT='Editar ausencia (fecha, sesión, grupo, aula, tarea y sustituto/a)',ASSIGN='Asignar sustituto/a manualmente';
const card=(page:Page,group:string)=>block(page,group,page.getByRole('button',{name:EDIT}));
const account=(page:Page,name:string)=>block(page,name,page.getByRole('button',{name:'Guardar peso'}));
const pick=async(page:Page,name:string)=>{const box=page.getByRole('dialog').getByLabel('Profesor/a sustituto/a');await box.fill(name);await page.getByRole('option',{name:new RegExp('^'+name)}).click()};
const setDate=async(page:Page,scope:Page|Locator,day:string)=>{await scope.getByLabel('Fecha').click();await page.keyboard.press('Control+A');await page.keyboard.type(typed(day))};
const report=async(page:Page,day:string,group:string,who?:string)=>{
  await menu(page,'Comunicar ausencia');
  await setDate(page,page,day);
  await page.getByRole('combobox').nth(0).click();
  await page.getByRole('option',{name:new RegExp(`^${first}ª sesión \\(21:00`)}).click();
  if(who){await page.getByRole('combobox').nth(1).click();await page.getByRole('option',{name:who}).click()}
  await page.getByLabel('Grupo').fill(group);
  await page.getByRole('textbox',{name:/^Aula/}).fill('B-204');
  await page.getByLabel('Tarea o instrucciones').fill('Tarea sintética');
  await page.getByLabel('Observaciones').fill('Observación sintética');
};
const ASSIGNED='Ausencia registrada y sustitución asignada correctamente.',UNCOVERED='Ausencia registrada, pero todavía no hay una persona disponible para cubrirla.';

test('F01 acceso: credenciales, sesión y salida',async({page})=>{
  await page.goto('/');
  await expect(page.getByText('Bienvenido/a')).toBeVisible();
  await shot(page,'01-acceso');
  await page.getByLabel('Correo electrónico').fill(ADMIN.email);
  await page.getByLabel('Contraseña').fill('no-es-esta');
  await page.getByRole('button',{name:'Acceder'}).click();
  await expect(page.getByRole('alert')).toBeVisible();
  await enter(page);
  await expect(page.getByRole('heading',{name:'Resumen del día',level:4})).toBeVisible();
  await page.reload();
  await expect(page.getByRole('heading',{name:'Resumen del día',level:4})).toBeVisible();
  await page.getByRole('button',{name:'Cerrar sesión'}).click();
  await expect(page.getByText('Bienvenido/a')).toBeVisible();
});

test('F02 navegación de la administración, también en el móvil',async({page})=>{
  await enter(page);
  const screens:[string,string][]=[['Resumen','Resumen del día'],['Profesorado','Equipo docente'],['Disponibilidad','Disponibilidad'],['Comunicar ausencia','Comunicar ausencia'],
    ['Sustituciones','Sustituciones'],['Guardias de pasillo','Guardias de pasillo'],['Historial','Historial'],['Estadísticas','Estadísticas'],['Registro de correos','Registro de correos']];
  if(!old) screens.push(['Días sin clase','Días sin clase']);  // Q9
  for(const [entry,title] of screens){await menu(page,entry);await expect(page.getByRole('heading',{name:title,level:4})).toBeVisible()}
  await page.setViewportSize({width:390,height:800});
  await page.getByRole('button',{name:'Abrir navegación'}).click();
  await shot(page,'02-menu-movil');
  await menu(page,'Historial');
  await expect(page.getByRole('heading',{name:'Historial',level:4})).toBeVisible();
});

test('F03 resumen del día: ausencias y pasillos de hoy',async({page})=>{
  const now=madrid();
  test.skip([0,6].includes(now.getUTCDay())||now.getUTCHours()>=20,'hoy no quedan sesiones de la prueba');
  await absence(A,iso(now),'G-F03');
  await enter(page);
  for(const label of ['Ausencias hoy','Con sustitución','Pendientes']) await expect(page.getByText(label,{exact:true})).toBeVisible();
  await expect(page.locator('main div').filter({hasText:/21:00–21:55Ausencia comunicada/}).filter({hasText:'Cubierta'}).last()).toBeVisible();
  const line=page.getByRole('row',{name:/^22:00–22:55/});
  // Reading never staffs the corridors any more: whoever manages them does, or the daily job (D-20).
  if(!old&&await line.getByText('Sin generar').count()){await expect(line.getByText('Sin generar')).toHaveCount(3);await page.getByRole('button',{name:'Generar guardias de pasillo'}).click()}
  await expect(line.getByText(/^(Bruno|Carla|Dora) Regresión-[BCD]$/)).toHaveCount(3);
  await expect(page.getByRole('row',{name:/^21:00–21:55/}).getByText(/Regresión-/)).toHaveCount(2);
  await shot(page,'03-resumen');
});

test('F04 sincronizar EducaMadrid desde el resumen',async({page})=>{
  await enter(page);
  await page.getByRole('button',{name:'Sincronizar ahora'}).click();
  if(process.env.E2E_SYNC==='none') return expect(page.getByText(/La sincronización ha fallado\./)).toBeVisible({timeout:50_000});
  await expect(page.getByText('Se han descargado 3 respuestas (2 completadas). Se importaron 1 sustituciones nuevas. 1 se quedaron pendientes de revisión.')).toBeVisible();
  if(!old) await expect(page.getByText('Respuestas pendientes de revisión (1)')).toBeVisible();  // D-19
  await shot(page,'04-sincronizacion');
});

test('F05 profesorado: alta, peso, contraseña y baja',async({page})=>{
  await enter(page);await menu(page,'Profesorado');
  const add=page.getByRole('button',{name:'Añadir',exact:true});
  await expect(add).toBeDisabled();
  await page.getByLabel('Nombre',{exact:true}).fill('Nora');
  await page.getByLabel('Apellidos').fill('Regresión-N');
  await page.getByLabel('Correo electrónico').fill('regresion.n@example.test');
  await page.getByLabel('Contraseña',{exact:true}).fill(PASSWORD);
  await add.click();
  await expect(page.getByText('Profesor añadido correctamente.')).toBeVisible();
  const nora=account(page,'Nora Regresión-N');
  await nora.getByLabel('Peso de guardia').fill('1.5');
  await nora.getByRole('button',{name:'Guardar peso'}).click();
  await expect(page.getByText('Peso de guardia actualizado para Nora.')).toBeVisible();
  await expect(nora.getByText('Peso 1.5')).toBeVisible();
  await nora.getByLabel('Nueva contraseña').fill(PASSWORD+'-bis');
  await nora.getByRole('button',{name:'Actualizar'}).click();
  await expect(page.getByText('Contraseña actualizada para Nora.')).toBeVisible();
  await shot(page,'05-profesorado');
  expect((await http.post('/api/auth/login',{data:{email:'regresion.n@example.test',password:PASSWORD}})).status()).toBe(401);
  expect((await http.post('/api/auth/login',{data:{email:'regresion.n@example.test',password:PASSWORD+'-bis'}})).status()).toBe(200);
  await nora.getByRole('button',{name:'Eliminar profesor'}).click();
  await expect(page.getByText('Profesor eliminado correctamente.')).toBeVisible();
  await expect(page.getByText('Nora Regresión-N')).toHaveCount(0);
});

test('F06 profesorado: no se elimina a quien tiene ausencias o sustituciones',async({page})=>{
  const {substitute_teacher_id}=await absence(A,schoolDay(2),'G-F06');
  await enter(page);await menu(page,'Profesorado');
  for(const who of [A,nameOf(substitute_teacher_id)!]){
    await account(page,who).getByRole('button',{name:'Eliminar profesor'}).click();
    await expect(page.getByText('No se puede eliminar este profesor porque tiene ausencias o sustituciones asociadas')).toBeVisible();
    await expect(page.getByText(who)).toBeVisible();
  }
});

test('F07 disponibilidad: guardia, apoyo y ninguna',async({page})=>{
  await enter(page);await menu(page,'Disponibilidad');
  const cell=page.getByLabel('Regresión-E Monday sesión 21:00–21:55');
  for(const value of ['GUARD','SUPPORT','']){
    await cell.selectOption(value);
    await expect(cell).toBeEnabled();
    await expect.poll(async()=>(await get('/availability')).find((x:any)=>x.teacher_id===ids[E]&&x.timeslot_id===slotId['Monday'+first])?.duty_type??'').toBe(value);
    await expect(cell).toHaveValue(value);
  }
  await shot(page,'07-disponibilidad');
});

test('F08 comunicar una ausencia: sustituto, grupo y aula nuevos, y correo',async({page})=>{
  const day=schoolDay(3);
  await enter(page);await report(page,day,'G-F08',A);
  await shot(page,'08-comunicar-ausencia');
  await page.getByRole('button',{name:'Registrar ausencia'}).click();
  await expect(page.getByText(ASSIGNED)).toBeVisible();
  await menu(page,'Sustituciones');
  const row=card(page,'G-F08 · B-204');
  await expect(row.getByText(/^Sustituye: (Bruno|Carla) Regresión-[BC]$/)).toBeVisible();
  for(const text of [`${spanish(day)} · Tarea sintética`,'Observación sintética',`Ausencia de ${A}`,'Asignada']) await expect(row.getByText(text,{exact:true})).toBeVisible();
  await shot(page,'08-sustituciones');
  expect((await get('/groups')).some((g:any)=>g.name==='G-F08')).toBe(true);
  expect((await get('/classrooms')).some((c:any)=>c.name==='B-204')).toBe(true);
  if(!mail) return;
  const [{substitute_teacher_id}]=await rowsOf('G-F08');
  await menu(page,'Registro de correos');
  const sent=page.getByRole('row').nth(1);
  await expect(sent).toContainText(substitute_teacher_id===ids[B]?'regresion.b@example.test':'regresion.c@example.test');
  await expect(sent).toContainText('[NUEVA ASIGNACIÓN]');
  await expect(sent).toContainText('Enviado');
  await shot(page,'08-registro-de-correos');
});

test('F09 comunicar una ausencia sin nadie libre: queda pendiente',async({page})=>{
  const day=schoolDay(4);
  for(const who of [B,C,D]) await absence(who,day,'G-F09-'+who[0]);
  await enter(page);await report(page,day,'G-F09',A);
  await page.getByRole('button',{name:'Registrar ausencia'}).click();
  await expect(page.getByText(UNCOVERED)).toBeVisible();
  await menu(page,'Sustituciones');
  await expect(card(page,'G-F09 · B-204').getByText('Pendiente',{exact:true})).toBeVisible();
});

test('F10 editar una ausencia: grupo, aula, tarea y observaciones',async({page})=>{
  await absence(A,schoolDay(5),'G-F10');
  await enter(page);await menu(page,'Sustituciones');
  await card(page,'G-F10').getByRole('button',{name:EDIT}).click();
  const dialog=page.getByRole('dialog');
  await dialog.getByLabel('Grupo').fill('G-F10-bis');await dialog.getByRole('textbox',{name:/^Aula/}).fill('C-3');
  await dialog.getByLabel('Tarea o instrucciones').fill('Otra tarea');await dialog.getByLabel('Observaciones').fill('Otra observación');
  await shot(page,'10-editar-ausencia');
  await dialog.getByRole('button',{name:'Guardar cambios'}).click();
  await expect(page.getByText('Ausencia actualizada correctamente.')).toBeVisible();
  const row=card(page,'G-F10-bis · C-3');
  await expect(row.getByText(/Otra tarea$/)).toBeVisible();
  await expect(row.getByText('Otra observación')).toBeVisible();
});

test('F11 editar una ausencia: fecha y sesión',async({page})=>{
  const before=await absence(A,schoolDay(6),'G-F11'),day=schoolDay(7);
  await enter(page);await menu(page,'Sustituciones');
  await card(page,'G-F11').getByRole('button',{name:EDIT}).click();
  const dialog=page.getByRole('dialog');
  await setDate(page,dialog,day);
  await dialog.getByRole('combobox').first().click();
  await page.getByRole('option',{name:new RegExp(`^${second}ª sesión \\(22:00`)}).click();
  await dialog.getByRole('button',{name:'Guardar cambios'}).click();
  await expect(page.getByText('Ausencia actualizada correctamente.')).toBeVisible();
  const row=card(page,'G-F11');
  await expect(row.getByText(`${spanish(day)} · Tarea sintética`)).toBeVisible();
  await expect(row.getByText(/22:00–22:55/)).toBeVisible();
  const [after,...others]=await rowsOf('G-F11');
  expect(others).toEqual([]);
  expect(after.substitute_teacher_id).toBe(before.substitute_teacher_id);
  expect(after.id===before.id).toBe(old);  // D-03: another absence, linked with the one it replaces
});

test('F12 cambiar el sustituto, dejarla pendiente, asignar y forzar',async({page})=>{
  const {substitute_teacher_id}=await absence(A,schoolDay(8),'G-F12');
  const other=substitute_teacher_id===ids[B]?C:B;
  await enter(page);await menu(page,'Sustituciones');
  const row=card(page,'G-F12'),save=page.getByRole('dialog').getByRole('button',{name:'Guardar cambios'});
  await row.getByRole('button',{name:EDIT}).click();
  await pick(page,other);await save.click();
  await expect(row.getByText(`Sustituye: ${other}`)).toBeVisible();
  await row.getByRole('button',{name:EDIT}).click();
  await page.getByRole('dialog').getByLabel('Profesor/a sustituto/a').fill('');await save.click();
  await expect(row.getByText('Pendiente',{exact:true})).toBeVisible();
  await row.getByRole('button',{name:ASSIGN}).click();
  await expect(page.getByRole('dialog').getByRole('button',{name:'Asignar'})).toBeDisabled();
  await pick(page,D);
  await shot(page,'12-asignar');
  await page.getByRole('dialog').getByRole('button',{name:'Asignar'}).click();
  await expect(page.getByText('Sustitución asignada correctamente.')).toBeVisible();
  await expect(row.getByText(`Sustituye: ${D}`)).toBeVisible();
  await row.getByRole('button',{name:EDIT}).click();
  await page.getByRole('dialog').getByLabel('Profesor/a sustituto/a').fill('');await save.click();
  await row.getByRole('button',{name:ASSIGN}).click();
  await pick(page,E);
  await expect(page.getByText(/Estás asignando a un profesor que no tiene guardia/)).toBeVisible();
  await shot(page,'12-forzar');
  await page.getByRole('dialog').getByRole('button',{name:'Forzar asignación'}).click();
  await expect(row.getByText(`Sustituye: ${E}`)).toBeVisible();
});

test('F13 retirar una ausencia: sale de la lista y se avisa a quien la cubría',async({page})=>{
  const {id}=await absence(A,schoolDay(9),'G-F13');
  await enter(page);await menu(page,'Sustituciones');
  const row=card(page,'G-F13');
  if(old) await row.getByRole('button',{name:'Eliminar'}).click();
  else {  // D-04, DT-17: cancelled, with a confirmation, and kept
    await row.getByRole('button',{name:'Anular'}).click();
    await shot(page,'13-anular');
    await page.getByRole('dialog').getByRole('button',{name:'Anular ausencia'}).click();
  }
  await expect(page.getByText(old?'Sustitución eliminada correctamente.':'Ausencia anulada correctamente.')).toBeVisible();
  await expect(page.getByText('G-F13 ·')).toHaveCount(0);
  expect((await get('/absences')).some((a:Row)=>a.id===id)).toBe(false);
  if(mail) expect((await get('/admin/email-logs'))[0].subject).toMatch(/CANCELA|ANULA/);
});

test('F14 quien iba a cubrir comunica su ausencia: la guardia pasa a otra persona',async({page})=>{
  const day=schoolDay(10),{substitute_teacher_id}=await absence(A,day,'G-F14');
  const busy=nameOf(substitute_teacher_id)!,free=busy===B?C:B;
  await enter(page);await report(page,day,'G-F14-bis',busy);
  await page.getByRole('button',{name:'Registrar ausencia'}).click();
  await expect(page.getByText(ASSIGNED)).toBeVisible();
  await menu(page,'Sustituciones');
  await expect(card(page,'G-F14 ·').getByText(`Sustituye: ${free}`)).toBeVisible();
  await expect(card(page,'G-F14-bis').getByText(`Sustituye: ${D}`)).toBeVisible();
});

test('F15 guardias de pasillo: tres puestos, sin quien falta ni quien cubre una clase',async({page})=>{
  const day=schoolDay(11);
  await enter(page);await menu(page,'Guardias de pasillo');
  await page.getByLabel('Día').fill(day);
  const line=page.getByRole('row',{name:/^21:00–21:55/});
  if(!old){  // reading does not write (D-20)
    await expect(line.getByText('Sin generar')).toHaveCount(3);
    await page.getByRole('button',{name:'Generar guardias de pasillo'}).click();
  }
  for(const who of [B,C,D]) await expect(line.getByText(who)).toBeVisible();
  for(const post of ['Pasillo planta baja','Pasillo primera planta','Pasillo segunda planta']) await expect(page.getByRole('columnheader',{name:post})).toBeVisible();
  const {substitute_teacher_id}=await absence(A,day,'G-F15');
  await menu(page,'Historial');await menu(page,'Guardias de pasillo');
  await page.getByLabel('Día').fill(day);
  await expect(line.getByText(/Regresión-/)).toHaveCount(2);
  await expect(line.getByText(nameOf(substitute_teacher_id)!)).toHaveCount(0);
  await expect(line.getByText('Sin cubrir')).toHaveCount(1);
  await expect(page.getByText(/sin cubrir$/)).toBeVisible();
  await shot(page,'15-pasillos');
});

test('F16 historial: todas las ausencias con quien las cubre',async({page})=>{
  const day=schoolDay(12),{substitute_teacher_id}=await absence(A,day,'G-F16');
  await enter(page);await menu(page,'Historial');
  const row=page.locator('main div').filter({hasText:'G-F16 · B-1'}).filter({hasText:'Sustituye:'}).filter({hasText:'Cubierta'}).last();
  await expect(row).toContainText(A);
  await expect(row).toContainText(`${spanish(day)} ·`);
  await expect(row).toContainText(`Sustituye: ${nameOf(substitute_teacher_id)}`);
  await shot(page,'16-historial');
});

test('F17 estadísticas: la carga sube con el peso de cada persona',async({page})=>{
  const load=async(who:string)=>(await get('/statistics')).find((x:any)=>x.teacher.id===ids[who]).total as number;
  const update=async(duty_weight:number)=>expect((await http.put('/api/teachers/'+ids[E],{headers,data:{first_name:'Elio',last_name:'Regresión-E',email:'regresion.e@example.test',active:true,duty_weight}})).status()).toBe(200);
  const before=await load(E);
  await update(1.5);
  const row=await absence(A,schoolDay(13),'G-F17'),{substitute_teacher_id}=row;
  const given=await load(nameOf(substitute_teacher_id)!);
  await give(row,E);
  expect(await load(nameOf(substitute_teacher_id)!)).toBe(given-1);
  expect(await load(E)).toBe(before+1.5);
  await enter(page);await menu(page,'Estadísticas');
  const rounded=Math.round((before+1.5)*10)/10;
  await expect(page.locator('main div').filter({hasText:E}).filter({hasText:/pasillo/}).last()).toContainText(`${rounded} sustituciones (pond.)`);
  await shot(page,'17-estadisticas');
  await update(1);
});

test('F18 cuadrante de guardias en PDF',async()=>{
  const r=await http.get('/api/reports/guard-duty.pdf',{headers});
  expect(r.status()).toBe(200);
  expect((await r.body()).subarray(0,5).toString()).toBe('%PDF-');
});

test('F19 registro de correos: un envío rechazado queda como fallido',async({page})=>{
  test.skip(!mail,'sin servidor de correo');
  await give(await absence(A,schoolDay(14),'G-F19'),F);
  await enter(page);await menu(page,'Registro de correos');
  await expect(page.getByRole('row').filter({hasText:'regresion.falla@example.test'}).getByText('Fallido').first()).toBeVisible();
});

test('F20 portal del profesorado: su ausencia, sin nada de la administración',async({page})=>{
  const teacher={email:'regresion.a@example.test',password:PASSWORD},day=schoolDay(15);
  expect((await http.put('/api/teachers/'+ids[A],{headers,data:{first_name:'Ana',last_name:'Regresión-A',email:teacher.email,active:true,duty_weight:1,password:PASSWORD}})).status()).toBe(200);
  await enter(page,teacher);
  await expect(page.getByRole('heading',{name:'Sustituciones',level:4})).toBeVisible();
  for(const entry of ['Resumen','Profesorado','Disponibilidad','Días sin clase','Registro de correos']) await expect(page.getByRole('button',{name:entry,exact:true})).toHaveCount(0);
  await report(page,day,'G-F20');
  await page.getByRole('button',{name:'Registrar ausencia'}).click();
  await expect(page.getByText(ASSIGNED)).toBeVisible();
  const mine=block(page,'G-F20 · B-204',page.getByLabel('Editar tarea o aula'));
  await expect(mine.getByText('Cubierta')).toBeVisible();
  await shot(page,'20-profesor-ausencias');
  await mine.getByLabel('Editar tarea o aula').click();
  const dialog=page.getByRole('dialog');
  await dialog.getByRole('textbox',{name:/^Aula/}).fill('D-4');await dialog.getByLabel('Tarea o instrucciones').fill('Tarea corregida');
  await dialog.getByRole('button',{name:'Guardar cambios'}).click();
  await expect(page.getByText('Ausencia actualizada correctamente.')).toBeVisible();
  await expect(page.getByText('G-F20 · D-4')).toBeVisible();
  await menu(page,'Historial');
  await expect(page.getByText(/G-F20 · D-4/)).toBeVisible();
  // The server does not trust the screen: the administration's operations are refused.
  const own={Authorization:'Bearer '+await token(teacher)};
  for(const path of ['/dashboard','/admin/email-logs']) expect((await http.get('/api'+path,{headers:own})).status(),path).toBe(403);
  expect((await http.post('/api/admin/reset-year',{headers:own})).status()).toBe(403);
  expect((await http.delete('/api/teachers/'+ids[F],{headers:own})).status()).toBe(403);
  expect((await http.get('/api/absences')).status()).toBe(401);
});

test('F21 portal del profesorado: las guardias que le tocan',async({page})=>{
  const teacher={email:'regresion.e@example.test',password:PASSWORD},day=schoolDay(16);
  await http.put('/api/teachers/'+ids[E],{headers,data:{first_name:'Elio',last_name:'Regresión-E',email:teacher.email,active:true,duty_weight:1,password:PASSWORD}});
  await give(await absence(A,day,'G-F21'),E);
  await absence(A,day,'G-F21-ajena',second);
  await enter(page,teacher);
  await expect(page.getByText('G-F21 · B-1')).toBeVisible();
  await expect(page.getByText('G-F21-ajena · B-1')).toHaveCount(0);
  for(const name of ['Eliminar','Anular',EDIT,ASSIGN]) await expect(page.getByRole('button',{name})).toHaveCount(0);
  await shot(page,'21-profesor-sustituciones');
  await menu(page,'Estadísticas');
  await expect(page.getByText('Sustituciones realizadas')).toBeVisible();
  await expect(page.getByText('Gestión de base de datos')).toHaveCount(0);
  await shot(page,'21-profesor-estadisticas');
  await menu(page,'Guardias de pasillo');
  await page.getByLabel('Día').fill(day);
  await expect(page.getByRole('row',{name:/^21:00–21:55/}).getByText(/Regresión-/).first()).toBeVisible();
  await shot(page,'21-profesor-pasillos');
});

test('F22 ausencia de un día ya pasado',async({page})=>{
  await enter(page);await report(page,schoolDay(-1),'G-F22',A);
  await page.getByRole('button',{name:'Registrar ausencia'}).click();
  await expect(page.getByText(old?ASSIGNED:UNCOVERED)).toBeVisible();  // D-19: nobody is assigned to a session already over
  await menu(page,'Historial');
  await expect(page.getByText(/G-F22 · B-204/)).toBeVisible();
});

test('F23 copia de seguridad: descargar y restaurar',async({page})=>{
  await enter(page);await menu(page,'Estadísticas');
  if(old){
    const [file]=await Promise.all([page.waitForEvent('download'),page.getByRole('button',{name:'Descargar copia de seguridad'}).click()]);
    await expect(page.getByText('Copia de seguridad descargada correctamente.')).toBeVisible();
    await page.locator('input[type=file]').setInputFiles(await file.path());
  } else {  // Q1, Q10: only encrypted, or not at all
    const answer=page.waitForResponse(r=>r.url().endsWith('/api/backup/export/v2'));
    await page.getByRole('button',{name:'Descargar copia cifrada'}).click();
    const status=(await answer).status();
    expect([200,503]).toContain(status);
    await expect(page.getByText(status===200?/Copia de seguridad cifrada descargada correctamente/:/BACKUP_RECIPIENT/)).toBeVisible();
    await page.locator('input[type=file]').setInputFiles({name:'copia.json',mimeType:'application/json',buffer:Buffer.from('{"version":1,"exported_at":"2026-01-01T00:00:00","tables":{}}')});
  }
  await shot(page,'23-restaurar');
  const groups=(await get('/absences')).length;
  await page.getByRole('button',{name:'Restaurar definitivamente'}).click();
  if(old) await expect(page.getByText(/^Base de datos restaurada correctamente\./)).toBeVisible();
  else await expect(page.getByRole('dialog').getByText(/historial permanente/)).toBeVisible();  // design 8.7: never over the history
  expect((await get('/absences')).length).toBe(groups);
});

test('F24 correos: a quién se avisa en cada cambio',async()=>{
  test.skip(!mail,'sin servidor de correo');
  // Every message since the last call, oldest first: who gets it and the tag of its subject.
  let seen=(await get('/admin/email-logs')).length;
  const sent=async()=>{const all=await get('/admin/email-logs'),news=all.slice(0,all.length-seen).reverse();seen=all.length;return news.map((m:any)=>m.recipient_email.split('@')[0].replace('regresion.','')+' '+(/\[(.*?)\]/.exec(m.subject)?.[1]??m.subject)).sort()};
  const day=schoolDay(17),letter=(id:number|null)=>nameOf(id)!.slice(-1).toLowerCase();
  let row=await absence(A,day,'G-F24');
  const one=letter(row.substitute_teacher_id),other=one==='b'?'c':'b';
  expect(await sent(),'alta').toEqual([`${one} NUEVA ASIGNACIÓN`]);
  await http.patch(`/api/absences/${row.id}`,{headers,data:{classroom:'Z-9',task_left:'Otra'}});
  expect(await sent(),'aula y tarea').toEqual([`${one} ACTUALIZACIÓN`]);
  await give(row,other==='b'?B:C);
  expect(await sent(),'otro sustituto').toEqual([`${one} CANCELACIÓN`,`${other} NUEVA ASIGNACIÓN`].sort());
  // D-15: whoever loses the duty because of their own absence is told too.
  const busy=await absence(other==='b'?B:C,day,'G-F24-bis');
  expect(await sent(),'falta quien cubría').toEqual([...(old?[]:[`${other} CANCELACIÓN`]),`${one} NUEVA ASIGNACIÓN`,`${letter(busy.substitute_teacher_id)} NUEVA ASIGNACIÓN`].sort());
  await http.delete(`/api/absences/${row.id}`,{headers});
  expect(await sent(),'retirada').toEqual([`${one} CANCELACIÓN`]);
});

test('F25 empezar nuevo curso',async({page})=>{
  await enter(page);await menu(page,'Estadísticas');
  await page.getByRole('button',{name:'Eliminar sustituciones y estadísticas'}).click();
  await page.getByRole('button',{name:'Continuar'}).click();
  const last=page.getByRole('button',{name:'Eliminar definitivamente'});
  await expect(last).toBeDisabled();
  await page.getByPlaceholder('ELIMINAR').fill('ELIMINAR');
  await last.click();
  if(old) await expect(page.getByText(/^Se han eliminado \d+ sustituciones/)).toBeVisible();
  else await expect(page.getByText(/^El reinicio de curso está deshabilitado/)).toBeVisible();  // D7: the history is permanent
  expect((await get('/absences')).length===0).toBe(old);
  await shot(page,'25-nuevo-curso');
});
