<script setup lang="ts">
import {computed,onMounted,reactive,ref,watch} from 'vue'
import {request,type Catalog} from './api'
const props=defineProps<{catalog:Catalog}>()
interface Sample {id:string;major:string;category:string;title:string;url:string;sentiment:'like'|'dislike';reason:string;role:'calibration'|'validation';active:boolean;content_status:string}
const samples=ref<Sample[]>([]),editing=ref(''),filter=ref(''),busy=ref(false),message=ref(''),error=ref('')
const form=reactive({major:'帽类',category:'',title:'',url:'',sentiment:'like' as 'like'|'dislike',reason:'',role:'calibration' as 'calibration'|'validation',active:true})
const majors=computed(()=>[...new Set(props.catalog.categories.map(c=>c.major))])
const subcategories=computed(()=>props.catalog.categories.filter(c=>c.major===form.major))
const visible=computed(()=>samples.value.filter(s=>!filter.value||s.major===filter.value))
watch(()=>form.major,()=>{if(!subcategories.value.some(c=>c.id===form.category))form.category=''})
async function load(){try{samples.value=(await request<{items:Sample[]}>('/api/references')).items;error.value=''}catch(e){error.value=(e as Error).message}}
function count(major:string){return samples.value.filter(s=>s.major===major&&s.active&&s.role==='calibration'&&s.sentiment==='like').length}
function edit(sample:Sample){editing.value=sample.id;Object.assign(form,{major:sample.major,category:sample.category,title:sample.title,url:sample.url,sentiment:sample.sentiment,reason:sample.reason,role:sample.role,active:sample.active});message.value=''}
function reset(){editing.value='';Object.assign(form,{category:'',title:'',url:'',sentiment:'like',reason:'',role:'calibration',active:true})}
async function save(){
 busy.value=true;message.value='';error.value=''
 try{await request('/api/references'+(editing.value?'/'+editing.value:''),{method:editing.value?'PUT':'POST',body:JSON.stringify(form)});await load();reset();message.value='样例已保存。校准用途从下一次在线选品生效，链接页面未自动读取。'}catch(e){error.value=(e as Error).message}finally{busy.value=false}
}
async function toggle(s:Sample){busy.value=true;try{const {id,major,category,title,url,sentiment,reason,role,active}=s;await request('/api/references/'+id,{method:'PUT',body:JSON.stringify({major,category,title,url,sentiment,reason,role,active:!active})});await load()}catch(e){error.value=(e as Error).message}finally{busy.value=false}}
onMounted(load)
</script>
<template>
 <p class="notice">按大类填写喜欢与不喜欢的款。链接用于记录和手动打开；系统不会自动登录商品页或读取图片。评分参考的是你填写的名称和理由。建议使用完整商品链接。</p>
 <div class="reference-progress"><span v-for="major in majors" :key="major">{{major}} <b>{{count(major)}}</b>/3 喜欢样例</span></div>
 <div v-if="error" role="alert" class="error">{{error}}</div><p v-if="message" role="status" class="notice">{{message}}</p>
 <div class="reference-layout">
 <form class="panel" @submit.prevent="save"><h2>{{editing?'编辑样例':'添加样例链接'}}</h2>
 <label class="field">所属大类<select v-model="form.major" aria-label="样例所属大类"><option v-for="m in majors" :key="m">{{m}}</option></select></label>
 <label class="field">小类（选填）<select v-model="form.category" aria-label="样例小类"><option value="">整个大类通用</option><option v-for="c in subcategories" :key="c.id">{{c.id}}</option></select></label>
 <label class="field">样例名称<input v-model="form.title" required maxlength="120" placeholder="例如：短帽冠、无大标识的针织帽"></label>
 <label class="field">商品链接<input v-model="form.url" type="url" required maxlength="4096" placeholder="https://…"></label>
 <label class="field">喜好判断<select v-model="form.sentiment" aria-label="样例喜好"><option value="like">喜欢</option><option value="dislike">不喜欢</option></select></label>
 <label class="field">具体原因<textarea v-model="form.reason" required maxlength="500" rows="3" placeholder="描述喜欢/不喜欢的帽型、比例、配色或图案"></textarea></label>
 <label class="field">用途<select v-model="form.role" aria-label="样例用途"><option value="calibration">校准样例：后续选品参考</option><option value="validation">独立验收：不传给模型</option></select></label>
 <p class="hint">没有样例也能运行。每类可先填3个喜欢、3个不喜欢；这些是建议数量，不是必填门槛。</p>
 <div class="actions"><button class="primary" :disabled="busy">{{busy?'保存中…':'保存样例'}}</button><button v-if="editing" type="button" @click="reset">取消编辑</button></div>
 </form>
 <section class="panel"><div class="section-line"><h2>已保存样例</h2><select v-model="filter" aria-label="按大类筛选样例"><option value="">全部大类</option><option v-for="m in majors" :key="m">{{m}}</option></select></div>
 <p v-if="!visible.length" class="empty">还没有样例。先填写一个你喜欢的款及原因。</p>
 <article v-for="s in visible" :key="s.id" class="reference-item"><div class="section-line"><strong>{{s.title}}</strong><span class="status">{{s.active?'有效':'已停用'}}</span></div><p>{{s.major}}{{s.category?' / '+s.category:''}} · {{s.sentiment==='like'?'喜欢':'不喜欢'}} · {{s.role==='calibration'?'校准':'独立验收'}}</p><p>{{s.reason}}</p><a :href="s.url" target="_blank" rel="noopener noreferrer">打开商品链接 ↗</a><small>{{s.content_status}}</small><div class="actions"><button @click="edit(s)" :disabled="busy">编辑</button><button @click="toggle(s)" :disabled="busy">{{s.active?'停用':'恢复'}}</button></div></article>
 </section></div>
</template>
