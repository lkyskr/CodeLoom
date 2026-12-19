<script setup>
import { computed, reactive, ref, watch } from 'vue' // 导入 Vue 3 响应式工具
import { fetchRagStatus, searchKnowledgeBase, streamRagIndex } from '../api/agent' // 导入知识库 API 客户端

// 定义知识库管理面板入参
const props = defineProps({
  open: { // 面板是否展开可见
    type: Boolean, // 布尔类型
    default: false, // 默认收起
  },
  repoPath: { // 当前活动的目标代码仓库路径
    type: String, // 字符串类型
    default: '', // 默认空串
  },
  status: { // 从父组件传入的当前知识库状态对象
    type: Object, // 对象类型
    default: null, // 默认空
  },
})

// 声明向父组件抛出的交互事件
const emit = defineEmits([
  'close', // 关闭面板
  'update:repoPath', // 修改目标仓库路径
  'status-updated', // 通知父组件同步刷新最新索引状态
])

const localRepoPath = ref(props.repoPath) // 面板内仓库路径输入框绑定值
const isIndexing = ref(false) // 标记是否正在执行全量/增量建库
const progress = ref({ stage: '', message: '', current: 0, total: 0, percent: 0 }) // 实时建库进度状态
const lastSummary = ref(null) // 最近一次建库完成后的详细增删改跳统计
const indexError = ref('') // 建库或状态查询报错信息

const searchQuery = ref('') // 混合检索试搜关键词
const searchPrefix = ref('') // 可选路径前缀过滤
const isSearching = ref(false) // 检索中状态
const searchError = ref('') // 检索报错信息
const searchHits = ref([]) // 混合检索返回的代码引用卡片列表
const expandedHits = reactive({}) // 记录每条检索卡片是否展开完整代码

// 监听外部仓库路径变化，保持面板输入框同步
watch(
  () => props.repoPath, // 监听父组件 repoPath
  (val) => { // 同步回本地输入框
    localRepoPath.value = val || '' // 更新本地值
  },
)

// 计算语言分布列表（按代码块数量降序展示）
const languageTags = computed(() => {
  const langs = props.status?.languages || {} // 读取语言分布字典
  return Object.entries(langs) // 转为 [语言, 块数] 数组
})

/**
 * 应用用户在面板内修改的仓库路径并立即刷新该仓库的索引状态
 */
async function handleRefreshStatus() {
  const cleanPath = localRepoPath.value.trim() // 去除首尾空白
  emit('update:repoPath', cleanPath) // 同步回主界面供对话使用
  indexError.value = '' // 清空旧错误
  try { // 拉取目标仓库最新状态
    const nextStatus = await fetchRagStatus(cleanPath) // 调用 GET /api/rag/status
    emit('status-updated', nextStatus) // 通知父组件更新状态徽章
  } catch (err) { // 展示接口异常
    indexError.value = err.message // 记录错误文案
  }
}

/**
 * 触发全量重建或基于文件 Hash 的增量索引更新，并实时渲染 SSE 进度条
 * @param {boolean} fullRebuild 是否全量重建
 */
async function handleRunIndex(fullRebuild) {
  if (isIndexing.value) return // 防止重复点击并发建库
  const cleanPath = localRepoPath.value.trim() // 读取目标仓库路径
  emit('update:repoPath', cleanPath) // 同步仓库路径
  isIndexing.value = true // 锁定按钮态
  indexError.value = '' // 清空旧报错
  lastSummary.value = null // 清空上次摘要
  progress.value = { // 初始化进度条
    stage: 'starting', // 准备阶段
    message: fullRebuild ? '准备全量重建知识库...' : '准备基于文件 Hash 执行增量更新...', // 提示文案
    current: 0, // 当前进度
    total: 0, // 总数
    percent: 0, // 百分比
  }

  try { // 建立建库 SSE 流连接
    await streamRagIndex({
      repoPath: cleanPath, // 传入目标路径
      fullRebuild, // 传入重建标志
      onEvent: (eventName, data) => { // 消费建库事件帧
        if (eventName === 'progress') { // 实时进度更新
          progress.value = {
            stage: data.stage || 'indexing', // 当前阶段
            message: data.message || '索引中...', // 当前文件文案
            current: data.current || 0, // 已完成数
            total: data.total || 0, // 总待处理数
            percent: Number(data.percent || 0), // 进度百分比
          }
        } else if (eventName === 'done') { // 建库完成
          progress.value = {
            stage: 'done', // 完成态
            message: data.message || '索引构建完成', // 完成提示
            current: data.current || 0, // 完成数
            total: data.total || 0, // 总数
            percent: 100, // 进度条拉满
          }
          if (data.summary) { // 保存详细增删改跳摘要
            lastSummary.value = data.summary // 写入摘要
          }
        } else if (eventName === 'error') { // 服务端报错
          indexError.value = data.message || '知识库建库失败' // 展示错误
        }
      },
    })
    const latest = await fetchRagStatus(cleanPath) // 建库结束后刷新权威状态
    emit('status-updated', latest) // 同步给父组件更新顶栏徽章
  } catch (err) { // 捕获网络或接口异常
    indexError.value = err.message || '建库连接异常' // 展示错误
  } finally { // 释放按钮锁
    isIndexing.value = false // 恢复可点击状态
  }
}

/**
 * 调用后端混合检索接口试搜代码知识库并渲染带精确行号的引用片段卡片
 */
async function handleTestSearch() {
  const q = searchQuery.value.trim() // 提取查询词
  if (!q || isSearching.value) return // 空查询或进行中时跳过
  isSearching.value = true // 置为检索中
  searchError.value = '' // 清空旧错误
  try { // 调用 POST /api/rag/search
    const res = await searchKnowledgeBase({
      query: q, // 查询词
      repoPath: localRepoPath.value.trim(), // 目标仓库
      pathPrefix: searchPrefix.value.trim(), // 可选路径前缀
      topK: 5, // 默认返回 Top-5
    })
    searchHits.value = res.hits || [] // 更新命中列表
  } catch (err) { // 捕获异常
    searchError.value = err.message // 展示检索报错
    searchHits.value = [] // 清空旧结果
  } finally { // 释放检索态
    isSearching.value = false // 结束检索
  }
}

/**
 * 切换单条检索命中卡片的代码正文展开状态
 * @param {string} chunkId 代码块唯一 ID
 */
function toggleHit(chunkId) {
  expandedHits[chunkId] = !expandedHits[chunkId] // 翻转展开状态
}
</script>

<template>
  <!-- 仅在打开态渲染右侧滑出式知识库管理抽屉 -->
  <div v-if="open" class="kb-backdrop" @click.self="emit('close')">
    <aside class="kb-drawer">
      <header class="kb-header">
        <div>
          <div class="kb-title">代码知识库管理（M2 · Agentic RAG）</div>
          <div class="kb-subtitle">AST / 语义切分 + Qdrant 增量索引 + Vector/BM25 RRF + Rerank</div>
        </div>
        <button type="button" class="icon-btn" title="关闭面板" @click="emit('close')">✕</button>
      </header>

      <div class="kb-body">
        <!-- 1. 目标仓库路径与状态概览 -->
        <section class="kb-card">
          <div class="kb-section-title">目标代码仓库</div>
          <div class="kb-input-row">
            <input
              v-model="localRepoPath"
              type="text"
              class="kb-input"
              placeholder="输入本地代码仓库绝对路径或相对路径"
              :disabled="isIndexing"
              @keyup.enter="handleRefreshStatus"
            />
            <button type="button" class="btn-ghost" :disabled="isIndexing" @click="handleRefreshStatus">
              检查
            </button>
          </div>

          <div v-if="status" class="kb-metrics-grid">
            <div class="kb-metric">
              <span class="kb-metric-label">Qdrant 状态</span>
              <span class="kb-metric-val" :class="status.qdrant_connected ? 'is-ok' : 'is-err'">
                {{ status.qdrant_connected ? '● 已连接' : '● 未连接' }}
              </span>
            </div>
            <div class="kb-metric">
              <span class="kb-metric-label">已索引文件</span>
              <span class="kb-metric-val">{{ status.indexed_files }} 个</span>
            </div>
            <div class="kb-metric">
              <span class="kb-metric-label">代码块总数</span>
              <span class="kb-metric-val">{{ status.total_chunks }} 块</span>
            </div>
            <div class="kb-metric">
              <span class="kb-metric-label">Embedding</span>
              <span class="kb-metric-val kb-mono">{{ status.embedding_model }}</span>
            </div>
          </div>

          <div v-if="status && !status.qdrant_connected" class="kb-alert is-warn">
            无法连接本地 Qdrant（<code>{{ status.qdrant_url }}</code>）。请先启动独立 Qdrant 服务，或稍后重试。
          </div>

          <div v-if="languageTags.length > 0" class="kb-lang-tags">
            <span v-for="[lang, count] in languageTags" :key="lang" class="kb-lang-chip">
              {{ lang }} · {{ count }}
            </span>
          </div>

          <div class="kb-actions">
            <button
              type="button"
              class="btn-primary"
              :disabled="isIndexing"
              @click="handleRunIndex(false)"
            >
              {{ isIndexing ? '索引执行中...' : '⚡ 增量更新索引' }}
            </button>
            <button
              type="button"
              class="btn-ghost"
              :disabled="isIndexing"
              @click="handleRunIndex(true)"
            >
              全量重建索引
            </button>
          </div>

          <!-- 实时建库进度条 -->
          <div v-if="isIndexing || progress.stage === 'done'" class="kb-progress-box">
            <div class="kb-progress-meta">
              <span class="kb-progress-msg">{{ progress.message }}</span>
              <span v-if="progress.total > 0" class="kb-progress-pct">{{ progress.percent }}%</span>
            </div>
            <div class="kb-progress-track">
              <div class="kb-progress-fill" :style="{ width: `${progress.percent || (isIndexing ? 15 : 100)}%` }" />
            </div>
          </div>

          <!-- 最近一次建库增删改跳统计 -->
          <div v-if="lastSummary" class="kb-summary-box">
            <span>新增 {{ lastSummary.added_files }}</span>
            <span>更新 {{ lastSummary.updated_files }}</span>
            <span>跳过 {{ lastSummary.skipped_files }}</span>
            <span>删除 {{ lastSummary.deleted_files }}</span>
            <span>耗时 {{ lastSummary.duration_ms }}ms</span>
          </div>

          <div v-if="indexError" class="kb-alert is-err">{{ indexError }}</div>
        </section>

        <!-- 2. 混合检索调试与引用片段预览 -->
        <section class="kb-card">
          <div class="kb-section-title">混合检索调试（Vector + BM25 + RRF + Rerank）</div>
          <div class="kb-input-row">
            <input
              v-model="searchQuery"
              type="text"
              class="kb-input"
              placeholder="输入业务概念或符号名，例如：SSE 流式推送与会话落库"
              @keyup.enter="handleTestSearch"
            />
            <button
              type="button"
              class="btn-primary"
              :disabled="isSearching || !searchQuery.trim()"
              @click="handleTestSearch"
            >
              {{ isSearching ? '检索中...' : '检索' }}
            </button>
          </div>
          <input
            v-model="searchPrefix"
            type="text"
            class="kb-input kb-input-sub"
            placeholder="可选路径前缀过滤（如 backend/agent 或 frontend/src）"
            @keyup.enter="handleTestSearch"
          />

          <div v-if="searchError" class="kb-alert is-err">{{ searchError }}</div>

          <div v-if="searchHits.length > 0" class="kb-hits-list">
            <div v-for="hit in searchHits" :key="hit.chunk_id" class="citation-card">
              <button type="button" class="citation-card-head" @click="toggleHit(hit.chunk_id)">
                <span class="citation-badge">{{ hit.citation }}</span>
                <span class="citation-symbol">{{ hit.symbol_name }}</span>
                <span class="citation-score">
                  score {{ hit.scores?.final?.toFixed(3) }}
                </span>
              </button>
              <div v-if="expandedHits[hit.chunk_id]" class="citation-card-body">
                <div class="citation-score-detail">
                  vec: {{ hit.scores?.vector }} · bm25: {{ hit.scores?.bm25 }} · rrf: {{ hit.scores?.rrf }} · rerank: {{ hit.scores?.rerank }}
                </div>
                <pre class="tool-pre">{{ hit.content }}</pre>
              </div>
            </div>
          </div>
        </section>
      </div>
    </aside>
  </div>
</template>
