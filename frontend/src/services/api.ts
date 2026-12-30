// FastAPI sends `detail` as a string for the errors this API raises itself, but as a list
// of validation objects on a 422; without unwrapping it the alert would read "[object Object]".
export const errorDetail=async(r:Response):Promise<string|undefined>=>{try{return detailOf(await r.json())}catch{}return undefined};
const detailOf=(body:any):string|undefined=>{if(typeof body?.detail==='string')return body.detail;if(Array.isArray(body?.detail))return body.detail.map((x:any)=>x.msg).filter(Boolean).join('. ')||undefined;return undefined};
export const api=async(path:string,opts:RequestInit={})=>{const r=await fetch('/api'+path,{...opts,headers:{'Content-Type':'application/json',...authHeaders(),...opts.headers}});if(!r.ok){const body=await r.json().catch(()=>null);throw new ApiError(detailOf(body)||`No se ha podido completar la acción (HTTP ${r.status})`,r.status,body)}return r.status===204?null:r.json()};
// One key per submission (Idempotency-Key): sending it again after a lost answer does not repeat
// the operation. Not crypto.randomUUID(), which browsers only offer over HTTPS.
export const newSubmissionKey=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
export const authHeaders=():Record<string,string>=>(localStorage.token?{Authorization:`Bearer ${localStorage.token}`}:{});
// Error of a failed request that keeps its HTTP status, so a caller can react to a specific
// answer (e.g. 503 from the encrypted backup export when the server has no public key).
// ``body`` is the whole answer: some refusals say which duties cause them (assignment_ids).
export class ApiError extends Error{constructor(message:string,public status:number,public body?:any){super(message);this.name='ApiError'}}
export const apiDownload=async(path:string,fallbackName:string)=>{
  const r=await fetch('/api'+path,{headers:authHeaders()});
  if(!r.ok){throw new ApiError(await errorDetail(r)||`No se ha podido completar la acción (HTTP ${r.status})`,r.status)}
  const disposition=r.headers.get('content-disposition');
  const match=disposition&&/filename="?([^"]+)"?/.exec(disposition);
  const filename=match?match[1]:fallbackName;
  const blob=await r.blob();
  const url=URL.createObjectURL(blob);
  const link=document.createElement('a');
  link.href=url;link.download=filename;document.body.appendChild(link);link.click();link.remove();
  URL.revokeObjectURL(url);
};
export const apiUpload=async(path:string,file:File)=>{
  const body=new FormData();body.append('file',file);
  const r=await fetch('/api'+path,{method:'POST',headers:authHeaders(),body});
  if(!r.ok){throw new Error(await errorDetail(r)||`No se ha podido completar la acción (HTTP ${r.status})`)}
  return r.status===204?null:r.json();
};
