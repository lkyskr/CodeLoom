<script setup>
import { computed, reactive, ref, watch } from 'vue' // 导入 Vue 3 响应式与监听 API

// 定义思考与执行过程折叠组件入参
const props = defineProps({
  streaming: { // 当前助手消息是否仍在流式思考/执行中
    type: Boolean, // 布尔类型
    default: false, // 默认已完成
  },
  statusText: { // 当前实时状态文案（如“第 2 步：模型思考中...”）
    type: String, // 字符串类型
    default: '', // 默认为空
  },
  elapsedSec: { // 本轮思考与执行已耗费的时间（秒）
    type: Number, // 数值类型
    default: 0, // 默认 0 秒
  },
  processItems: { // 过程条目列表（含 reasoning 思维链、thought 中间思考、tool 工具调用）
    type: Array, // 数组类型
    default: () => [], // 默认空数组
  },
})

const isOpen = ref(props.streaming) // 顶层折叠开关：运行中默认展开，完成后自动收起
const actionsOpen = ref(false) // 二级动作明细默认收起，仅展示精简主干摘要，点击展开具体文件列表
const showDetailed = ref(false) // 是否切换为完整详细模式（默认 false：隐藏 update_plan 噪声并折叠长思维链）
const userToggled = ref(false) // 记录用户是否手动点过顶层折叠，避免自动收起打断用户阅读
const expandedThoughtMap = reactive({}) // 记录单条深度思考摘要是否手动展开查看全文
const expandedToolMap = reactive({}) // 记录每个单条工具项是否展开查看入参/输出详情

// 当流式状态从进行中变为完成时，若用户未手动操作则自动折叠为清爽的单行摘要
watch(
  () => props.streaming, // 监听 streaming 布尔变化
  (nowStreaming, prevStreaming) => { // 状态变化回调
    if (prevStreaming && !nowStreaming && !userToggled.value) { // 刚结束推理且用户未手动锁展开
      isOpen.value = false // 自动收起，仅保留“已思考执行 Xs ⌄”单行标题
    }
  },
)

/**
 * 切换顶层思考过程折叠面板的展开与收起
 */
function toggleRoot() {
  userToggled.value = true // 标记用户主动操作过，后续不再自动改状态
  isOpen.value = !isOpen.value // 翻转展开状态
}

/**
 * 切换单条深度思考文本的展开与收起
 * @param {number} idx 思考条目索引
 */
function toggleThought(idx) {
  expandedThoughtMap[idx] = !expandedThoughtMap[idx] // 翻转对应思考块展开状态
}

/**
 * 从长段思维链文本中提取简短的单行核心预览（默认仅展示主要意图，避免大段独白刷屏）
 * @param {string} text 原始思维链文本
 * @returns {string} 精简后的单行摘要
 */
function summarizeThought(text) {
  const clean = String(text || '').replace(/\s+/g, ' ').trim() // 压缩多余空白与换行为单行
  if (!clean) return '' // 空文本返回空串
  return clean.length > 72 ? `${clean.slice(0, 72)}...` : clean // 截取前 72 字作为主干预览
}

/**
 * 切换单条工具动作的入参/输出详情预览
 * @param {string} callId 工具调用唯一 ID
 */
function toggleToolDetail(callId) {
  expandedToolMap[callId] = !expandedToolMap[callId] // 翻转对应工具详情开关
}

/**
 * 安全解析工具调用的 JSON 参数字符串
 * @param {string|Object} rawArgs 原始参数
 * @returns {Object} 解析后的对象，解析失败返回空对象
 */
function parseArgs(rawArgs) {
  if (!rawArgs) return {} // 空参数返回空对象
  if (typeof rawArgs === 'object') return rawArgs // 已是对象直接返回
  try { // 尝试反序列化 JSON
    return JSON.parse(rawArgs) // 返回解析对象
  } catch { // 残缺 JSON 兜底返回空对象
    return {}
  }
}

/**
 * 将原始参数格式化为美观的缩进 JSON 字符串用于详情预览
 * @param {string|Object} rawArgs 原始参数
 * @returns {string} 格式化后的文本
 */
function formatArgsPretty(rawArgs) {
  if (!rawArgs) return '{}' // 空参数展示空对象
  try { // 尝试美化输出
    const obj = typeof rawArgs === 'string' ? JSON.parse(rawArgs) : rawArgs // 转为对象
    return JSON.stringify(obj, null, 2) // 2 空格缩进序列化
  } catch { // 非法 JSON 原样展示
    return String(rawArgs)
  }
}

/**
 * 提取文件路径末尾的文件名，用于单行精简展示（类似 style.css#L250-340）
 * @param {string} filePath 相对或绝对路径
 * @returns {string} 文件名或目录名
 */
function shortName(filePath) {
  if (!filePath || filePath === '.') return '.' // 根目录直接显示点号
  const normalized = String(filePath).replace(/\\/g, '/').replace(/\/+$/, '') // 统一斜杠并去尾斜杠
  const parts = normalized.split('/') // 按路径分段
  return parts[parts.length - 1] || normalized // 返回末段名称
}

/**
 * 将单个工具调用块转换为类 IDE 风格的语义描述（动词、图标、精简目标与提示）
 * @param {Object} tool 工具调用数据对象
 * @returns {Object} 展示元数据对象
 */
function describeTool(tool) {
  const args = parseArgs(tool.arguments) // 解析入参对象
  if (tool.name === 'read_file') { // 读取文件：展示 `读取文件 {} 文件名#L起-止`
    const fileName = shortName(args.path || 'file') // 精简文件名
    const start = args.start_line ?? 1 // 起始行
    const end = args.end_line ?? 200 // 结束行
    return {
      verb: '读取文件', // 动作动词
      icon: '{}', // 代码文件符号
      iconClass: 'icon-code', // 蓝色代码图标样式
      target: fileName, // 主目标名称
      suffix: `#L${start}-${end}`, // 行号区间后缀
      fullHint: args.path || '', // 鼠标悬停展示完整路径
    }
  }
  if (tool.name === 'list_dir') { // 浏览目录：展示 `浏览目录 ▤ 目录名`
    const dirTarget = args.path && args.path !== '.' ? args.path : '项目根目录' // 目标目录名
    return {
      verb: '浏览目录', // 动作动词
      icon: '▤', // 目录树符号
      iconClass: 'icon-dir', // 目录图标样式
      target: dirTarget, // 目录名称
      suffix: args.max_depth ? ` (深度 ${args.max_depth})` : '', // 深度后缀
      fullHint: args.path || '.', // 完整路径提示
    }
  }
  if (tool.name === 'grep_search') { // 检索代码：展示 `检索代码 ⌕ "关键词"`
    const pattern = args.pattern || '' // 搜索词
    const globSuffix = args.file_glob ? ` (${args.file_glob})` : '' // 文件过滤后缀
    return {
      verb: '检索代码', // 动作动词
      icon: '⌕', // 放大镜符号
      iconClass: 'icon-search', // 搜索图标样式
      target: `"${pattern}"`, // 关键词
      suffix: globSuffix, // 过滤条件后缀
      fullHint: `路径: ${args.path || '.'}`, // 范围提示
    }
  }
  if (tool.name === 'git_log') { // 查看提交历史：展示 `查看提交 ⎇ 最近 N 条`
    const limit = args.limit ?? 10 // 条数上限
    const target = args.path ? shortName(args.path) : `最近 ${limit} 条提交` // 目标描述
    return {
      verb: '查看提交', // 动作动词
      icon: '⎇', // 分支提交符号
      iconClass: 'icon-git', // Git 图标样式
      target, // 展示目标
      suffix: args.path ? ` (n=${limit})` : '', // 补充后缀
      fullHint: args.path || '整个仓库', // 完整范围提示
    }
  }
  if (tool.name === 'search_codebase') { // 知识库混合检索：展示 `检索知识库 ◈ "查询词"`
    const queryText = args.query || '' // 检索查询词
    const scopeSuffix = args.path_prefix ? ` (${args.path_prefix})` : '' // 路径前缀后缀
    return {
      verb: '检索知识库', // 动作动词
      icon: '◈', // 语义知识库符号
      iconClass: 'icon-search', // 复用检索高亮图标样式
      target: `"${queryText}"`, // 查询词
      suffix: scopeSuffix, // 范围过滤后缀
      fullHint: `语言: ${args.language || '全部'} | top_k=${args.top_k ?? 5}`, // 悬停详情
    }
  }
  if (tool.name === 'edit_file') { // 修改文件：展示 `修改文件 ✎ 文件名`
    const fileName = shortName(args.path || 'file') // 精简文件名
    return {
      verb: '修改文件', // 动作动词
      icon: '✎', // 编辑符号
      iconClass: 'icon-code', // 代码图标样式
      target: fileName, // 目标文件
      suffix: args.create_if_missing ? ' (新建)' : '', // 新建后缀
      fullHint: args.path || '', // 完整路径提示
    }
  }
  if (tool.name === 'git_diff') { // 查看差异：展示 `查看差异 ± 路径`
    return {
      verb: '查看差异', // 动作动词
      icon: '±', // Diff 符号
      iconClass: 'icon-git', // Git 图标样式
      target: args.path ? shortName(args.path) : '工作区全部改动', // 目标
      suffix: args.staged ? ' (staged)' : '', // 暂存区标记
      fullHint: args.path || '整个仓库', // 悬停提示
    }
  }
  if (tool.name === 'run_shell') { // 受控终端执行：展示 `执行命令 ❯ cmd`
    const cmdText = String(args.command || '').trim() // 命令原文
    return {
      verb: '执行命令', // 动作动词
      icon: '❯', // 终端提示符
      iconClass: 'icon-git', // 强调色图标
      target: cmdText.length > 48 ? `${cmdText.slice(0, 48)}...` : cmdText, // 截断长命令
      suffix: args.timeout_sec ? ` (${args.timeout_sec}s)` : '', // 超时后缀
      fullHint: cmdText, // 完整命令提示
    }
  }
  if (tool.name === 'update_plan') { // 动态步骤规划：展示 `更新计划 ☑ N 步`
    const count = Array.isArray(args.steps) ? args.steps.length : 0 // 步骤数
    return {
      verb: '更新计划', // 动作动词
      icon: '☑', // 清单符号
      iconClass: 'icon-dir', // 清单图标样式
      target: `${count} 个执行步骤`, // 摘要
      suffix: '', // 无后缀
      fullHint: '同步刷新任务步骤进度卡片', // 提示
    }
  }
  return { // 未来扩展新工具的通用兜底样式
    verb: '调用工具', // 通用动词
    icon: '⚙', // 通用图标
    iconClass: 'icon-code', // 默认样式
    target: tool.name, // 工具名
    suffix: '', // 无后缀
    fullHint: tool.name, // 悬停提示
  }
}

// 计算属性：分离出思维链/中间思考文本条目
const thoughtItems = computed(() =>
  props.processItems.filter((item) => item.type === 'reasoning' || item.type === 'thought'),
)

// 计算属性：分离出工具调用条目列表（精简模式下自动隐藏由 PlanChecklist 展示的 update_plan 内部刷新调用）
const toolEntries = computed(() =>
  props.processItems
    .filter((item) => item.type === 'tool') // 仅保留工具项
    .filter((tool) => showDetailed.value || tool.name !== 'update_plan') // 默认隐藏 update_plan 避免与底部任务卡片重复
    .map((tool) => ({ // 合并原始工具对象与语义展示字段
      tool, // 原始工具对象
      meta: describeTool(tool), // 语义展示信息
    })),
)

// 计算属性：按动作类型汇总工具次数（如 `浏览目录(1) · 检索代码(2) · 读取文件(4)`），让主干过程一目了然
const actionGroupSummary = computed(() => {
  const countMap = new Map() // 按首次出现顺序统计各类动作执行次数
  for (const entry of toolEntries.value) { // 遍历当前可见工具条目
    const verb = entry.meta.verb // 读取中文动作动词
    countMap.set(verb, (countMap.get(verb) || 0) + 1) // 累加次数
  }
  if (countMap.size === 0) return '' // 无工具调用时返回空串
  return Array.from(countMap.entries()) // 格式化为 `动词(次数)` 紧凑主干摘要
    .map(([verb, cnt]) => (cnt > 1 ? `${verb}(${cnt})` : verb))
    .join(' · ')
})

// 计算属性：格式化耗时文案（不足 1 秒保留 1 位小数，>=1 秒取整秒更贴近截图风格）
const durationLabel = computed(() => {
  const sec = Number(props.elapsedSec || 0) // 转为数值
  if (sec < 1 && sec > 0) return `${sec.toFixed(1)}s` // 亚秒级展示一位小数
  return `${Math.max(1, Math.round(sec))}s` // 常规取整秒（如 18s）
})

// 计算属性：生成顶层标题文案（如“思考与执行中 4s”或“已思考执行 18s”）
const headerLabel = computed(() => {
  if (props.streaming) { // 进行中显示实时状态与计时
    const secText = props.elapsedSec > 0 ? ` ${durationLabel.value}` : '' // 拼接已用秒数
    return `${props.statusText || '正在思考与执行'}${secText}` // 返回动态文案
  }
  return `已思考执行 ${durationLabel.value}` // 完成后固定为简洁用时摘要
})

// 计算属性：判断当前消息是否有需要展示的过程信息
const hasContent = computed(() =>
  props.streaming || thoughtItems.value.length > 0 || toolEntries.value.length > 0,
)
</script>

<template>
  <!-- 仅在存在思考、工具调用或进行中状态时渲染折叠区块 -->
  <div v-if="hasContent" class="thinking-process">
    <!-- 顶层一行触发器：模仿 `Worked for 18s ⌄` 极简风格，展开时附带精简/完整切换 -->
    <div class="thinking-header-row">
      <button type="button" class="thinking-trigger" @click="toggleRoot">
        <span v-if="streaming" class="thinking-pulse"></span>
        <span class="thinking-title">{{ headerLabel }}</span>
        <span v-if="!isOpen && actionGroupSummary" class="thinking-inline-summary">· {{ actionGroupSummary }}</span>
        <span class="thinking-chevron" :class="{ 'is-open': isOpen }">⌄</span>
      </button>
      <button
        v-if="isOpen"
        type="button"
        class="thinking-mode-btn"
        @click="showDetailed = !showDetailed; if (showDetailed) actionsOpen = true"
      >
        {{ showDetailed ? '精简视图' : '查看完整' }}
      </button>
    </div>

    <!-- 展开后的层级过程面板（默认仅展示精简主干，按需点开全文与工具明细） -->
    <div v-if="isOpen" class="thinking-body">
      <!-- 1. 深度思考或前置思考：默认折叠为单行摘要，点击或切换完整视图时展开全文 -->
      <div v-for="(item, idx) in thoughtItems" :key="`th_${idx}`" class="thought-snippet">
        <button type="button" class="thought-snippet-toggle" @click="toggleThought(idx)">
          <span class="thought-snippet-label">
            {{ item.type === 'reasoning' ? '深度思考' : `思考 · Step ${item.step || 1}` }}
          </span>
          <span v-if="!showDetailed && !expandedThoughtMap[idx]" class="thought-snippet-preview">
            {{ summarizeThought(item.content) }}
          </span>
          <span class="thought-snippet-len">{{ String(item.content || '').length }} 字</span>
          <span class="thinking-chevron" :class="{ 'is-open': showDetailed || expandedThoughtMap[idx] }">⌄</span>
        </button>
        <div v-if="showDetailed || expandedThoughtMap[idx]" class="thought-snippet-text">{{ item.content }}</div>
      </div>

      <!-- 2. 二级工具动作分组（类似 `Explored file, edited file ⌄`） -->
      <div v-if="toolEntries.length > 0" class="action-group">
        <button type="button" class="action-group-trigger" @click="actionsOpen = !actionsOpen">
          <span>{{ actionGroupSummary }}</span>
          <span class="action-group-count">({{ toolEntries.length }})</span>
          <span class="thinking-chevron" :class="{ 'is-open': actionsOpen }">⌄</span>
        </button>

        <!-- 3. 三级单行动作明细（类似 `Analyzed {} style.css#L250-340`），点击可看入参/输出 -->
        <div v-if="actionsOpen" class="action-list">
          <div v-for="entry in toolEntries" :key="entry.tool.callId" class="action-item">
            <button
              type="button"
              class="action-row"
              :title="entry.meta.fullHint"
              @click="toggleToolDetail(entry.tool.callId)"
            >
              <span class="action-verb">{{ entry.meta.verb }}</span>
              <span class="action-icon" :class="entry.meta.iconClass">{{ entry.meta.icon }}</span>
              <span class="action-target">{{ entry.meta.target }}</span>
              <span v-if="entry.meta.suffix" class="action-suffix">{{ entry.meta.suffix }}</span>

              <span v-if="entry.tool.status === 'running'" class="action-state is-running">执行中...</span>
              <span v-else-if="!entry.tool.ok" class="action-state is-err">失败</span>
              <span v-else-if="entry.tool.durationMs != null" class="action-duration">
                {{ entry.tool.durationMs }}ms
              </span>
            </button>

            <!-- 点击单行后就地展开该工具的原始 JSON 入参与 Observation 输出 -->
            <div v-if="expandedToolMap[entry.tool.callId]" class="action-detail">
              <div class="action-detail-block">
                <div class="tool-section-title">入参 (Arguments)</div>
                <pre class="tool-pre">{{ formatArgsPretty(entry.tool.arguments) }}</pre>
              </div>
              <div v-if="entry.tool.output !== undefined" class="action-detail-block">
                <div class="tool-section-title">输出 (Observation)</div>
                <pre class="tool-pre tool-output">{{ entry.tool.output }}</pre>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 若刚开始思考、尚无具体步骤时展示轻量占位提示 -->
      <div v-if="streaming && thoughtItems.length === 0 && toolEntries.length === 0" class="thinking-placeholder">
        正在分析问题并决定下一步操作...
      </div>
    </div>
  </div>
</template>
