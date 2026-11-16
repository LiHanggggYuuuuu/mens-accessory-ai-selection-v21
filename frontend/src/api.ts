export interface Task {
  id:string; status:string; stage:string; completed:number; error:string|null;
  created_at:string; updated_at:string; parent_id:string|null;
  params:{name:string; mode:'history'|'online'; categories:string[]; history_tags:string[]; request_limit:number; model_limit:number; timeout_minutes:number}
}
export interface Catalog {
  categories:{id:string;major:string}[];
  history:{id:string;categories:string[]}[];
  sources:{id:string;name:string;configured:boolean;note:string}[];
  vision_available:boolean;
  taxonomy_version?:string;majors?:string[];
}
export interface Product {
  product_key:string;title:string;category:string;source:string;product_url:string|null;image_path:string|null;
  visual_score:number|null;price_low:number|null;price_high:number|null;selection_status:string;
  selection_reason:string;availability_status:string;availability_observed_at:string|null;
  purchase_ready:boolean;sourcing_status:string;approval_status:string;
  rule_results?:Record<string,{status:string;reason:string}>;
  pricing?:Record<string,unknown>;
  visual_reason?:string|null;visual_reason_code?:string|null;
  rubric_version?:string|null;style_match?:number|null;assessment_stage?:string|null;
  recommendation?:string;
  major?:string;original_category?:string;classification_state?:string;classification_reason?:string;
  attributes?:Record<string,string[]>;discovery_channel?:string;
  feedback?:{sentiment:string;reason:string;role:string}|null;
}
export interface Results {items:Product[];total:number;page:number;size:number;counts:{all:number;selected:number;review:number};categories:string[]}
export interface Event {time:string;message:string}
export async function request<T>(url:string,init:RequestInit={},fetcher:typeof fetch=fetch):Promise<T> {
  const response = await fetcher(url,{...init,headers:{'Content-Type':'application/json',...init.headers}})
  if(!response.ok) {
    let message = '服务暂不可用，请确认本地服务已启动'
    try {
      const data = await response.json()
      if(typeof data.detail === 'string') message=data.detail
      else if(Array.isArray(data.detail)) message=data.detail.map((x:{msg:string})=>x.msg).join('；')
    } catch { /* Non-JSON server error still has a readable fallback. */ }
    throw new Error(message)
  }
  return response.json() as Promise<T>
}
export const isActive=(status:string)=>status==='QUEUED'||status==='RUNNING'
export const labels:Record<string,string>={QUEUED:'排队中',RUNNING:'运行中',SUCCEEDED:'已完成',PARTIAL:'部分完成',FAILED:'失败',INTERRUPTED:'已中断',SELECTED:'选款合格',NEEDS_REVIEW:'待复核',REJECTED:'未入选',UNKNOWN:'未获取',STALE:'证据过期',AVAILABLE:'有可售证据',UNAVAILABLE:'不可售',ACCESS_BLOCKED:'访问受限',PENDING:'待人工审核'}
export const label=(value:string)=>labels[value]||value||'未获取'
export const date=(value:string|null)=>value?new Date(value).toLocaleString('zh-CN',{hour12:false}):'未获取'
