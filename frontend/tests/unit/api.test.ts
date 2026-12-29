import {describe,expect,it,vi} from 'vitest';
import {ApiError,api,apiDownload,newSubmissionKey} from '../../src/services/api';
import {server} from './server';

const failure=(promise:Promise<unknown>)=>promise.then(()=>{throw new Error('it should have failed')},(e:any)=>e);

describe('api',()=>{
  it('keeps the message, the status and the whole answer of a refusal',async()=>{
    server({'DELETE /absences/1':{status:409,body:{detail:'Tiene una guardia',code:'COMMITMENT_REQUIRES_ADMIN',assignment_ids:[31]}}});
    const error=await failure(api('/absences/1',{method:'DELETE'}));
    expect(error).toBeInstanceOf(ApiError);
    expect([error.message,error.status,error.body.assignment_ids]).toEqual(['Tiene una guardia',409,[31]]);
  });
  it('joins the messages of an invalid request',async()=>{
    server({'POST /absences':{status:422,body:{detail:[{msg:'Falta el aula'},{msg:'Falta el grupo'}]}}});
    expect((await failure(api('/absences',{method:'POST'}))).message).toBe('Falta el aula. Falta el grupo');
  });
  it('gives a message even when the answer is not JSON',async()=>{
    vi.stubGlobal('fetch',async()=>new Response('<html>Bad gateway</html>',{status:502}));
    const error=await failure(api('/teachers'));
    expect([error.message,error.status,error.body]).toEqual(['No se ha podido completar la acción (HTTP 502)',502,null]);
  });
  it('sends the token next to the headers of the request, and accepts an empty answer',async()=>{
    localStorage.token='synthetic';
    const {calls}=server({'POST /x':{status:204}});
    expect(await api('/x',{method:'POST',headers:{'Idempotency-Key':'k'}})).toBeNull();
    expect(calls[0].headers).toMatchObject({Authorization:'Bearer synthetic','Idempotency-Key':'k'});
  });
  it('keeps the status of a refused download',async()=>{
    server({'GET /backup/export/v2':{status:503,body:{detail:'x'}}});
    expect((await failure(apiDownload('/backup/export/v2','f'))).status).toBe(503);
  });
  it('makes a different key for each submission',()=>{
    const keys=new Set(Array.from({length:50},newSubmissionKey));
    expect(keys.size).toBe(50);
    expect([...keys].every(k=>/^[0-9a-f]{32}$/.test(k))).toBe(true);
  });
});
