<script setup>
import { computed, ref } from 'vue' // 导入 Vue 3 计算属性与响应式开关

// 定义步骤进度卡片入参
const props = defineProps({
  steps: { // 有序步骤列表（每项含 title 与 status）
    type: Array, // 数组类型
    default: () => [], // 默认空数组
  },
})

const isExpanded = ref(true) // 步骤进度卡片默认展开，直观呈现每步 Loading 推进

// 统计已完成步骤数
const doneCount = computed(() =>
  props.steps.filter((s) => s.status === 'done' || s.status === 'skipped').length,
)

// 判断当前是否仍有步骤处于执行中（Loading）或等待审批
const hasActiveStep = computed(() =>
  props.steps.some((s) => s.status === 'in_progress' || s.status === 'waiting_approval'),
)

/**
 * 将步骤状态枚举映射为中文状态标签（用于状态徽章提示）
 * @param {string} status 步骤状态
 * @returns {string} 中文标签
 */
function statusText(status) {
  if (status === 'in_progress') return '执行中' // 蓝色 Loading
  if (status === 'waiting_approval') return '等待审批' // 黄色挂起态
  if (status === 'done') return '已完成' // 绿色打勾
  if (status === 'failed') return '失败' // 红色异常
  if (status === 'skipped') return '已跳过' // 灰色跳过
  return '待执行' // 默认 pending
}
</script>

<template>
  <!-- 常驻步骤进度卡片：清晰展示 Agent 规划的步骤与每步 Loading 状态 -->
  <div v-if="steps.length > 0" class="plan-card" :class="{ 'is-active': hasActiveStep }">
    <button type="button" class="plan-card-head" @click="isExpanded = !isExpanded">
      <span class="plan-head-left">
        <span v-if="hasActiveStep" class="plan-spinner is-sm" />
        <span v-else class="plan-done-dot">✓</span>
        <span class="plan-head-title">执行计划</span>
        <span class="plan-head-count">{{ doneCount }} / {{ steps.length }}</span>
      </span>
      <span class="thinking-chevron" :class="{ 'is-open': isExpanded }">⌄</span>
    </button>

    <ul v-if="isExpanded" class="plan-step-list">
      <li
        v-for="(step, idx) in steps"
        :key="`${idx}_${step.title}`"
        class="plan-step-item"
        :class="`is-${step.status || 'pending'}`"
      >
        <span class="plan-step-icon">
          <span v-if="step.status === 'in_progress'" class="plan-spinner" />
          <span v-else-if="step.status === 'waiting_approval'" class="plan-icon-wait">⏸</span>
          <span v-else-if="step.status === 'done'" class="plan-icon-done">✓</span>
          <span v-else-if="step.status === 'failed'" class="plan-icon-fail">✕</span>
          <span v-else-if="step.status === 'skipped'" class="plan-icon-skip">—</span>
          <span v-else class="plan-icon-pending">○</span>
        </span>
        <span class="plan-step-title">{{ step.title }}</span>
        <span class="plan-step-badge">{{ statusText(step.status) }}</span>
      </li>
    </ul>
  </div>
</template>
