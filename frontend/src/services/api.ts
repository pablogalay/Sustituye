// FastAPI sends `detail` as a string for the errors this API raises itself, but as a list
// of validation objects on a 422; without unwrapping it the alert would read "[object Object]".
export const errorDetail=async(r:Response):Promise<string|undefined>=>{try{const body=await r.json();if(typeof body.detail==='string')return body.detail;if(Array.isArray(body.detail))return body.detail.map((x:any)=>x.msg).filter(Boolean).join('. ')||undefined}catch{}return undefined};
export const api=async(path:string,opts:RequestInit={})=>{const r=await fetch('/api'+path,{headers:{'Content-Type':'application/json',...(localStorage.token?{Authorization:`Bearer ${localStorage.token}`}:{ }),...opts.headers},...opts});if(!r.ok){throw new Error(await errorDetail(r)||`No se ha podido completar la acción (HTTP ${r.status})`)}return r.status===204?null:r.json()};
export const authHeaders=():Record<string,string>=>(localStorage.token?{Authorization:`Bearer ${localStorage.token}`}:{});
export const apiDownload=async(path:string,fallbackName:string)=>{
  const r=await fetch('/api'+path,{headers:authHeaders()});
  if(!r.ok){throw new Error(await errorDetail(r)||`No se ha podido completar la acción (HTTP ${r.status})`)}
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
