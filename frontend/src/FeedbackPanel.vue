<script setup lang="ts">
import { ref, watch } from 'vue'
import { request,type Product } from './api'
const props=defineProps<{taskId:string;product:Product}>()
const sentiment=ref('like'),role=ref('validation'),reason=ref(''),message=ref(''),busy=ref(false)
watch(()=>props.product,p=>{sentiment.value=p.feedback?.sentiment||'like';role.value=p.feedback?.role||'validation';reason.value=p.feedback?.reason||'';message.value=''},{immediate:true})
async function save(){
 busy.value=true;message.value=''
 try{
  await request('/api/tasks/'+props.taskId+'/feedback',{method:'POST',body:JSON.stringify({product_key:props.product.product_key,sentiment:sentiment.value,reason:reason.value,role:role.value})})
  message.value='已保存。校准样本从下一次在线任务生效；独立验收样本不会传给模型。'
 }catch(e){message.value=(e as Error).message}finally{busy.value=false}
}
</script>
<template>
 <form class="feedback-form" @submit.prevent="save"><h3>你的审美反馈</h3>
 <label class="field">判断<select v-model="sentiment"><option value="like">喜欢，愿意进一步看货</option><option value="dislike">不喜欢</option><option value="unsure">暂时不确定</option></select></label>
 <label class="field">具体原因<textarea v-model="reason" required maxlength="500" rows="3" placeholder="例如：喜欢短帽型和纯色；不喜欢大标识或杂乱配色"></textarea></label>
 <label class="field">反馈用途<select v-model="role"><option value="validation">独立验收：用于统计效果</option><option value="calibration">校准样本：供后续评分参考</option></select></label>
 <button class="primary" :disabled="busy||!reason.trim()">{{busy?'保存中…':'保存反馈'}}</button>
 <p role="status" class="muted">{{message}}</p></form>
</template>
