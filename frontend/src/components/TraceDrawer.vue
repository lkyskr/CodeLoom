<script setup>
import { computed, reactive, ref, watch } from 'vue' // 导入 Vue 3 响应式工具
import { fetchTraceDetail, fetchTraces } from '../api/agent' // 导入 Trace 查询 API

// 定义观测面板入参
const props = defineProps({
  open: { // 抽屉展开态
    type: Boolean,
    default: false,
  },
  sessionId: { // 当前活动会话 ID
    type: String,
    default: '',
  },
})

const emit = defineEmits(['close']) // 关闭面板事件

const scopeCurrentOnly = ref(true) // 过滤开关：仅看当前会话或查看全部会话
const overview = ref(null) // 汇总指标概览
const traces = ref([]) // Trace 列表
const selectedTrace = ref(null) // 当前选中的 Trace 主详情
const selectedSpans = ref([]) // 当前选中 Trace 的有序子 Span 数组
const expandedSpans = reactive({}) // 记录单条 Span 是否展开入参/输出预览
const errorMsg = ref('') // 报错文案

// 计算瀑布流总时间基准（毫秒），避免除零
const timelineMaxMs = computed(() => {
  const base = Number(selectedTrace.value?.duration_ms || 0) // 主 Trace 总耗时
  const maxEnd = selectedSpans.value.reduce(
    (acc, s) => Math.max(acc, Number(s.start_offset_ms || 0) + Number(s.duration_ms || 0)),
    base,
  )
  return Math.max(1, maxEnd) // 至少 1ms
})

/**
 * 拉取 Trace 概览与列表，并默认自动选中最新一条加载瀑布流
 */
async function loadTraceList() {
  errorMsg.value = '' // 清空旧报错
  try {
    const data = await fetchTraces(scopeCurrentOnly.value ? props.sessionId : '', 30) // 查询后端
    overview.value = data.overview || null // 更新汇总卡片
    traces.value = data.items || [] // 更新列表
    if (traces.value.length > 0) { // 默认展开最新一条 Trace 详情
      await selectTrace(traces.value[0].trace_id)
    } else {
      selectedTrace.value = null
      selectedSpans.value = []
    }
  } catch (err) {
    errorMsg.value = err.message
  }
}

/**
 * 加载指定 trace_id 的子 Span 瀑布流详情
 * @param {string} traceId 目标 Trace ID
 */
async function selectTrace(traceId) {
  try {
    const detail = await fetchTraceDetail(traceId) // 拉取详情
    selectedTrace.value = detail.trace // 更新选中主表
    selectedSpans.value = detail.spans || [] // 更新 Span 数组
  } catch (err) {
    errorMsg.value = err.message
  }
}

/**
 * 计算单个 Span 在瀑布流轨道中的左偏移与宽度百分比
 * @param {Object} span 子步骤 Span 对象
 * @returns {{left: string, width: string}} CSS 定位样式
 */
function barStyle(span) {
  const total = timelineMaxMs.value // 总基准毫秒
  const leftPct = Math.min(96, (Number(span.start_offset_ms || 0) / total) * 100) // 左偏移百分比
  const widthPct = Math.max(3, Math.min(100 - leftPct, (Number(span.duration_ms || 0) / total) * 100)) // 最小可见宽度 3%
  return { left: `${leftPct.toFixed(1)}%`, width: `${widthPct.toFixed(1)}%` } // 返回内联样式
}

/**
 * 切换单条 Span 入参/输出详情展开状态
 * @param {number} spanId Span 主键
 */
function toggleSpan(spanId) {
  expandedSpans[spanId] = !expandedSpans[spanId]
}

// 面板打开或切换过滤范围时自动刷新数据
watch(
  () => [props.open, scopeCurrentOnly.value],
  ([isOpen]) => {
    if (isOpen) loadTraceList()
  },
)
</script>

<template>
  <!-- M5 右侧滑出式全链路 Trace 观测视图（耗时瀑布流 + Token 分布 + 费用统计） -->
  <div v-if="open" class="kb-backdrop" @click.self="emit('close')">
    <aside class="kb-drawer trace-drawer">
      <header class="kb-header">
        <div>
          <div class="kb-title">全链路可观测性面板（M5 · Trace & Spans）</div>
          <div class="kb-subtitle">按步骤展示 LLM/工具耗时瀑布流、Token 分布、工具成功率与估算费用</div>
        </div>
        <button type="button" class="icon-btn" title="关闭面板" @click="emit('close')">✕</button>
      </header>

      <div class="kb-body">
        <!-- 范围切换与刷新 -->
        <div class="kb-actions">
          <button
            type="button"
            :class="scopeCurrentOnly ? 'btn-primary' : 'btn-ghost'"
            @click="scopeCurrentOnly = true"
          >
            当前会话
          </button>
          <button
            type="button"
            :class="!scopeCurrentOnly ? 'btn-primary' : 'btn-ghost'"
            @click="scopeCurrentOnly = false"
          >
            全部会话
          </button>
          <button type="button" class="btn-ghost" @click="loadTraceList">刷新</button>
        </div>

        <div v-if="errorMsg" class="kb-alert is-err">{{ errorMsg }}</div>

        <!-- 汇总指标网格 -->
        <section v-if="overview" class="kb-card">
          <div class="kb-metrics-grid">
            <div class="kb-metric">
              <span class="kb-metric-label">Trace 总数 / 平均步数</span>
              <span class="kb-metric-val">{{ overview.total_traces }} 次 · {{ overview.avg_steps }} 步</span>
            </div>
            <div class="kb-metric">
              <span class="kb-metric-label">工具成功率 ({{ overview.total_tool_calls }} 次)</span>
              <span class="kb-metric-val is-ok">{{ overview.tool_success_rate }}%</span>
            </div>
            <div class="kb-metric">
              <span class="kb-metric-label">累计 Tokens</span>
              <span class="kb-metric-val kb-mono">{{ overview.total_tokens }}</span>
            </div>
            <div class="kb-metric">
              <span class="kb-metric-label">估算费用 / 平均耗时</span>
              <span class="kb-metric-val kb-mono">${{ overview.total_cost_usd.toFixed(5) }} · {{ overview.avg_duration_ms }}ms</span>
            </div>
          </div>
        </section>

        <!-- Trace 列表 -->
        <section class="kb-card">
          <div class="kb-section-title">调用记录 ({{ traces.length }})</div>
          <div v-if="traces.length === 0" class="muted">暂无 Trace 记录，发送任意对话后自动采集。</div>
          <div v-else class="trace-list">
            <button
              v-for="item in traces"
              :key="item.trace_id"
              type="button"
              class="trace-row-btn"
              :class="{ 'is-selected': selectedTrace?.trace_id === item.trace_id }"
              @click="selectTrace(item.trace_id)"
            >
              <span class="trace-query">{{ item.user_query || item.trace_id }}</span>
              <span class="trace-meta">
                {{ item.total_steps }}步 · {{ item.total_tool_calls }}工具 · {{ item.total_tokens }}tok · {{ item.duration_ms }}ms
              </span>
            </button>
          </div>
        </section>

        <!-- 选中 Trace 的子 Span 瀑布流详情 -->
        <section v-if="selectedTrace" class="kb-card">
          <div class="kb-section-title">
            Span 耗时瀑布流（{{ selectedTrace.trace_id }} · 总耗时 {{ selectedTrace.duration_ms }}ms）
          </div>
          <div v-if="selectedSpans.length === 0" class="muted">该 Trace 暂无子 Span 明细。</div>
          <div v-else class="waterfall-list">
            <div v-for="sp in selectedSpans" :key="sp.id" class="waterfall-item">
              <button type="button" class="waterfall-row" @click="toggleSpan(sp.id)">
                <span class="span-type-badge" :class="`is-${sp.span_type}`">{{ sp.span_type.toUpperCase() }}</span>
                <span class="span-name" :title="sp.name">{{ sp.name }}</span>
                <div class="waterfall-track">
                  <div
                    class="waterfall-bar"
                    :class="[`is-${sp.span_type}`, { 'is-err': sp.status === 'error' }]"
                    :style="barStyle(sp)"
                  />
                </div>
                <span class="span-dur">{{ sp.duration_ms }}ms</span>
                <span v-if="sp.total_tokens > 0" class="span-tok">{{ sp.total_tokens }}t</span>
              </button>

              <div v-if="expandedSpans[sp.id]" class="citation-card-body">
                <div class="citation-score-detail">
                  Step {{ sp.step }} · offset +{{ sp.start_offset_ms }}ms · status={{ sp.status }}
                  <span v-if="sp.total_tokens > 0"> · in={{ sp.prompt_tokens }} / out={{ sp.completion_tokens }}</span>
                </div>
                <div v-if="sp.input_preview" class="action-detail-block">
                  <div class="tool-section-title">输入摘要</div>
                  <pre class="tool-pre">{{ sp.input_preview }}</pre>
                </div>
                <div v-if="sp.output_preview" class="action-detail-block">
                  <div class="tool-section-title">输出摘要</div>
                  <pre class="tool-pre tool-output">{{ sp.output_preview }}</pre>
                </div>
              </div>
            </div>
          </div>
        </section>
      </div>
    </aside>
  </div>
</template>
