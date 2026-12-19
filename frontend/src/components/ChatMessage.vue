<script setup>
import { computed, reactive } from 'vue' // 导入 Vue 3 计算属性与响应式字典
import { marked } from 'marked' // 导入轻量 Markdown 解析库
import ApprovalCard from './ApprovalCard.vue' // 导入 M3 HITL 人工审批面板组件
import PlanChecklist from './PlanChecklist.vue' // 导入 M3 常驻步骤进度卡片组件
import ThinkingProcess from './ThinkingProcess.vue' // 导入极简层级折叠思考过程组件

// 定义组件入参：接收单条用户或助手消息对象与全局流式态
const props = defineProps({
  msg: { // 消息对象（user 含 text；assistant 含 planSteps、pendingApproval、processItems、finalText 等）
    type: Object, // 对象类型
    required: true, // 必传属性
  },
  isStreaming: { // 当前应用是否处于流式推理中（用于禁用审批重复点击）
    type: Boolean, // 布尔类型
    default: false, // 默认空闲
  },
})

// 声明向父组件透传的审批决议事件
const emit = defineEmits(['decide-approval'])

const expandedCitations = reactive({}) // 记录每条代码引用片段卡片的展开/折叠状态

/**
 * 从当前助手消息的 `search_codebase` 工具输出中解析结构化代码引用片段，供回答底部渲染引用卡片
 */
const ragCitations = computed(() => {
  const items = props.msg?.processItems || [] // 读取过程条目
  const citations = [] // 收集解析出的引用卡片
  const seen = new Set() // 按 citation 去重防止重复卡片
  // 匹配 rag_tool.py 产出的分段标题行：`--- [1] [path:start-end] | 符号: xxx | 语言: yyy | 得分: 0.85 ... ---`
  const headerRe = /^---\s*\[\d+\]\s*(\[[^\]]+:\d+-\d+\])\s*\|\s*符号:\s*([^|]+)\|\s*语言:\s*([^|]+)\|\s*得分:\s*([\d.]+)/ // 标题解析正则

  for (const item of items) { // 遍历工具调用条目
    if (item.type !== 'tool' || item.name !== 'search_codebase' || !item.output) continue // 仅提取知识库检索输出
    const lines = String(item.output).split('\n') // 按行拆分输出文本
    let current = null // 当前正在收集的引用对象
    for (const line of lines) { // 逐行扫描
      const m = line.match(headerRe) // 检测新片段标题
      if (m) { // 命中新片段
        if (current) citations.push(current) // 保存上一片段
        const key = m[1] // 引用标识 `[文件路径:起止行号]`
        if (seen.has(key)) { // 跳过重复引用
          current = null // 重置当前对象
          continue // 继续扫描
        }
        seen.add(key) // 登记去重集合
        current = { // 构造引用卡片数据对象
          key, // 唯一键
          citation: m[1], // 标准引用 `[path:start-end]`
          symbol: m[2].trim(), // 符号名称
          language: m[3].trim(), // 语言名称
          score: m[4].trim(), // 综合得分
          codeLines: [], // 带行号的代码行缓存
        }
      } else if (current && /^\s*\d+\s*\|/.test(line)) { // 收集带行号的源码正文
        current.codeLines.push(line) // 追加代码行
      }
    }
    if (current) citations.push(current) // 收尾保存最后一个片段
  }
  return citations.map((c) => ({ ...c, code: c.codeLines.join('\n') })) // 拼合完整预览代码文本
})

/**
 * 切换单条代码引用卡片的源码展开与收起
 * @param {string} key 引用唯一键
 */
function toggleCitation(key) {
  expandedCitations[key] = !expandedCitations[key] // 翻转展开状态
}

// 全局配置 marked：启用 GitHub 风格 Markdown 与单换行转 <br>
marked.setOptions({
  breaks: true, // 允许单个换行符直接换行，贴合对话流习惯
  gfm: true, // 启用表格、删除线等 GitHub 扩展语法
})

/**
 * 转义 HTML 尖括号与与号，防止脚本标签注入
 * @param {string} text 待转义文本
 * @returns {string} 转义后的安全文本
 */
function escapeHtml(text) {
  return text
    .replace(/&/g, '&amp;') // 转义 & 符号
    .replace(/</g, '&lt;') // 转义左尖括号
    .replace(/>/g, '&gt;') // 转义右尖括号
}

/**
 * 将助手最终输出的 Markdown 文本安全编译为 HTML 字符串
 * @param {string} md Markdown 原文
 * @returns {string} 渲染后的 HTML
 */
function renderMarkdown(md) {
  if (!md) return '' // 空文本直接返回空串
  // 过滤并转义潜在的 <script> 标签，防范 XSS 风险
  const safeInput = md.replace(/<script[\s\S]*?>[\s\S]*?<\/script>/gi, (m) => escapeHtml(m))
  const html = marked.parse(safeInput) // 调用 marked 编译为 HTML
  // 将正文中的 `[文件路径:起止行号]` 引用高亮包装为美观的代码引用徽章
  return html.replace(
    /\[([A-Za-z0-9_.\-/\\]+:\d+(?:-\d+)?)\]/g,
    '<span class="citation-inline">[$1]</span>',
  ) // 返回带行号引用高亮的 HTML
}
</script>

<template>
  <!-- 单条对话行：用户消息靠右，助手消息靠左 -->
  <div class="message-row" :class="msg.role === 'user' ? 'is-user' : 'is-assistant'">
    <div class="avatar">{{ msg.role === 'user' ? 'U' : 'AI' }}</div>

    <div class="message-content">
      <!-- 用户消息气泡 -->
      <template v-if="msg.role === 'user'">
        <div class="user-bubble">{{ msg.text }}</div>
      </template>

      <!-- 助手消息区域：上方为极简折叠思考过程，中间为最终回答/引用/审批，下方为常驻执行计划进度卡片 -->
      <template v-else>
        <ThinkingProcess
          :streaming="msg.streaming"
          :status-text="msg.statusText"
          :elapsed-sec="msg.elapsedSec"
          :process-items="msg.processItems"
        />

        <ApprovalCard
          v-if="msg.pendingApproval"
          :approval="msg.pendingApproval"
          :busy="isStreaming"
          @decide="(payload) => emit('decide-approval', { msg, ...payload })"
        />

        <div
          v-if="msg.finalText"
          class="markdown-body"
          v-html="renderMarkdown(msg.finalText)"
        />

        <!-- 若本轮调用了知识库混合检索，在回答下方展示可展开的引用片段卡片 -->
        <div v-if="ragCitations.length > 0" class="msg-citations">
          <div class="msg-citations-title">知识库引用片段 ({{ ragCitations.length }})</div>
          <div class="msg-citations-list">
            <div v-for="cit in ragCitations" :key="cit.key" class="citation-card">
              <button type="button" class="citation-card-head" @click="toggleCitation(cit.key)">
                <span class="citation-badge">{{ cit.citation }}</span>
                <span class="citation-symbol">{{ cit.symbol }}</span>
                <span class="citation-score">{{ cit.language }} · {{ cit.score }}</span>
              </button>
              <div v-if="expandedCitations[cit.key]" class="citation-card-body">
                <pre class="tool-pre">{{ cit.code }}</pre>
              </div>
            </div>
          </div>
        </div>

        <div v-if="msg.error" class="error-banner">
          ⚠ {{ msg.error }}
        </div>

        <!-- 将执行计划卡片置于回复内容最下方，避免内容变长时被顶出顶部视野 -->
        <PlanChecklist
          v-if="msg.planSteps && msg.planSteps.length > 0"
          :steps="msg.planSteps"
        />

        <div v-if="msg.meta" class="message-meta">
          <span>推理步数：{{ msg.meta.steps }}</span>
          <span>工具调用：{{ msg.meta.tool_calls }} 次</span>
          <span v-if="msg.meta.usage && msg.meta.usage.total_tokens > 0">
            Tokens：{{ msg.meta.usage.total_tokens }}
          </span>
        </div>
      </template>
    </div>
  </div>
</template>
