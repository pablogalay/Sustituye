import {vi} from 'vitest';

export type Call={method:string;path:string;body:any;headers:Record<string,string>};
type Answer={status?:number;body?:unknown}|((call:Call)=>{status?:number;body?:unknown});

// A pretend API: 'METHOD /path' -> its answer, or several that are given in turn (the last one
// repeats). A request nobody foresaw fails the test instead of passing unnoticed.
export function server(routes:Record<string,Answer|Answer[]>){
  const calls:Call[]=[];
  const used:Record<string,number>={};
  vi.stubGlobal('fetch',vi.fn(async(url:string,opts:RequestInit={})=>{
    const call:Call={method:opts.method||'GET',path:url.replace(/^\/api/,''),body:typeof opts.body==='string'?JSON.parse(opts.body):opts.body,headers:(opts.headers||{}) as Record<string,string>};
    calls.push(call);
    const key=`${call.method} ${call.path}`,route=routes[key];
    if(route===undefined) throw new Error(`Unexpected request: ${key}`);
    const list=Array.isArray(route)?route:[route],turn=used[key]??0;
    used[key]=turn+1;
    const chosen=list[Math.min(turn,list.length-1)],answer=typeof chosen==='function'?chosen(call):chosen,status=answer.status??200;
    return new Response(status===204?null:JSON.stringify(answer.body??null),{status,headers:{'Content-Type':'application/json'}});
  }));
  return {calls,sent:(method:string)=>calls.filter(c=>c.method===method)};
}
