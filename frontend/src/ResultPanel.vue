<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import FeedbackPanel from './FeedbackPanel.vue'
import EvaluationPanel from './EvaluationPanel.vue'
import { label,date,type Results,type Task,type Product } from './api'
defineProps<{results:Results|null;task:Task|null;tasks:Task[];category:string;status:string;page:number}>()
const emit=defineEmits<{select:[id:string];filter:[category:string,status:string];page:[page:number]}>()
const selected=ref<Product|null>(null)
function escape(e:KeyboardEvent){if(e.key==='Escape')selected.value=null}
onMounted(()=>window.addEventListener('keydown',escape))
onUnmounted(()=>window.removeEventListener('keydown',escape))
const money=(n:number|null|undefined)=>n==null?'未获取':'¥'+Number(n).toFixed(2)
</script>
<template>
  <div class="panel result-panel">
    <div class="toolbar"><label>任务 <select :value="task?.id||''" @change="emit('select',($event.target as HTMLSelectElement).value)"><option value="" disabled>选择任务</option><option v-for="t in tasks" :value="t.id">{{t.params.name}} · {{label(t.status)}}</option></select></label><div v-if="task" class="actions"><a class="button" :href="'/api/tasks/'+task.id+'/export?format=csv'">导出 CSV</a><a class="button" :href="'/api/tasks/'+task.id+'/export?format=md'">导出报告</a></div></div>
    <template v-if="task&&results">
      <div class="result-stats"><span>已分析 <b>{{results.counts.all}}</b></span><span>选款合格 <b>{{results.counts.selected}}</b></span><span>待复核 <b>{{results.counts.review}}</b></span></div>
      <p class="notice">此处展示候选，按优先推荐、待复核、未评估和排除排序。审美标准尚待你校准。选款合格不代表可以采购。价格为测算参考，货源、实物和人工审核需要另行确认。</p>
      <EvaluationPanel :task-id="task.id"/><div class="filters"><label>品类 <select :value="category" @change="emit('filter',($event.target as HTMLSelectElement).value,status)"><option value="">全部品类</option><option v-for="c in results.categories">{{c}}</option></select></label><label>选款状态 <select :value="status" @change="emit('filter',category,($event.target as HTMLSelectElement).value)"><option value="">全部状态</option><option value="SELECTED">选款合格</option><option value="NEEDS_REVIEW">待复核</option><option value="REJECTED">未入选</option></select></label><span class="muted">共 {{results.total}} 件</span></div>
      <div class="table-wrap"><table><thead><tr><th>商品</th><th>品类</th><th>视觉分</th><th>进价参考</th><th>选款状态</th><th>可售证据</th><th></th></tr></thead><tbody><tr v-for="r in results.items" :key="r.product_key"><td><div class="product"><img v-if="r.image_path" :src="r.image_path" alt="" loading="lazy"><span v-else class="no-image">暂无图</span><div><strong>{{r.title}}</strong><small>{{r.source}} · {{r.product_key}}</small></div></div></td><td>{{r.category}}</td><td>{{r.visual_score??'未评估'}}<small>{{r.rubric_version==='quality-v2'?'新标准':'历史标准'}}</small></td><td>{{money(r.price_low)}}</td><td><span class="status" :class="r.selection_status">{{label(r.selection_status)}}</span><small>{{({PRIORITY:'优先推荐',REVIEW:'待复核',EXCLUDE:'排除',INCOMPLETE:'尚未评估',DISCOVERY:'新方向候选'} as Record<string,string>)[r.recommendation||'REVIEW']}}</small></td><td>{{label(r.availability_status)}}</td><td><button class="text-button" @click="selected=r">详情</button></td></tr></tbody></table></div>
      <div v-if="!results.items.length" class="empty">当前没有结果。任务执行后，或调整筛选条件后再查看。</div>
      <div class="pagination"><button :disabled="page<=1" @click="emit('page',page-1)">上一页</button><span>第 {{page}} / {{Math.max(1,Math.ceil(results.total/results.size))}} 页</span><button :disabled="page*results.size>=results.total" @click="emit('page',page+1)">下一页</button></div>
    </template>
    <div v-else class="empty">先创建选品任务，再到这里查看结果。</div>
  </div>
  <div v-if="selected" class="overlay" @click.self="selected=null"><section class="drawer" role="dialog" aria-modal="true" aria-label="商品详情"><button class="close" @click="selected=null" autofocus>关闭 ×</button><h2>{{selected.title}}</h2><p><span class="status" :class="selected.selection_status">{{label(selected.selection_status)}}</span></p><h3>主分类与属性</h3><p>{{selected.major||'待确认'}} / {{selected.category}} · {{selected.discovery_channel==='exploration'?'开放探索':'定向/历史'}}</p><p class="hint" v-if="selected.original_category">原搜索方向：{{selected.original_category}}</p><p v-for="(values,key) in selected.attributes" :key="key">{{key}}：{{values.join('、')}}</p><p v-if="selected.classification_state==='UNRESOLVED'" class="notice">此商品尚未确定分类，保留为候选，不计正式选款覆盖。</p><h3>判定原因</h3><p>{{selected.selection_reason}}</p><p v-if="selected.visual_reason" class="notice">视觉评估：{{selected.visual_reason}}</p><dl><div><dt>证据时间</dt><dd>{{date(selected.availability_observed_at)}}</dd></div><div><dt>货源</dt><dd>{{label(selected.sourcing_status)}}</dd></div><div><dt>可采购</dt><dd>{{selected.purchase_ready?'是':'尚未确认'}}</dd></div><div><dt>人工审核</dt><dd>{{label(selected.approval_status)}}</dd></div></dl><a v-if="selected.product_url" class="button" :href="selected.product_url" target="_blank" rel="noopener noreferrer">打开参考商品 ↗</a><p v-if="selected.rubric_version" class="hint">评分版本：{{selected.rubric_version}} · 风格匹配 {{selected.style_match??'待补充'}}/8 · {{selected.assessment_stage==='refined'?'已深评':selected.assessment_stage==='initial'?'初筛':'尚未评估'}}</p><FeedbackPanel v-if="task" :task-id="task.id" :product="selected"/><h3>逐条规则</h3><ul class="rules"><li v-for="(rule,key) in selected.rule_results" :key="key"><span>{{key}}</span><strong>{{rule.status==='PASS'?'通过':rule.status==='FAIL'?'未通过':'待补充'}}</strong><p v-if="rule.reason">{{rule.reason}}</p></li></ul></section></div>
</template>
