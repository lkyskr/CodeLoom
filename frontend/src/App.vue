<script setup>
import { nextTick, onMounted, ref } from 'vue' // 导入 Vue 3 生命周期钩子、响应式状态与 DOM 刷新工具
import {
  deleteSession, // 软删除会话 API
  fetchConfig, // 拉取后端配置与数据库方言 API
  fetchRagStatus, // 拉取 M2 知识库索引状态 API
  fetchSessionMessages, // 加载历史会话完整记录 API
  fetchSessions, // 拉取历史会话列表 API
  renameSession, // 重命名会话 API
  streamApprovalDecision, // M3 HITL 审批决议与 SSE 断点恢复客户端
  streamChat, // SSE 流式对话客户端
} from './api/agent'
import ChatMessage from './components/ChatMessage.vue' // 导入消息渲染组件
import KnowledgeBasePanel from './components/KnowledgeBasePanel.vue' // 导入 M2 知识库管理抽屉面板
import MemoryMcpDrawer from './components/MemoryMcpDrawer.vue' // 导入 M4 长期记忆与 MCP 动态工具抽屉面板
import Sidebar from './components/Sidebar.vue' // 导入左侧边栏组件
import TraceDrawer from './components/TraceDrawer.vue' // 导入 M5 全链路 Trace 瀑布流观测面板

const ACTIVE_SESSION_STORAGE_KEY = 'codeloom_active_session_id' // 浏览器本地仅保存当前选中会话指针（真实数据在服务端数据库）

/**
 * 生成唯一的客户端会话 ID，用于后端区分多轮对话历史
 * @returns {string} UUID 或时间戳随机串
 */
function makeSessionId() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) { // 现代浏览器优先使用原生 UUID v4
    return crypto.randomUUID() // 返回标准 UUID
  }
  return `sess_${Date.now()}_${Math.random().toString(16).slice(2, 8)}` // 兼容降级方案
}

/**
 * 同步当前选中会话 ID 到 localStorage，确保页面刷新后自动恢复同一对话
 * @param {string} id 会话 ID
 */
function saveActiveSessionPointer(id) {
  try { // 防范隐私模式 localStorage 异常
    window.localStorage.setItem(ACTIVE_SESSION_STORAGE_KEY, id) // 写入当前指针
  } catch { // 忽略存储权限异常
    // 静默跳过
  }
}

/**
 * 读取上次浏览的会话 ID 指针
 * @returns {string} 上次保存的 ID 或空串
 */
function readActiveSessionPointer() {
  try { // 读取本地指针
    return window.localStorage.getItem(ACTIVE_SESSION_STORAGE_KEY) || '' // 返回已保存值或空串
  } catch { // 忽略异常
    return ''
  }
}

const config = ref(null) // 后端返回的配置与工具元信息
const configError = ref('') // 拉取后端配置失败时的错误文案
const repoPath = ref('') // 当前用户指定的目标代码仓库路径
const ragStatus = ref(null) // M2 代码知识库索引状态（Qdrant 连通性、已索引文件数等）
const kbOpen = ref(false) // 知识库管理抽屉面板的展开开关
const m4DrawerOpen = ref(false) // M4 长期记忆与 MCP 管理抽屉开关
const traceDrawerOpen = ref(false) // M5 全链路 Trace 观测面板开关
const planningMode = ref(true) // M3 规划模式开关（默认开启：复杂任务先列步骤再逐步 Loading 执行）
const executionMode = ref('single') // M4 执行模式：single（单 Agent）或 multi_agent（Planner->Coder->Reviewer）
const sessionId = ref(readActiveSessionPointer() || makeSessionId()) // 当前活动会话 ID
const sessions = ref([]) // 从后端数据库加载的活跃历史会话列表
const messages = ref([]) // 当前会话的消息展示列表
const inputText = ref('') // 底部输入框当前文本
const isStreaming = ref(false) // 标记是否正在接收 SSE 流式响应
const chatListRef = ref(null) // 对话滚动容器的 DOM 引用
const autoScrollEnabled = ref(true) // 是否允许流式输出时自动贴底滚动（用户向上滚动后自动暂停）
const AUTO_SCROLL_THRESHOLD = 48 // 判定用户回到容器底部的像素容差阈值
let isProgrammaticScroll = false // 标记当前 scroll 事件是否由代码自动滚动触发，避免误判为用户操作
let abortController = null // 用于支持用户中途点击“停止生成”的控制器

/**
 * 监听鼠标滚轮事件：用户一旦向上滚动，立即解除自动贴底锁定，避免与流式滚动抢夺控制权
 * @param {WheelEvent} e 鼠标滚轮事件对象
 */
function handleChatWheel(e) {
  if (e.deltaY < 0) { // 滚轮向上滚动
    autoScrollEnabled.value = false // 立即暂停自动贴底滚动
  }
}

/**
 * 监听对话区滚动事件：区分用户主动浏览与回到最底部，动态开关自动贴底滚动
 */
function handleChatScroll() {
  const el = chatListRef.value // 获取滚动容器 DOM
  if (!el || isProgrammaticScroll) return // 未挂载或代码触发滚动时跳过
  const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight // 计算当前视口距底部的像素距离
  autoScrollEnabled.value = distanceFromBottom <= AUTO_SCROLL_THRESHOLD // 仅在用户滚回底部阈值内时重新恢复自动滚动
}

/**
 * 等待 Vue 完成本轮 DOM 更新后，按需将对话列表滚动至底部
 * @param {boolean} force 是否强制滚动到底部（如用户刚发送新消息或点击“回到底部”按钮）
 */
async function scrollToBottom(force = false) {
  if (!force && !autoScrollEnabled.value) return // 用户正在上方翻看历史时直接跳过自动滚动
  await nextTick() // 等待响应式数据映射为最新 DOM
  const el = chatListRef.value // 获取滚动容器 DOM
  if (!el || (!force && !autoScrollEnabled.value)) return // 再次检查，防止等待期间用户刚好向上滚动
  isProgrammaticScroll = true // 标记即将执行程序化滚动
  el.scrollTop = el.scrollHeight // 将滚动条定位到最底端
  window.requestAnimationFrame(() => { // 下一帧释放程序化滚动锁，恢复监听用户手动滚动
    isProgrammaticScroll = false // 解除标记
  })
}

/**
 * 点击浮动“回到底部”按钮时重新锁定自动滚动并立即跳到底部
 */
function jumpToBottom() {
  autoScrollEnabled.value = true // 重新开启流式自动跟随
  scrollToBottom(true) // 强制滚动到最新内容底部
}

/**
 * 向后端查询当前目标仓库的 M2 知识库索引状态与 Qdrant 连通性
 */
async function loadRagStatus() {
  try { // 拉取知识库状态
    ragStatus.value = await fetchRagStatus(repoPath.value.trim()) // 更新顶栏与抽屉状态数据
  } catch { // 后端未启动时静默保持空值
    // 由 configError 横幅统一提示后端连接异常
  }
}

/**
 * 向后端拉取模型配置与工具列表，并初始化默认代码仓库路径
 */
async function loadConfig() {
  try { // 发起配置查询
    configError.value = '' // 先清空旧错误
    const data = await fetchConfig() // 请求 /api/config
    config.value = data // 保存配置响应
    if (!repoPath.value) { // 首次加载时用后端默认路径填充输入框
      repoPath.value = data.default_repo_path // 设置默认仓库路径
    }
    await loadRagStatus() // 同步拉取该仓库的知识库状态
  } catch (err) { // 捕获后端未启动或网络异常
    configError.value = err.message // 展示友好报错横幅
  }
}

/**
 * 从后端数据库刷新历史会话列表
 */
async function loadSessions() {
  try { // 拉取分页会话列表
    const data = await fetchSessions(50, 0) // 获取最近 50 个活跃会话
    sessions.value = data.items || [] // 更新侧边栏列表
  } catch { // 后端未启动时静默保持空列表
    // 由 configError 横幅统一提示后端连接异常
  }
}

/**
 * 从后端数据库加载指定会话的完整对话历史与三层折叠思考过程
 * @param {string} targetSessionId 要加载的目标会话 ID
 */
async function handleSelectSession(targetSessionId) {
  if (isStreaming.value) return // 正在推理时禁止切换会话
  try { // 请求会话详情接口
    const detail = await fetchSessionMessages(targetSessionId) // 加载历史消息
    sessionId.value = detail.session.id // 切换活动会话 ID
    saveActiveSessionPointer(detail.session.id) // 记忆选中会话供刷新恢复
    if (detail.session.repo_path) { // 恢复该会话绑定的代码仓库路径
      repoPath.value = detail.session.repo_path
    }
    messages.value = detail.messages || [] // 还原全部气泡与三层折叠思考面板
    autoScrollEnabled.value = true // 切换后定位到底部查看最新消息
    await scrollToBottom(true) // 滚动到底部
  } catch (err) { // 若目标会话不存在（例如被删）则退回新空白会话
    if (err.status === 404) { // 404 视为全新未落库会话
      messages.value = [] // 清空消息区
    }
  }
}

/**
 * 开启全新空白会话（发送首条消息时由后端自动落库建档）
 */
function handleNewSession() {
  if (isStreaming.value) return // 正在推理时禁止新建会话
  const nextId = makeSessionId() // 生成新 UUID
  sessionId.value = nextId // 切换当前会话 ID
  saveActiveSessionPointer(nextId) // 更新本地指针
  repoPath.value = config.value?.default_repo_path || '' // 重置为后端默认目标代码仓库路径
  messages.value = [] // 清空消息展示区
  autoScrollEnabled.value = true // 重置默认自动滚动状态
}

/**
 * 重命名某个历史会话并刷新侧边栏列表
 * @param {{id: string, title: string}} payload 目标会话 ID 与新标题
 */
async function handleRenameSession({ id, title }) {
  try { // 调用后端 PATCH 接口
    await renameSession(id, title) // 持久化新标题
    await loadSessions() // 刷新侧边栏顺序与标题
  } catch (err) { // 展示异常信息
    configError.value = err.message
  }
}

/**
 * 软删除某个历史会话；若删除的是当前活动会话则自动切换到新空白会话
 * @param {string} targetId 要删除的会话 ID
 */
async function handleDeleteSession(targetId) {
  if (isStreaming.value) return // 推理中禁止删除
  try { // 调用后端软删除接口
    await deleteSession(targetId) // 置 status='deleted'
    await loadSessions() // 刷新列表
    if (targetId === sessionId.value) { // 若删掉了正在看的会话
      handleNewSession() // 自动切回空白新会话
    }
  } catch (err) { // 展示异常
    configError.value = err.message
  }
}

/**
 * 中断当前正在进行的 SSE 流式推理请求
 */
function handleStop() {
  if (abortController) { // 若存在活动中的请求控制器
    abortController.abort() // 触发 AbortError 中断 fetch 流
    abortController = null // 释放引用
  }
}

/**
 * 统一消费后端推送的 9 类标准 SSE 事件（同时复用于首轮对话与 HITL 审批恢复流）
 * @param {Object} reactiveAssistant 当前响应式助手消息对象
 * @param {Map<string, Object>} toolMap call_id -> 工具项映射
 * @param {{value: number}} stepState 当前步号可变引用
 * @param {string} eventName SSE 事件名称
 * @param {Object} data 事件载荷
 */
function applyAgentEvent(reactiveAssistant, toolMap, stepState, eventName, data) {
  const appendReasoning = (piece, step) => { // 拼接同一步的深度思考思维链
    const items = reactiveAssistant.processItems // 过程条目数组
    const last = items[items.length - 1] // 末条记录
    if (last && last.type === 'reasoning' && last.step === step) { // 同一步继续追加
      last.content += piece
    } else { // 新开思维链块
      items.push({ type: 'reasoning', step, content: piece })
    }
  }

  if (eventName === 'status') { // 步数与思考状态更新
    stepState.value = data.step || stepState.value // 更新当前步号
    reactiveAssistant.statusText = data.message || `第 ${stepState.value} 步思考中...`
  } else if (eventName === 'plan_update') { // M3 动态步骤清单刷新（驱动每步 Loading 动效）
    if (Array.isArray(data.steps)) { // 覆盖为最新有序步骤列表
      reactiveAssistant.planSteps = data.steps.map((s) => ({
        title: s.title || '',
        status: s.status || 'pending',
      }))
    }
  } else if (eventName === 'approval_required') { // M3 HITL 高危工具挂起，展示 Diff/命令审批卡片
    reactiveAssistant.pendingApproval = data // 挂载待审批对象
    reactiveAssistant.statusText = `等待人工审批：${data.tool_name}`
  } else if (eventName === 'reasoning') { // 深度思考模型思维链增量
    if (data.content) { // 非空时写入折叠面板
      reactiveAssistant.statusText = '深度思考中...'
      appendReasoning(data.content, data.step || stepState.value)
    }
  } else if (eventName === 'delta') { // 流式正文增量
    if (data.content) { // 实时渲染到正文区
      reactiveAssistant.finalText += data.content
    }
  } else if (eventName === 'tool_start') { // 模型决定调用工具
    if (reactiveAssistant.finalText.trim()) { // 将工具前置过渡话术收纳进折叠思考面板
      reactiveAssistant.processItems.push({
        type: 'thought',
        step: data.step || stepState.value,
        content: reactiveAssistant.finalText.trim(),
      })
      reactiveAssistant.finalText = ''
    }
    reactiveAssistant.statusText = `正在执行 ${data.name}...`
    const toolItem = { // 构造工具调用过程项
      type: 'tool',
      callId: data.call_id,
      step: data.step || stepState.value,
      name: data.name,
      arguments: data.arguments,
      status: 'running',
      ok: true,
      output: undefined,
      durationMs: null,
    }
    reactiveAssistant.processItems.push(toolItem) // 加入折叠过程列表
    const reactiveTool = reactiveAssistant.processItems[reactiveAssistant.processItems.length - 1]
    toolMap.set(data.call_id, reactiveTool) // 登记映射以便 tool_end 回填
  } else if (eventName === 'tool_end') { // 工具执行完成，更新状态、耗时与 Observation
    let target = toolMap.get(data.call_id) // 先从本次流映射中查找
    if (!target) { // 审批恢复流场景下，回退在已有 processItems 中按 callId 查找
      target = reactiveAssistant.processItems.find((it) => it.type === 'tool' && it.callId === data.call_id)
    }
    if (target) { // 回填执行结果
      target.status = 'done'
      target.ok = Boolean(data.ok)
      target.output = data.output
      target.durationMs = data.duration_ms
    }
  } else if (eventName === 'error') { // 服务端推送的业务或模型报错
    reactiveAssistant.error = data.message || '执行发生未知错误'
  } else if (eventName === 'done') { // 本轮流结束（正常完成或 HITL 审批挂起）
    if (!data.interrupted) { // 非挂起态时清理残留审批卡片并汇总元数据
      reactiveAssistant.pendingApproval = null
    }
    reactiveAssistant.meta = data // 保存步数、工具次数与 Token 汇总
    if (typeof data.duration_s === 'number') { // 以后端精确统计耗时定格显示
      reactiveAssistant.elapsedSec = data.duration_s
    }
  }
  scrollToBottom() // 每收到新内容按用户滚动偏好决定是否贴底
}

/**
 * 发送用户输入，建立 SSE 流连接并按事件类型实时更新步骤进度卡片、思考面板与最终回答
 */
async function handleSend() {
  const text = inputText.value.trim() // 去除首尾空白
  if (!text || isStreaming.value) return // 空消息或正在生成时直接忽略

  saveActiveSessionPointer(sessionId.value) // 记住当前活动会话 ID
  inputText.value = '' // 立即清空输入框
  messages.value.push({ // 先插入用户消息条目
    id: `u_${Date.now()}`, // 唯一列表键
    role: 'user', // 角色：用户
    text, // 用户提问原文
  })

  const startedAt = performance.now() // 记录本轮对话起始时间（毫秒）
  const assistantMsg = { // 构造占位的助手流式消息对象
    id: `a_${Date.now()}`, // 唯一列表键
    role: 'assistant', // 角色：助手
    streaming: true, // 标记流式生成中
    statusText: '正在连接 Agent...', // 实时状态提示文案
    elapsedSec: 0, // 已耗时（秒），由定时器实时刷新
    planSteps: [], // M3 常驻步骤进度卡片列表
    pendingApproval: null, // M3 待人工审批对象
    processItems: [], // 思考过程与工具调用明细列表（显示在折叠下拉面板内）
    finalText: '', // 最终回复正文（渲染在折叠面板下方）
    error: '', // 错误提示文本
    meta: null, // 结束后填入步数、工具次数与 Token 汇总
  }
  messages.value.push(assistantMsg) // 推入响应式数组
  const reactiveAssistant = messages.value[messages.value.length - 1]
  autoScrollEnabled.value = true // 发送新问题时重新开启自动贴底跟随
  await scrollToBottom(true) // 强制滚动到底部展示刚发送的新消息

  isStreaming.value = true // 锁定发送态
  abortController = new AbortController() // 为本次请求创建独立中断控制器

  // 启动实时秒表定时器，每 200ms 刷新一次“思考与执行中 Xs”
  const timerId = window.setInterval(() => {
    reactiveAssistant.elapsedSec = Number(((performance.now() - startedAt) / 1000).toFixed(1))
  }, 200)

  const toolMap = new Map() // 用 call_id -> 响应式 toolItem 映射，便于 tool_end 精准回填
  const stepState = { value: 1 } // 记录当前所处的 ReAct 推理步号

  try { // 启动 SSE 流式对话并监听全部 9 类标准事件
    await streamChat({
      sessionId: sessionId.value, // 传入当前会话 ID
      message: text, // 传入用户消息
      repoPath: repoPath.value.trim(), // 传入目标仓库路径
      planningMode: planningMode.value, // 传入 M3 规划模式开关
      executionMode: executionMode.value, // 传入 M4 执行模式（单 Agent 或 Multi-Agent）
      signal: abortController.signal, // 传入取消信号
      onEvent: (eventName, data) => applyAgentEvent(reactiveAssistant, toolMap, stepState, eventName, data),
    })
  } catch (err) { // 捕获手动中断或底层网络断开异常
    if (err.name === 'AbortError') { // 用户主动点击“停止生成”
      reactiveAssistant.error = '已手动停止本次推理。'
    } else { // 其他网络或接口报错
      reactiveAssistant.error = err.message || 'SSE 连接异常'
    }
  } finally { // 无论成功失败都必须清理定时器、恢复交互状态并刷新侧边栏历史会话
    window.clearInterval(timerId) // 停止秒表计时器
    if (!reactiveAssistant.elapsedSec) { // 兜底补齐耗时
      reactiveAssistant.elapsedSec = Number(((performance.now() - startedAt) / 1000).toFixed(1))
    }
    reactiveAssistant.streaming = false // 触发 ThinkingProcess 自动折叠为单行摘要
    reactiveAssistant.statusText = '' // 清空实时状态文案
    isStreaming.value = false // 解除发送锁定
    abortController = null // 释放控制器引用
    await loadSessions() // 刷新左侧历史对话列表（展示自动标题与最新消息数）
    await scrollToBottom() // 按需贴底
  }
}

/**
 * 处理用户在 HITL 审批面板点击“批准执行”或“拒绝”，建立 SSE 恢复流无缝续跑 Agent
 * @param {{msg: Object, approvalId: string, approved: boolean, reason: string}} payload 审批决议载荷
 */
async function handleDecideApproval({ msg, approvalId, approved, reason }) {
  if (isStreaming.value || !msg) return // 防止并发冲突
  const reactiveAssistant = msg // 直接在当前挂起的助手气泡上继续流式更新
  reactiveAssistant.pendingApproval = null // 立即收起已点击的审批卡片
  reactiveAssistant.streaming = true // 恢复流式思考态
  reactiveAssistant.error = '' // 清空旧错误
  reactiveAssistant.statusText = approved ? '已批准，正在执行并恢复推理...' : '已拒绝，正在通知 Agent 调整方案...'

  isStreaming.value = true // 锁定发送态
  abortController = new AbortController() // 创建中断控制器
  const baseElapsed = Number(reactiveAssistant.elapsedSec || 0) // 保留挂起前累计耗时
  const resumedAt = performance.now() // 记录恢复时刻
  const timerId = window.setInterval(() => { // 续接秒表计时
    reactiveAssistant.elapsedSec = Number((baseElapsed + (performance.now() - resumedAt) / 1000).toFixed(1))
  }, 200)

  const toolMap = new Map() // 本次恢复流的工具映射
  const stepState = { value: (reactiveAssistant.meta?.steps || 1) + 1 } // 从挂起后步号续计

  try { // 提交审批决议并消费恢复 SSE 流
    await streamApprovalDecision({
      approvalId,
      approved,
      reason,
      signal: abortController.signal,
      onEvent: (eventName, data) => applyAgentEvent(reactiveAssistant, toolMap, stepState, eventName, data),
    })
  } catch (err) { // 捕获中断或接口异常
    if (err.name === 'AbortError') {
      reactiveAssistant.error = '已手动停止恢复执行。'
    } else {
      reactiveAssistant.error = err.message || '恢复执行流异常'
    }
  } finally { // 清理定时器与状态并刷新侧边栏
    window.clearInterval(timerId)
    reactiveAssistant.streaming = false
    reactiveAssistant.statusText = ''
    isStreaming.value = false
    abortController = null
    await loadSessions()
    await scrollToBottom()
  }
}

/**
 * 监听输入框键盘事件：Enter 直接发送，Shift+Enter 换行
 * @param {KeyboardEvent} e 键盘事件对象
 */
function handleKeydown(e) {
  if (e.key === 'Enter' && !e.shiftKey) { // 单独按下回车键
    e.preventDefault() // 阻止插入默认换行符
    handleSend() // 触发发送
  }
}

// 组件挂载后依次加载后端配置、拉取持久化会话列表，并尝试自动恢复上次打开的会话
onMounted(async () => {
  await loadConfig() // 拉取模型与数据库配置
  await loadSessions() // 拉取历史会话列表
  const matched = sessions.value.find((s) => s.id === sessionId.value) // 检查上次会话是否存在于服务端数据库
  if (matched) { // 若存在则自动恢复完整历史消息与折叠思考过程
    await handleSelectSession(matched.id)
  }
})
</script>

<template>
  <!-- 整体左右两栏工作台布局 -->
  <div class="app-shell">
    <Sidebar
      :session-id="sessionId"
      :sessions="sessions"
      :is-streaming="isStreaming"
      @new-session="handleNewSession"
      @select-session="handleSelectSession"
      @rename-session="handleRenameSession"
      @delete-session="handleDeleteSession"
    />

    <main class="main-panel">
      <!-- 顶部导航栏 -->
      <header class="topbar">
        <div class="topbar-title">代码库理解工作台（ReAct · RAG · HITL · Multi-Agent · MCP）</div>
        <div class="topbar-actions">
          <button
            type="button"
            class="btn-kb"
            title="打开全链路 Trace 耗时瀑布流、Token 分布与费用观测面板"
            @click="traceDrawerOpen = true"
          >
            <span>Trace 观测</span>
          </button>
          <button
            type="button"
            class="btn-kb"
            title="打开项目长期记忆与外部 MCP 工具管理面板"
            @click="m4DrawerOpen = true"
          >
            <span>记忆 & MCP</span>
          </button>
          <button
            type="button"
            class="btn-kb"
            title="打开代码知识库管理与混合检索调试面板"
            @click="kbOpen = true; loadRagStatus()"
          >
            <span class="kb-dot" :class="ragStatus?.qdrant_connected ? 'is-ok' : 'is-off'" />
            <span>知识库</span>
            <span v-if="ragStatus" class="kb-count">{{ ragStatus.indexed_files }} 文件</span>
          </button>
          <button type="button" class="btn-ghost" @click="loadConfig(); loadSessions()">刷新状态</button>
        </div>
      </header>

      <!-- 后端断连或未配置 .env API Key 时的醒目提示横幅 -->
      <div v-if="configError" class="setup-banner is-error">
        无法连接到 FastAPI 后端：{{ configError }}。请确认已在项目根目录启动
        <code>uvicorn backend.main:app --reload</code>。
      </div>
      <div v-else-if="config && !config.llm_configured" class="setup-banner">
        尚未检测到有效的 <code>LLM_API_KEY</code>。请复制项目根目录的
        <code>.env.example</code> 为 <code>.env</code>，填入你的大模型 API Key 后重启后端。
      </div>

      <!-- 对话流展示区容器（相对定位，承载滚动列表与悬浮“回到底部”按钮） -->
      <div class="chat-stage">
        <section
          ref="chatListRef"
          class="chat-list"
          @scroll="handleChatScroll"
          @wheel.passive="handleChatWheel"
        >
          <div v-if="messages.length === 0" class="empty-state">
            <h2>欢迎使用 CodeLoom</h2>
            <p>
              当前支持 <strong>原生 ReAct 工具调用 + 服务端数据库持久化</strong>，刷新页面或切换历史会话均可 100% 还原。
            </p>
            <p class="empty-hint">直接输入关于当前仓库的问题，或点击左侧历史会话继续对话。</p>
          </div>

          <ChatMessage
            v-for="msg in messages"
            :key="msg.id"
            :msg="msg"
            :is-streaming="isStreaming"
            @decide-approval="handleDecideApproval"
          />
        </section>

        <!-- 用户向上滚动离开底部时展示便捷回底按钮 -->
        <button
          v-if="!autoScrollEnabled && messages.length > 0"
          type="button"
          class="scroll-bottom-btn"
          @click="jumpToBottom"
        >
          ↓ 回到底部
        </button>
      </div>

      <!-- 底部输入与规划模式/发送/停止控制栏 -->
      <footer class="composer">
        <div class="composer-main">
          <div class="composer-toolbar">
            <button
              type="button"
              class="plan-toggle-pill"
              :class="{ 'is-on': planningMode }"
              :disabled="isStreaming"
              title="开启后强制 Agent 先规划步骤清单再逐步 Loading 执行"
              @click="planningMode = !planningMode"
            >
              <span class="plan-toggle-dot" />
              <span>规划模式：{{ planningMode ? '已开启' : '自动' }}</span>
            </button>
            <button
              type="button"
              class="plan-toggle-pill"
              :class="{ 'is-on': executionMode === 'multi_agent' }"
              :disabled="isStreaming"
              title="切换单 Agent ReAct 或 Planner → Coder → Reviewer 多智能体上下文隔离编排"
              @click="executionMode = executionMode === 'multi_agent' ? 'single' : 'multi_agent'"
            >
              <span class="plan-toggle-dot" />
              <span>编排模式：{{ executionMode === 'multi_agent' ? 'Multi-Agent (Plan→Code→Review)' : '单 Agent' }}</span>
            </button>
          </div>
          <textarea
            v-model="inputText"
            class="composer-input"
            rows="2"
            :disabled="isStreaming"
            placeholder="问任何关于目标代码仓库的问题，或让 Agent 定位并修复 Bug... (Enter 发送，Shift+Enter 换行)"
            @keydown="handleKeydown"
          />
        </div>
        <div class="composer-actions">
          <button v-if="isStreaming" type="button" class="btn-danger" @click="handleStop">
            停止生成
          </button>
          <button v-else type="button" class="btn-primary" :disabled="!inputText.trim()" @click="handleSend">
            发送
          </button>
        </div>
      </footer>
    </main>

    <!-- M2 右侧滑出式代码知识库管理与混合检索调试面板 -->
    <KnowledgeBasePanel
      :open="kbOpen"
      :repo-path="repoPath"
      :status="ragStatus"
      @close="kbOpen = false"
      @update:repo-path="(val) => { repoPath = val }"
      @status-updated="(next) => { ragStatus = next }"
    />

    <!-- M4 项目长期记忆与 MCP 动态工具管理抽屉 -->
    <MemoryMcpDrawer
      :open="m4DrawerOpen"
      :repo-path="repoPath"
      @close="m4DrawerOpen = false"
      @tools-changed="loadConfig()"
    />

    <!-- M5 全链路 Trace 耗时瀑布流与费用观测面板 -->
    <TraceDrawer
      :open="traceDrawerOpen"
      :session-id="sessionId"
      @close="traceDrawerOpen = false"
    />
  </div>
</template>
