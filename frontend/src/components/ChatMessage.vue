<script setup>
import { marked } from 'marked' // 导入轻量 Markdown 解析库
import ThinkingProcess from './ThinkingProcess.vue' // 导入极简层级折叠思考过程组件

// 定义组件入参：接收单条用户或助手消息对象
defineProps({
  msg: { // 消息对象（user 含 text；assistant 含 processItems、finalText、elapsedSec、streaming 等）
    type: Object, // 对象类型
    required: true, // 必传属性
  },
})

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
  return marked.parse(safeInput) // 调用 marked 编译为 HTML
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

      <!-- 助手消息区域：上方为可折叠思考/工具执行过程，下方为清爽的最终 Markdown 回答 -->
      <template v-else>
        <ThinkingProcess
          :streaming="msg.streaming"
          :status-text="msg.statusText"
          :elapsed-sec="msg.elapsedSec"
          :process-items="msg.processItems"
        />

        <div
          v-if="msg.finalText"
          class="markdown-body"
          v-html="renderMarkdown(msg.finalText)"
        />

        <div v-if="msg.error" class="error-banner">
          ⚠ {{ msg.error }}
        </div>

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
