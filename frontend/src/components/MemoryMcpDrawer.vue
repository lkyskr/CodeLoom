<script setup>
import { ref, watch } from 'vue' // 导入 Vue 3 响应式与监听 API
import {
  connectMcpServer, // 动态连接 MCP Server API
  createMemory, // 新增项目长期记忆 API
  deleteMemory, // 删除长期记忆 API
  disconnectMcpServer, // 断开 MCP Server API
  fetchMcpServers, // 查询已连接 MCP Server API
  fetchMemories, // 查询仓库长期记忆 API
} from '../api/agent'

// 定义抽屉入参
const props = defineProps({
  open: { // 是否展开抽屉
    type: Boolean,
    default: false,
  },
  repoPath: { // 当前活动目标仓库路径
    type: String,
    default: '',
  },
})

const emit = defineEmits(['close', 'tools-changed']) // 抛出关闭与工具表刷新事件

const activeTab = ref('memory') // 当前激活页签：memory / mcp
const memories = ref([]) // 当前仓库长期记忆列表
const mcpServers = ref([]) // 已连接 MCP Server 列表
const errorMsg = ref('') // 统一错误提示
const busy = ref(false) // 请求加载态

const memCategory = ref('convention') // 新记忆类别
const memTitle = ref('') // 新记忆标题
const memContent = ref('') // 新记忆正文

const mcpName = ref('demo') // 待连接 MCP 服务名
const mcpCommand = ref('') // 自定义 MCP 启动命令
const mcpArgsText = ref('') // 自定义 MCP 命令行参数（空格分隔）

/**
 * 刷新长期记忆与 MCP 服务列表
 */
async function refreshAll() {
  errorMsg.value = '' // 清空旧错误
  try { // 并行拉取两类数据
    const [mems, servers] = await Promise.all([
      fetchMemories(props.repoPath),
      fetchMcpServers(),
    ])
    memories.value = mems || [] // 更新记忆列表
    mcpServers.value = servers || [] // 更新 MCP 列表
  } catch (err) {
    errorMsg.value = err.message // 展示异常
  }
}

// 抽屉打开时自动刷新最新数据
watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) refreshAll() // 打开即拉取最新状态
  },
)

/**
 * 手动保存一条项目长期记忆
 */
async function handleAddMemory() {
  if (!memTitle.value.trim() || !memContent.value.trim() || busy.value) return // 校验非空
  busy.value = true // 锁定提交
  errorMsg.value = ''
  try {
    await createMemory({
      repoPath: props.repoPath,
      category: memCategory.value,
      title: memTitle.value.trim(),
      content: memContent.value.trim(),
    })
    memTitle.value = '' // 清空表单
    memContent.value = ''
    await refreshAll() // 刷新列表
  } catch (err) {
    errorMsg.value = err.message
  } finally {
    busy.value = false
  }
}

/**
 * 删除单条长期记忆
 * @param {string} id 记忆主键
 */
async function handleDeleteMemory(id) {
  if (busy.value) return
  busy.value = true
  try {
    await deleteMemory(id)
    await refreshAll()
  } catch (err) {
    errorMsg.value = err.message
  } finally {
    busy.value = false
  }
}

/**
 * 一键连接内置示例 MCP Server 或自定义外部 stdio MCP Server
 * @param {boolean} useDemo 是否使用内置示例 MCP 服务
 */
async function handleConnectMcp(useDemo) {
  if (busy.value) return
  busy.value = true
  errorMsg.value = ''
  try {
    const argsList = mcpArgsText.value.trim() ? mcpArgsText.value.trim().split(/\s+/) : [] // 拆解参数列表
    await connectMcpServer({
      name: useDemo ? 'demo' : (mcpName.value.trim() || 'custom'),
      command: useDemo ? '' : mcpCommand.value.trim(),
      args: useDemo ? [] : argsList,
      use_demo: useDemo,
    })
    await refreshAll() // 刷新已连接服务
    emit('tools-changed') // 通知主界面刷新 /api/config 工具清单
  } catch (err) {
    errorMsg.value = err.message
  } finally {
    busy.value = false
  }
}

/**
 * 断开指定 MCP Server 并卸载其工具
 * @param {string} name 服务名
 */
async function handleDisconnectMcp(name) {
  if (busy.value) return
  busy.value = true
  try {
    await disconnectMcpServer(name)
    await refreshAll()
    emit('tools-changed')
  } catch (err) {
    errorMsg.value = err.message
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <!-- M4 长期记忆与 MCP 动态工具管理抽屉（复用统一暗色抽屉样式） -->
  <div v-if="open" class="kb-backdrop" @click.self="emit('close')">
    <aside class="kb-drawer">
      <header class="kb-header">
        <div>
          <div class="kb-title">长期记忆 & MCP 扩展中心（M4）</div>
          <div class="kb-subtitle">跨会话项目记忆自动沉淀召回 · 标准 stdio MCP 动态工具发现</div>
        </div>
        <button type="button" class="icon-btn" title="关闭面板" @click="emit('close')">✕</button>
      </header>

      <div class="kb-body">
        <div class="kb-actions">
          <button
            type="button"
            :class="activeTab === 'memory' ? 'btn-primary' : 'btn-ghost'"
            @click="activeTab = 'memory'"
          >
            项目长期记忆 ({{ memories.length }})
          </button>
          <button
            type="button"
            :class="activeTab === 'mcp' ? 'btn-primary' : 'btn-ghost'"
            @click="activeTab = 'mcp'"
          >
            MCP 外部工具 ({{ mcpServers.length }})
          </button>
        </div>

        <div v-if="errorMsg" class="kb-alert is-err">{{ errorMsg }}</div>

        <!-- 页签 1：项目长期记忆管理 -->
        <template v-if="activeTab === 'memory'">
          <section class="kb-card">
            <div class="kb-section-title">沉淀新项目记忆（新会话将自动召回注入）</div>
            <div class="kb-input-row">
              <select v-model="memCategory" class="kb-input" style="max-width: 140px">
                <option value="convention">项目规范</option>
                <option value="test_command">测试命令</option>
                <option value="bugfix_lesson">排坑经验</option>
                <option value="architecture">架构要点</option>
              </select>
              <input v-model="memTitle" type="text" class="kb-input" placeholder="记忆标题（如：单测运行命令）" />
            </div>
            <input v-model="memContent" type="text" class="kb-input kb-input-sub" placeholder="详细内容（如：必须使用 .venv 运行 pytest -v）" />
            <div class="kb-actions">
              <button type="button" class="btn-primary" :disabled="busy || !memTitle.trim() || !memContent.trim()" @click="handleAddMemory">
                保存记忆
              </button>
            </div>
          </section>

          <section class="kb-card">
            <div class="kb-section-title">当前仓库已沉淀记忆 ({{ memories.length }})</div>
            <div v-if="memories.length === 0" class="muted">暂无记忆。完成测试或修复任务后系统也会自动提炼沉淀。</div>
            <div v-for="m in memories" :key="m.id" class="citation-card">
              <div class="citation-card-head">
                <span class="citation-badge">{{ m.category }}</span>
                <span class="citation-symbol">{{ m.title }}</span>
                <span class="citation-score">命中 {{ m.hit_count }}</span>
                <button type="button" class="icon-btn is-del" title="删除" @click="handleDeleteMemory(m.id)">✕</button>
              </div>
              <div class="citation-card-body">{{ m.content }}</div>
            </div>
          </section>
        </template>

        <!-- 页签 2：MCP Server 动态连接与工具发现 -->
        <template v-else>
          <section class="kb-card">
            <div class="kb-section-title">动态挂载 stdio MCP Server</div>
            <div class="kb-actions">
              <button type="button" class="btn-primary" :disabled="busy" @click="handleConnectMcp(true)">
                ⚡ 一键连接内置示例 MCP（repo_metrics / todo_scanner）
              </button>
            </div>
            <div class="kb-input-row">
              <input v-model="mcpName" type="text" class="kb-input" style="max-width: 120px" placeholder="服务名" />
              <input v-model="mcpCommand" type="text" class="kb-input" placeholder="自定义命令（如 npx / python）" />
            </div>
            <input v-model="mcpArgsText" type="text" class="kb-input kb-input-sub" placeholder="参数列表（空格分隔，如 -y @modelcontextprotocol/server-filesystem .）" />
            <div class="kb-actions">
              <button type="button" class="btn-ghost" :disabled="busy || !mcpCommand.trim()" @click="handleConnectMcp(false)">
                连接自定义 MCP
              </button>
            </div>
          </section>

          <section class="kb-card">
            <div class="kb-section-title">已连接 MCP 服务与动态发现工具 ({{ mcpServers.length }})</div>
            <div v-if="mcpServers.length === 0" class="muted">尚未连接任何外部 MCP Server。</div>
            <div v-for="srv in mcpServers" :key="srv.name" class="citation-card">
              <div class="citation-card-head">
                <span class="citation-badge">{{ srv.name }}</span>
                <span class="citation-symbol">{{ srv.tools.length }} 个动态工具</span>
                <button type="button" class="icon-btn is-del" title="断开服务" @click="handleDisconnectMcp(srv.name)">✕</button>
              </div>
              <div class="citation-card-body">
                <div class="kb-lang-tags">
                  <span v-for="t in srv.tools" :key="t" class="kb-lang-chip">{{ t }}</span>
                </div>
              </div>
            </div>
          </section>
        </template>
      </div>
    </aside>
  </div>
</template>
