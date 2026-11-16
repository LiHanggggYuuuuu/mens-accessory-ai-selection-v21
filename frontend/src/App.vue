<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import TaskForm from './TaskForm.vue'
import ReferenceLibrary from './ReferenceLibrary.vue'
import ResultPanel from './ResultPanel.vue'
import { request,isActive,label,date,type Task,type Catalog,type Event,type Results } from './api'
const view=ref('create'),tasks=ref<Task[]>([]),catalog=ref<Catalog|null>(null),current=ref<Task|null>(null),events=ref<Event[]>([]),results=ref<Results|null>(null)
const error=ref(''),busy=ref(false),worker=ref(false),loading=ref(true),selectedId=ref(''),category=ref(''),status=ref(''),page=ref(1)
let timer:ReturnType<typeof setTimeout>|undefined,disposed=false
let submitKey=crypto.randomUUID(),lastPayload=''
const titles:Record<string,string>={create:'新建选品任务',tasks:'任务记录',results:'选品结果',references:'店主样例库'}
const subtitles:Record<string,string>={create:'从已有数据复核，或开始一次在线选品。',tasks:'每次分析都有记录，执行过程可以追溯。',results:'查看商品、判定原因和证据，再做业务决策。',references:'按大类保存你喜欢与不喜欢的商品链接和原因。'}
const activeCount=computed(()=>tasks.value.filter(t=>isActive(t.status)).length)
async function loadSelected(){
  const id=selectedId.value;if(!id)return
  const [t,e,r]=await Promise.all([request<Task>('/api/tasks/'+id),request<Event[]>('/api/tasks/'+id+'/events'),request<Results>('/api/tasks/'+id+'/results?'+new URLSearchParams({category:category.value,status:status.value,page:String(page.value)}))])
  if(selectedId.value===id){current.value=t;events.value=e;results.value=r}
}
async function refresh(){
  if(timer)clearTimeout(timer)
  try{
    const [list,health]=await Promise.all([request<Task[]>('/api/tasks'),request<{worker_running:boolean}>('/api/health')])
    tasks.value=list;worker.value=health.worker_running
    if(!selectedId.value&&list.length)selectedId.value=list[0]!.id
    if(selectedId.value&&!list.some(t=>t.id===selectedId.value)){selectedId.value=list[0]?.id||'';current.value=null}
    await loadSelected();error.value=''
  }catch(e){error.value=(e as Error).message}
  finally{loading.value=false;if(!disposed&&(tasks.value.some(t=>isActive(t.status))||error.value))timer=setTimeout(refresh,2000)}
}
async function choose(id:string){selectedId.value=id;category.value='';status.value='';page.value=1;try{await loadSelected()}catch(e){error.value=(e as Error).message}}
async function submit(payload:Record<string,unknown>){
  busy.value=true;error.value=''
  const encoded=JSON.stringify(payload)
  if(encoded!==lastPayload){submitKey=crypto.randomUUID();lastPayload=encoded}
  try{
    const t=await request<Task>('/api/tasks',{method:'POST',body:JSON.stringify({...payload,request_key:submitKey})})
    selectedId.value=t.id;view.value='tasks';await refresh();submitKey=crypto.randomUUID();lastPayload=''
  }catch(e){error.value=(e as Error).message}finally{busy.value=false}
}
async function retry(){
  if(!current.value||busy.value)return
  busy.value=true
  try{
    const t=await request<Task>('/api/tasks/'+current.value.id+'/retry',{method:'POST',body:JSON.stringify({request_key:crypto.randomUUID()})})
    selectedId.value=t.id;await refresh()
  }catch(e){error.value=(e as Error).message}finally{busy.value=false}
}
async function filter(c:string,s:string){category.value=c;status.value=s;page.value=1;try{await loadSelected()}catch(e){error.value=(e as Error).message}}
async function changePage(n:number){page.value=n;try{await loadSelected()}catch(e){error.value=(e as Error).message}}
onMounted(async()=>{try{catalog.value=await request<Catalog>('/api/catalog')}catch(e){error.value=(e as Error).message}await refresh()})
onUnmounted(()=>{disposed=true;if(timer)clearTimeout(timer)})
</script>
<template>
  <div class="shell">
    <aside class="sidebar"><div class="brand">选品工作台<small>本机版</small></div><nav aria-label="主导航"><button :class="{active:view==='create'}" @click="view='create'"><span aria-hidden="true">＋</span>新建任务</button><button :class="{active:view==='tasks'}" @click="view='tasks';refresh()"><span aria-hidden="true">◷</span>任务记录 <small v-if="activeCount">{{activeCount}}</small></button><button :class="{active:view==='results'}" @click="view='results';refresh()"><span aria-hidden="true">▤</span>选品结果</button><button :class="{active:view==='references'}" @click="view='references'"><span aria-hidden="true">♡</span>样例库</button></nav><div class="service"><i :class="{offline:!worker}"></i>{{worker?'本地服务运行中':'执行程序未运行'}}</div></aside>
    <main><header><div><h1>{{titles[view]}}</h1><p>{{subtitles[view]}}</p></div><button v-if="view==='create'" @click="view='tasks';refresh()">查看任务</button><button v-else @click="refresh()">刷新</button></header>
      <div v-if="error" role="alert" class="error">{{error}}<button @click="refresh()">重试加载</button></div>
      <p v-if="!worker&&!loading" class="notice">后台执行程序尚未运行。已提交任务会保存在队列中，请使用启动入口运行完整服务。</p>
      <ReferenceLibrary v-if="view==='references'&&catalog" :catalog="catalog"/><TaskForm v-if="view==='create'&&catalog" :catalog="catalog" :busy="busy" @submit="submit"/>
      <div v-if="loading&&!catalog" class="empty">正在连接本地服务…</div>
      <template v-if="view==='tasks'">
        <section class="panel"><div class="section-line"><h2>全部任务</h2><span class="muted">{{tasks.length}} 条记录 · {{activeCount}} 个待完成</span></div><div v-if="!tasks.length" class="empty">还没有任务。创建一次历史复核，开始使用工作台。</div><div v-else class="table-wrap"><table><thead><tr><th>任务名称</th><th>模式</th><th>状态</th><th>创建时间</th><th></th></tr></thead><tbody><tr v-for="t in tasks" :class="{selected:current?.id===t.id}" :key="t.id"><td><button class="task-name" @click="choose(t.id)">{{t.params.name}}</button><small>{{t.params.categories.length}} 个品类</small></td><td>{{t.params.mode==='history'?'历史复核':'在线选品'}}</td><td><span class="status" :class="t.status">{{label(t.status)}}</span></td><td>{{date(t.created_at)}}</td><td><button class="text-button" @click="choose(t.id)">查看过程</button></td></tr></tbody></table></div></section>
        <section v-if="current" class="panel task-detail"><div class="section-line"><h2>{{current.params.name}}</h2><button class="primary" @click="view='results'">查看结果</button></div><p><span class="status" :class="current.status">{{label(current.status)}}</span> <strong class="stage">{{current.stage}}</strong></p><p class="muted">已完成 {{current.completed}} / {{current.params.categories.length}} 个品类 · {{current.params.mode==='history'?'历史复核不调用模型':'来源请求上限 '+current.params.request_limit+'，模型调用上限 '+current.params.model_limit}}</p><p v-if="current.error" class="notice">{{current.error}}</p><ol class="event-list"><li v-for="e in events"><time>{{date(e.time)}}</time><span>{{e.message}}</span></li></ol><div v-if="!isActive(current.status)" class="retry-line"><span class="muted">{{current.params.mode==='online'?'重新执行会再次请求来源和模型，沿用以上次数上限。':'重新执行会创建新的复核任务，保留这次结果。'}}</span><button :disabled="busy" @click="retry">创建重试任务</button></div></section>
      </template>
      <ResultPanel v-if="view==='results'" :task="current" :tasks="tasks" :results="results" :category="category" :status="status" :page="page" @select="choose" @filter="filter" @page="changePage"/>
    </main>
  </div>
</template>
