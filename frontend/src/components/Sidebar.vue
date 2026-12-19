<script setup>
// 定义侧边栏接收的外部状态属性
defineProps({
  config: { // 后端返回的运行配置与工具清单对象
    type: Object, // 对象类型
    default: null, // 尚未加载完成时为 null
  },
  repoPath: { // 当前输入框中选定的目标代码仓库路径
    type: String, // 字符串类型
    default: '', // 默认为空串
  },
  sessionId: { // 当前多轮对话的会话唯一 ID
    type: String, // 字符串类型
    required: true, // 必传
  },
  isStreaming: { // 当前是否正处于流式推理中（用于禁用切换与重复点击）
    type: Boolean, // 布尔类型
    default: false, // 默认未在推理
  },
})

// 声明向父组件抛出的事件：更新仓库路径、新建会话、点选快捷提问
const emit = defineEmits(['update:repoPath', 'new-session', 'pick-prompt'])

// 预设的典型源码探索问题，方便一键验证 Agent 多步工具调用闭环
const quickPrompts = [
  '帮我梳理这个项目的目录结构、技术栈和核心入口文件', // 验证 list_dir + read_file 组合
  '详细解释 backend/agent/loop.py 是如何实现原生 ReAct 和流式 tool_calls 拼接的', // 验证源码精读
  '检查一下当前项目有哪些已注册工具，它们各自做了哪些安全与防截断保护？', // 验证 grep_search + read_file
  '查看最近的 Git 提交记录，并总结项目演进情况', // 验证 git_log 工具
]
</script>

<template>
  <!-- 左侧边栏：展示运行状态、目标仓库输入、已挂载工具与快捷提问 -->
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-title">
        <span>zhc_agent</span>
        <span class="milestone-tag">M1</span>
      </div>
      <p class="brand-sub">代码库理解与修 Bug Web Agent</p>
    </div>

    <!-- 后端模型连接与配置状态 -->
    <div class="sidebar-section">
      <div class="section-label">运行状态</div>
      <div v-if="config" class="status-card">
        <div class="status-line">
          <span class="dot" :class="config.llm_configured ? 'dot-ok' : 'dot-warn'"></span>
          <span>{{ config.llm_configured ? '模型已配置' : '待配置 .env API Key' }}</span>
        </div>
        <div class="status-kv"><span>模型</span><code>{{ config.llm_model }}</code></div>
        <div class="status-kv"><span>最大步数</span><code>{{ config.max_agent_steps }}</code></div>
      </div>
      <div v-else class="status-card muted">正在连接后端 http://127.0.0.1:8000 ...</div>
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

    <!-- 后端动态返回的已注册工具列表 -->
    <div class="sidebar-section">
      <div class="section-label">已挂载工具 ({{ config?.tools?.length || 0 }})</div>
      <ul class="tool-list">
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

    <!-- 底部会话 ID 与重置按钮 -->
    <div class="sidebar-footer">
      <div class="session-id">Session: <code>{{ sessionId.slice(0, 8) }}</code></div>
      <button type="button" class="btn-secondary" :disabled="isStreaming" @click="emit('new-session')">
        + 新建会话
      </button>
    </div>
  </aside>
</template>
