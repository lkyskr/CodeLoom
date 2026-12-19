<script setup>
import { ref } from 'vue' // 导入响应式引用工具，用于控制工具清单与重命名输入态

// 定义侧边栏接收的外部状态属性
defineProps({
  config: { // 后端返回的运行配置、数据库方言与工具清单对象
    type: Object, // 对象类型
    default: null, // 尚未加载完成时为 null
  },
  repoPath: { // 当前输入框中选定的目标代码仓库路径
    type: String, // 字符串类型
    default: '', // 默认为空串
  },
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
  'update:repoPath', // 更新仓库路径
  'new-session', // 新建空白会话
  'select-session', // 切换并加载某个历史会话
  'rename-session', // 重命名指定历史会话
  'delete-session', // 软删除指定历史会话
  'pick-prompt', // 点选快捷提问
])

const toolsExpanded = ref(false) // 控制已挂载工具清单默认收起，把空间让给历史会话列表
const editingId = ref('') // 当前正处于行内重命名编辑态的会话 ID
const editingTitle = ref('') // 重命名输入框的临时标题文本

// 预设的典型源码探索问题，方便一键验证 Agent 多步工具调用闭环
const quickPrompts = [
  '帮我梳理这个项目的目录结构、技术栈和核心入口文件', // 验证 list_dir + read_file 组合
  '详细解释 backend/agent/loop.py 是如何实现原生 ReAct 和流式 tool_calls 拼接的', // 验证源码精读
  '查看最近的 Git 提交记录，并总结项目演进情况', // 验证 git_log 工具
]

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
    emit('rename-session', { id, title: nextTitle })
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
  <!-- 左侧边栏：新建对话、历史会话持久化列表、工作区路径与运行状态 -->
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-title">
        <span>zhc_agent</span>
        <span class="milestone-tag">M1+DB</span>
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

    <!-- 目标代码仓库路径输入框 -->
    <div class="sidebar-section">
      <label class="section-label" for="repo-input">目标代码仓库路径</label>
      <input
        id="repo-input"
        type="text"
        class="repo-input"
        :value="repoPath"
        :disabled="isStreaming"
        placeholder="输入本地 Git 仓库绝对路径或 ."
        @input="emit('update:repoPath', $event.target.value)"
      />
    </div>

    <!-- 后端模型与数据库持久化运行状态 -->
    <div class="sidebar-section">
      <div class="section-label">运行状态</div>
      <div v-if="config" class="status-card">
        <div class="status-line">
          <span class="dot" :class="config.llm_configured ? 'dot-ok' : 'dot-warn'"></span>
          <span>{{ config.llm_configured ? '模型已配置' : '待配置 .env API Key' }}</span>
        </div>
        <div class="status-kv"><span>模型</span><code>{{ config.llm_model }}</code></div>
        <div class="status-kv"><span>持久化库</span><code>{{ config.db_dialect }}</code></div>
        <div class="status-kv"><span>最大步数</span><code>{{ config.max_agent_steps }}</code></div>
      </div>
      <div v-else class="status-card muted">正在连接后端 http://127.0.0.1:8000 ...</div>
    </div>

    <!-- 可折叠的已挂载工具清单 -->
    <div class="sidebar-section">
      <button type="button" class="section-toggle" @click="toolsExpanded = !toolsExpanded">
        <span class="section-label">已挂载工具 ({{ config?.tools?.length || 0 }})</span>
        <span class="section-toggle-arrow">{{ toolsExpanded ? '▾' : '▸' }}</span>
      </button>
      <ul v-if="toolsExpanded" class="tool-list">
        <li v-for="t in config?.tools || []" :key="t.name" class="tool-list-item" :title="t.description">
          <code>{{ t.name }}</code>
          <span class="tool-list-desc">{{ t.description }}</span>
        </li>
      </ul>
    </div>

    <!-- 一键快捷提问区 -->
    <div class="sidebar-section">
      <div class="section-label">快捷提问</div>
      <div class="prompt-list">
        <button
          v-for="p in quickPrompts"
          :key="p"
          type="button"
          class="prompt-chip"
          :disabled="isStreaming"
          @click="emit('pick-prompt', p)"
        >
          {{ p }}
        </button>
      </div>
    </div>
  </aside>
</template>
