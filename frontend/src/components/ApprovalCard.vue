<script setup>
import { computed, ref } from 'vue' // 导入响应式与计算属性 API

// 定义 HITL 人工审批面板入参
const props = defineProps({
  approval: { // 待审批对象（含 approval_id、tool_name、preview 等）
    type: Object, // 对象类型
    required: true, // 必传
  },
  busy: { // 是否正在提交审批或流式恢复中
    type: Boolean, // 布尔类型
    default: false, // 默认空闲
  },
})

// 向父组件抛出批准或拒绝事件
const emit = defineEmits(['decide'])

const reasonText = ref('') // 可选审批附言或拒绝理由输入

// 将 Unified Diff 拆分为带高亮类别的行数组，便于渲染红绿对比
const diffLines = computed(() => {
  const raw = props.approval?.preview?.diff || '' // 读取 Diff 原文
  if (!raw) return [] // 无内容返回空数组
  return String(raw).split('\n').map((line, idx) => { // 逐行标注 Diff 样式类
    let cls = 'diff-ctx' // 默认上下文行
    if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-file' // 文件头
    else if (line.startsWith('@@')) cls = 'diff-hunk' // 块定位头
    else if (line.startsWith('+')) cls = 'diff-add' // 新增行（绿底）
    else if (line.startsWith('-')) cls = 'diff-del' // 删除行（红底）
    return { key: idx, text: line, cls } // 返回渲染行对象
  })
})

/**
 * 提交人工审批决定（批准执行或拒绝并附理由）
 * @param {boolean} approved 是否批准
 */
function submitDecision(approved) {
  if (props.busy) return // 防重入
  emit('decide', { // 抛出审批载荷
    approvalId: props.approval.approval_id, // 审批 ID
    approved, // 决议
    reason: reasonText.value.trim(), // 可选理由
  })
}
</script>

<template>
  <!-- HITL 高危操作审批面板：高亮展示文件 Unified Diff 或受控终端命令 -->
  <div class="approval-card">
    <div class="approval-head">
      <div class="approval-title-row">
        <span class="approval-pill">需人工审批</span>
        <span class="approval-tool">{{ approval.tool_name }}</span>
        <span v-if="approval.preview?.kind === 'diff'" class="approval-file">
          {{ approval.preview.file_path }}
          <span class="diff-stat-add">+{{ approval.preview.added_lines ?? 0 }}</span>
          <span class="diff-stat-del">-{{ approval.preview.removed_lines ?? 0 }}</span>
        </span>
      </div>
      <span class="approval-id">{{ approval.approval_id }}</span>
    </div>

    <!-- 1. edit_file 的红绿高亮 Unified Diff 预览 -->
    <div v-if="approval.preview?.kind === 'diff'" class="approval-diff-box">
      <div v-for="ln in diffLines" :key="ln.key" class="diff-line" :class="ln.cls">{{ ln.text }}</div>
    </div>

    <!-- 2. run_shell 的受控命令与工作目录预览 -->
    <div v-else-if="approval.preview?.kind === 'shell'" class="approval-shell-box">
      <div class="approval-shell-cmd">$ {{ approval.preview.command }}</div>
      <div class="approval-shell-meta">
        <span>工作目录：{{ approval.preview.cwd }}</span>
        <span>超时上限：{{ approval.preview.timeout_sec }}s</span>
      </div>
    </div>

    <!-- 3. 其他高危工具通用 JSON 入参兜底预览 -->
    <pre v-else class="tool-pre">{{ approval.arguments }}</pre>

    <!-- 底部理由输入与批准/拒绝操作按钮 -->
    <div class="approval-footer">
      <input
        v-model="reasonText"
        type="text"
        class="approval-reason-input"
        :disabled="busy"
        placeholder="可选：填写拒绝理由或补充说明给 Agent（批准时可留空）"
      />
      <div class="approval-btns">
        <button type="button" class="btn-approve" :disabled="busy" @click="submitDecision(true)">
          {{ busy ? '执行中...' : '✓ 批准执行' }}
        </button>
        <button type="button" class="btn-reject" :disabled="busy" @click="submitDecision(false)">
          ✕ 拒绝
        </button>
      </div>
    </div>
  </div>
</template>
