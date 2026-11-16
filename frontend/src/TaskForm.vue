<script setup lang="ts">
import { computed, reactive, watch } from 'vue'
import type { Catalog } from './api'
const props=defineProps<{catalog:Catalog;busy:boolean}>()
const emit=defineEmits<{submit:[payload:Record<string,unknown>]}>()
const form=reactive({name:'男士配饰复核',mode:'history',categories:[] as string[],history_tags:[] as string[],source:'yiwugo',per_category:3,request_limit:20,model_limit:6,repeats:3,timeout_minutes:30,search_queries:4,search_pages:2,candidate_pool:60,exploration_ratio:30})
watch(()=>props.catalog,cat=>{
  if(!form.history_tags.length) form.history_tags=cat.history.map(t=>t.id)
  if(!cat.vision_available) form.model_limit=0
},{immediate:true})
const available=computed(()=>form.mode==='online'?new Set(props.catalog.categories.map(c=>c.id)):new Set(props.catalog.history.filter(t=>form.history_tags.includes(t.id)).flatMap(t=>t.categories)))
watch(available,ids=>{form.categories=form.categories.filter(c=>ids.has(c))})
const groups=computed(()=>props.catalog.categories.reduce<Record<string,{id:string;major:string}[]>>((groups,c)=>{(groups[c.major]??=[]).push(c);return groups},{}))
const ready=computed(()=>form.name.trim()&&form.categories.length&&(form.mode==='online'||form.history_tags.length))
function submit(){if(ready.value)emit('submit',{...form,categories:[...form.categories],history_tags:[...form.history_tags]})}
</script>
<template>
  <div class="form-layout">
    <form class="panel task-form" @submit.prevent="submit">
      <h2>执行方式</h2>
      <div class="mode-options">
        <label class="mode" :class="{chosen:form.mode==='history'}"><input type="radio" v-model="form.mode" value="history"><span><strong>历史复核</strong><small>历史数据 · 不调用模型</small></span></label>
        <label class="mode" :class="{chosen:form.mode==='online'}"><input type="radio" v-model="form.mode" value="online"><span><strong>在线选品</strong><small>联网采集 · 按预算执行</small></span></label>
      </div>
      <div class="divider"></div>
      <label class="field">任务名称<input v-model="form.name" maxlength="80" required placeholder="例如：本周男士配饰复核"></label>
      <fieldset v-if="form.mode==='history'"><legend>历史批次</legend><div class="inline-checks"><label v-for="tag in catalog.history" :key="tag.id"><input type="checkbox" :value="tag.id" v-model="form.history_tags">{{tag.id}}</label></div><p class="muted" v-if="!catalog.history.length">未找到历史批次，请检查数据目录配置。</p></fieldset>
      <div v-else class="source-info"><strong>数据来源：义乌购</strong><p>使用现有公开数据通道。能否获取数据，以任务执行结果为准。</p><p v-if="!catalog.vision_available">未找到原视觉模型脚本，本次仅采集，评分将标记为待补充。</p></div>
      <div class="section-line"><h3>已知选品方向</h3><div><button type="button" class="text-button" @click="form.categories=[...available]">全选</button><span class="muted"> / </span><button type="button" class="text-button" @click="form.categories=[]">清空</button></div></div>
      <div class="category-groups">
        <div class="category-row" v-for="(items,major) in groups" :key="major">
          <strong>{{major}}</strong><div class="inline-checks"><label v-for="cat in items" :key="cat.id" :class="{disabled:!available.has(cat.id)}"><input type="checkbox" :value="cat.id" v-model="form.categories" :disabled="!available.has(cat.id)">{{cat.id}}</label></div>
        </div>
      </div>
      <p class="hint" v-if="form.mode==='history'">灰色品类在所选历史批次中没有记录。</p>
      <div v-if="form.mode==='online'" class="budget-grid">
        <label class="field">开放探索占来源请求比例（%）<input v-model.number="form.exploration_ratio" type="number" min="0" max="60" required></label>
        <label class="field">每类搜索词组数<input type="number" v-model.number="form.search_queries" min="1" max="4" required></label>
        <label class="field">每词搜索页数<input type="number" v-model.number="form.search_pages" min="1" max="3" required></label>
        <label class="field">每类去重候选池上限<input type="number" v-model.number="form.candidate_pool" min="10" max="180" required></label>
        <label class="field">每类进入详情和初筛的上限<input type="number" v-model.number="form.per_category" min="1" max="30" required></label>
        <label class="field">来源请求上限<input type="number" v-model.number="form.request_limit" min="1" max="200" required></label>
        <label class="field">模型调用上限<input type="number" v-model.number="form.model_limit" min="0" max="100" :disabled="!catalog.vision_available" required></label>
        <label class="field">优选款最多评估次数<select v-model.number="form.repeats"><option :value="1">1 次</option><option :value="2">2 次</option><option :value="3">3 次，取中位数</option></select></label>
      </div>
      <p class="hint" v-if="form.mode==='online'">模型次数含超时重试预留；图片下载不计入来源请求。默认将30%的来源请求用于新方向探索，仍受整轮总预算限制；设为0可关闭。未知小类商品会保留待复核。所有品类先轮流初筛，余量用于深评。</p>
      <p class="notice" v-if="form.mode==='online'">当前整轮最多支持 {{Math.floor(form.model_limit/2)}} 次图片评估（含重试预留），优选深评共用此额度；候选初筛预算不足会明确标注。来源请求先分配探索比例，剩余按所选品类分配；搜索与详情共同消耗。</p>
      <label class="field compact">最长运行时间（分钟）<input type="number" v-model.number="form.timeout_minutes" min="1" max="120" required></label>
      <div class="form-footer"><p>{{form.mode==='history'?'历史复核保留原始证据时间，过期商品需要重新核验。':'在线任务可能产生模型费用，达到上限后保留部分结果。'}}</p><button class="primary" :disabled="!ready||busy">{{busy?'正在提交…':form.mode==='history'?'开始复核':'开始在线选品'}}</button></div>
    </form>
    <aside class="panel summary"><h2>本次任务</h2><dl><div><dt>模式</dt><dd>{{form.mode==='history'?'历史复核':'在线选品'}}</dd></div><div><dt>品类</dt><dd>{{form.categories.length}} 个</dd></div><div><dt>来源</dt><dd>{{form.mode==='history'?'已有批次':'义乌购'}}</dd></div><div><dt>模型调用</dt><dd>{{form.mode==='history'?'0 次':'最多 '+form.model_limit+' 次'}}</dd></div></dl><p class="summary-note">任务提交后，关闭网页仍会继续运行。退出本地服务会中断任务。</p></aside>
  </div>
</template>
