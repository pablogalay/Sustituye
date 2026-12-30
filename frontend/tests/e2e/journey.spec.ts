import {expect,test} from '@playwright/test';

// The first school day after today (in Madrid, as the application counts them).
const nextSchoolDay=()=>{
  const day=new Date(new Date().toLocaleDateString('en-CA',{timeZone:'Europe/Madrid'})+'T12:00:00Z');
  do day.setUTCDate(day.getUTCDate()+1); while([0,6].includes(day.getUTCDay()));
  return day;
};

test('an administrator registers an absence, sees who covers it, cancels it and cannot export without a key',async({page})=>{
  const crashes:string[]=[];
  page.on('pageerror',error=>crashes.push(error.message));
  const menu=(name:string)=>page.getByRole('button',{name,exact:true}).click();

  await page.goto('/');
  await page.getByLabel('Correo electrónico').fill(process.env.E2E_ADMIN_EMAIL!);
  await page.getByLabel('Contraseña').fill(process.env.E2E_ADMIN_PASSWORD!);
  await page.getByRole('button',{name:'Acceder'}).click();
  await expect(page.getByRole('heading',{name:'Resumen del día',level:4})).toBeVisible();

  await menu('Comunicar ausencia');
  const day=nextSchoolDay(),two=(n:number)=>String(n).padStart(2,'0');
  await page.getByLabel('Fecha').click();
  await page.keyboard.press('Control+A');
  await page.keyboard.type(two(day.getUTCMonth()+1)+two(day.getUTCDate())+day.getUTCFullYear());
  await page.getByRole('combobox').nth(0).click();
  await page.getByRole('option',{name:/^1ª sesión/}).click();
  await page.getByRole('combobox').nth(1).click();
  await page.getByRole('option',{name:'Ausente Sintético'}).click();
  await page.getByLabel('Grupo').fill('1º ESO E2E');
  await page.getByLabel('Aula').fill('B-204');
  await page.getByLabel('Tarea o instrucciones').fill('Tarea sintética');
  await page.getByRole('button',{name:'Registrar ausencia'}).click();
  await expect(page.getByText('Ausencia registrada y sustitución asignada correctamente.')).toBeVisible();

  await menu('Sustituciones');
  const covered=page.getByText(/^Sustituye: (Primera|Segunda) Sintético$/);
  await expect(covered).toBeVisible();
  await expect(page.getByText('1º ESO E2E · B-204')).toBeVisible();
  await expect(page.getByText(`${day.getUTCDate()}/${day.getUTCMonth()+1}/${day.getUTCFullYear()} · Tarea sintética`)).toBeVisible();

  await menu('Anular');
  await page.getByRole('dialog').getByRole('button',{name:'Anular ausencia'}).click();
  await expect(page.getByText('Ausencia anulada correctamente.')).toBeVisible();
  await expect(covered).toHaveCount(0);

  // A holiday: the day already has corridors, so they are cancelled before marking it.
  const iso=day.toISOString().slice(0,10);
  const mark=async()=>{
    await menu('Días sin clase');
    await page.getByLabel('Desde').fill(iso);
    await page.getByLabel('Motivo').fill('Festivo sintético');
    await page.getByRole('button',{name:'Marcar',exact:true}).click();
  };
  await mark();
  await expect(page.getByText(/Hay ausencias o guardias de pasillo en estos días/)).toBeVisible();
  await menu('Guardias de pasillo');
  await page.getByLabel('Día').fill(iso);
  await menu('Anular los pasillos del día');
  await page.getByRole('dialog').getByRole('button',{name:'Anular pasillos'}).click();
  await expect(page.getByText('Anulado',{exact:true})).toHaveCount(3);
  await mark();
  await expect(page.getByText('Día marcado como día sin clase.')).toBeVisible();
  await menu('Guardias de pasillo');
  await page.getByLabel('Día').fill(iso);
  await expect(page.getByText('Ese día no hay clase: Festivo sintético.')).toBeVisible();
  await expect(page.getByRole('button',{name:'Generar guardias de pasillo'})).toHaveCount(0);

  await menu('Estadísticas');
  const exported=page.waitForResponse(answer=>answer.url().endsWith('/api/backup/export/v2'));
  await page.getByRole('button',{name:'Descargar copia cifrada'}).click();
  expect((await exported).status()).toBe(503);
  await expect(page.getByText(/BACKUP_RECIPIENT.*nunca se entrega sin cifrar/)).toBeVisible();
  expect(crashes).toEqual([]);
});
