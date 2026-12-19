<script setup>
import { ref } from 'vue' // 导入响应式引用工具，用于控制历史会话重命名输入态

// 定义侧边栏接收的外部状态属性
defineProps({
  sessionId: { // 当前活动会话的唯一 ID
    type: String, // 字符串类型
    required: true, // 必传
  },
  sessions: { // 从后端数据库加载的历史会话摘要列表
    type: Array, // 数组类型
    default: () => [], // 默认空数组
  },
  isStreaming: { // 当前是否正处于流式推理中（用于禁用切换与重复点击）
    type: Boolean, // 布尔类型
    default: false, // 默认未在推理
  },
})

// 声明向父组件抛出的交互事件
const emit = defineEmits([
  'new-session', // 新建空白会话
  'select-session', // 切换并加载某个历史会话
  'rename-session', // 重命名指定历史会话
  'delete-session', // 软删除指定历史会话
])

const editingId = ref('') // 当前正处于行内重命名编辑态的会话 ID
const editingTitle = ref('') // 重命名输入框的临时标题文本

/**
 * 将后端返回的 UTC ISO 时间格式化为简洁的本地时间（如 12-19 09:15）
 * @param {string} isoText ISO-8601 时间字符串
 * @returns {string} 精简时间文本
 */
function formatShortTime(isoText) {
  if (!isoText) return '' // 空值直接返回
  const d = new Date(isoText) // 转为本地时区 Date 对象
  if (Number.isNaN(d.getTime())) return '' // 非法日期兜底
  const mm = String(d.getMonth() + 1).padStart(2, '0') // 两位月份
  const dd = String(d.getDate()).padStart(2, '0') // 两位日期
  const hh = String(d.getHours()).padStart(2, '0') // 两位小时
  const mi = String(d.getMinutes()).padStart(2, '0') // 两位分钟
  return `${mm}-${dd} ${hh}:${mi}` // 返回紧凑格式
}

/**
 * 进入某个历史会话的行内重命名编辑态
 * @param {Object} sess 会话摘要对象
 */
function startRename(sess) {
  editingId.value = sess.id // 记录当前编辑 ID
  editingTitle.value = sess.title // 预填原标题
}

/**
 * 提交重命名修改并退出编辑态
 * @param {string} id 目标会话 ID
 */
function commitRename(id) {
  const nextTitle = editingTitle.value.trim() // 去除首尾空白
  editingId.value = '' // 退出编辑态
  if (nextTitle) { // 非空才通知父组件调用后端 PATCH
    emit('rename-session', { id, title: nextTitle }) // 触发父组件持久化新标题
  }
}

/**
 * 取消当前行内重命名
 */
function cancelRename() {
  editingId.value = '' // 清空编辑状态
  editingTitle.value = '' // 清空临时标题
}
</script>

<template>
  <!-- 左侧边栏：新建对话与持久化历史会话列表 -->
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-title">
        <span>CodeLoom</span>
        <span class="milestone-tag">M4·Multi</span>
      </div>
      <p class="brand-sub">代码库理解与修 Bug Web Agent</p>
    </div>

    <!-- 一键新建空白会话按钮 -->
    <button type="button" class="btn-new-chat" :disabled="isStreaming" @click="emit('new-session')">
      + 新建对话
    </button>

    <!-- 持久化历史会话列表 -->
    <div class="sidebar-section history-section">
      <div class="section-label">历史对话 ({{ sessions.length }})</div>
      <div v-if="sessions.length === 0" class="history-empty">暂无历史记录，发一条消息自动保存</div>
      <ul v-else class="session-list">
        <li
          v-for="sess in sessions"
          :key="sess.id"
          class="session-item"
          :class="{ 'is-active': sess.id === sessionId }"
        >
          <!-- 行内重命名输入模式 -->
          <div v-if="editingId === sess.id" class="session-rename-box">
            <input
              v-model="editingTitle"
              type="text"
              class="session-rename-input"
              maxlength="100"
              @keyup.enter="commitRename(sess.id)"
              @keyup.esc="cancelRename"
            />
            <button type="button" class="icon-btn" title="保存" @click="commitRename(sess.id)">✓</button>
            <button type="button" class="icon-btn" title="取消" @click="cancelRename">✕</button>
          </div>

          <!-- 常规会话条目展示：点击切换，悬停显示改名/删除图标 -->
          <template v-else>
            <button
              type="button"
              class="session-main-btn"
              :disabled="isStreaming"
              :title="sess.title"
              @click="emit('select-session', sess.id)"
            >
              <span class="session-title">{{ sess.title }}</span>
              <span class="session-meta">{{ formatShortTime(sess.updated_at) }} · {{ sess.message_count }} 条</span>
            </button>
            <div class="session-actions">
              <button
                type="button"
                class="icon-btn"
                title="重命名"
                :disabled="isStreaming"
                @click.stop="startRename(sess)"
              >
                ✎
              </button>
              <button
                type="button"
                class="icon-btn is-del"
                title="删除会话"
                :disabled="isStreaming"
                @click.stop="emit('delete-session', sess.id)"
              >
                ✕
              </button>
            </div>
          </template>
        </li>
      </ul>
    </div>
  </aside>
</template>
