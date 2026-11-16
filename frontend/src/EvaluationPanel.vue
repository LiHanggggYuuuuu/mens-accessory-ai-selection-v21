<script setup lang="ts">
import {ref,watch} from 'vue'
import {request} from './api'
const props=defineProps<{taskId:string}>()
interface Item {category:string;top_count:number;reviewed:number;liked:number;unreviewed:number;precision:number|null}
const rows=ref<Item[]>([]),message=ref('')
async function load(){try{const d=await request<{categories:Item[]}>('/api/tasks/'+props.taskId+'/evaluation');rows.value=d.categories;message.value=''}catch(e){message.value=(e as Error).message}}
watch(()=>props.taskId,load,{immediate:true})
</script>
<template><details class="evaluation"><summary>效果验收统计（每类排名前 10 件）</summary><p class="hint">满意率只计算明确喜欢/不喜欢的独立验收标签；不代表销量。校准标签与未审核样本不计入。</p><button @click="load">刷新统计</button><p role="status">{{message}}</p><div class="table-wrap"><table><thead><tr><th>品类</th><th>候选前列</th><th>已审核</th><th>喜欢</th><th>尚未验收</th><th>已审核满意率</th></tr></thead><tbody><tr v-for="r in rows" :key="r.category"><td>{{r.category}}</td><td>{{r.top_count}}</td><td>{{r.reviewed}}</td><td>{{r.liked}}</td><td>{{r.unreviewed}}</td><td>{{r.precision==null?'待审核':Math.round(r.precision*100)+'%'}}</td></tr></tbody></table></div></details></template>
