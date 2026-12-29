import {render,screen} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {expect,it,vi} from 'vitest';
import {DatabaseBackup} from '../../src/components/DatabaseBackup';
import {server} from './server';

const download=async()=>{render(<DatabaseBackup/>);await userEvent.click(screen.getByRole('button',{name:'Descargar copia cifrada'}))};

it('explains a 503: the server has no public key, and the copy is never given in clear',async()=>{
  server({'GET /backup/export/v2':{status:503,body:{detail:'interno'}}});
  await download();
  const alert=await screen.findByRole('alert');
  expect(alert).toHaveTextContent('BACKUP_RECIPIENT');
  expect(alert).toHaveTextContent('nunca se entrega sin cifrar');
  expect(screen.getByRole('button',{name:'Descargar copia cifrada'})).toBeEnabled();
});

it('shows the message of any other failure',async()=>{
  server({'GET /backup/export/v2':{status:500,body:{detail:'Fallo del servidor'}}});
  await download();
  expect(await screen.findByRole('alert')).toHaveTextContent('Fallo del servidor');
});

it('downloads the encrypted file',async()=>{
  server({'GET /backup/export/v2':{body:{}}});
  URL.createObjectURL=vi.fn(()=>'blob:x');URL.revokeObjectURL=vi.fn();
  const click=vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(()=>{});
  await download();
  expect(await screen.findByText(/Copia de seguridad cifrada descargada/)).toBeInTheDocument();
  expect(click).toHaveBeenCalledOnce();
});
