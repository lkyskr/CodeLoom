/**
 * 后端 HTTP 接口、企业级会话管理与 SSE 流式对话客户端封装模块
 */

/**
 * 拉取后端配置状态、数据库方言、默认代码仓库路径与已注册工具列表
 * @returns {Promise<Object>} 后端返回的 ConfigResponse 对象
 */
export async function fetchConfig() {
  const res = await fetch('/api/config') // 请求后端配置查询接口
  if (!res.ok) { // 非 2xx 状态码视为请求失败
    throw new Error(`加载后端配置失败 (${res.status})`) // 抛出带状态码的错误
  }
  return res.json() // 解析并返回 JSON 响应体
}

/**
 * 分页拉取活跃历史会话列表（按最近活跃时间倒序）
 * @param {number} limit 每页条数
 * @param {number} offset 偏移量
 * @returns {Promise<{items: Array, total: number}>} 会话分页响应
 */
export async function fetchSessions(limit = 50, offset = 0) {
  const url = `/api/sessions?limit=${limit}&offset=${offset}` // 拼接分页查询参数
  const res = await fetch(url) // 发起 GET 请求
  if (!res.ok) { // 检查响应状态
    throw new Error(`加载历史会话列表失败 (${res.status})`) // 抛出异常
  }
  return res.json() // 返回分页 JSON
}

/**
 * 拉取指定会话的完整持久化消息记录（含三层折叠思考过程与工具详情）
 * @param {string} sessionId 目标会话 ID
 * @returns {Promise<{session: Object, messages: Array}>} 会话元信息与聚合消息数组
 */
export async function fetchSessionMessages(sessionId) {
  const url = `/api/sessions/${encodeURIComponent(sessionId)}/messages` // 编码会话 ID 拼接详情接口
  const res = await fetch(url) // 发起 GET 请求
  if (!res.ok) { // 会话不存在或接口失败
    const err = new Error(`加载会话记录失败 (${res.status})`) // 构造错误对象
    err.status = res.status // 附加 HTTP 状态码便于上层区分 404
    throw err // 抛出错误
  }
  return res.json() // 返回会话详情与前端可直接渲染的消息列表
}

/**
 * 重命名指定会话的显示标题
 * @param {string} sessionId 目标会话 ID
 * @param {string} title 新标题文本
 * @returns {Promise<Object>} 更新后的会话摘要
 */
export async function renameSession(sessionId, title) {
  const url = `/api/sessions/${encodeURIComponent(sessionId)}` // 拼接会话资源地址
  const res = await fetch(url, { // 发起 PATCH 局部更新请求
    method: 'PATCH', // RESTful 局部修改方法
    headers: { 'Content-Type': 'application/json' }, // 声明 JSON 请求体
    body: JSON.stringify({ title }), // 序列化新标题
  })
  if (!res.ok) { // 检查状态码
    throw new Error(`重命名会话失败 (${res.status})`) // 抛出异常
  }
  return res.json() // 返回更新后的摘要对象
}

/**
 * 通知后端软删除指定 sessionId 的会话记录
 * @param {string} sessionId 目标会话唯一标识
 * @returns {Promise<Object>} 删除结果响应
 */
export async function deleteSession(sessionId) {
  const url = `/api/sessions/${encodeURIComponent(sessionId)}` // 对会话 ID 做 URL 编码后拼接接口路径
  const res = await fetch(url, { method: 'DELETE' }) // 发起 DELETE 请求执行软删除
  if (!res.ok) { // 检查 HTTP 响应状态
    throw new Error(`删除会话失败 (${res.status})`) // 抛出删除失败错误
  }
  return res.json() // 解析并返回 JSON 响应
}

/**
 * 发起 POST SSE 流式对话请求，使用 ReadableStream 逐块解码并分发标准 SSE 事件帧
 * @param {Object} params 请求参数集合
 * @param {string} params.sessionId 会话唯一标识
 * @param {string} params.message 用户当前输入的问题
 * @param {string} params.repoPath 目标代码仓库路径
 * @param {AbortSignal} params.signal 用于手动中断流式请求的 AbortSignal
 * @param {(eventName: string, data: Object) => void} params.onEvent 收到单条事件时的回调函数
 */
export async function streamChat({ sessionId, message, repoPath, planningMode = false, executionMode = 'single', signal, onEvent }) {
  const res = await fetch('/api/chat/stream', { // 向后端 SSE 流式接口发起 POST 请求
    method: 'POST', // 使用 POST 传递较长的对话内容与参数
    headers: { 'Content-Type': 'application/json' }, // 声明 JSON 请求体
    body: JSON.stringify({ // 序列化请求载荷
      session_id: sessionId, // 会话 ID
      message, // 用户消息文本
      repo_path: repoPath || null, // 目标仓库路径，为空时传 null 使用后端默认值
      planning_mode: Boolean(planningMode), // M3 规划模式开关
      execution_mode: executionMode || 'single', // M4 执行模式（single / multi_agent）
    }),
    signal, // 绑定取消信号，支持前端点击“停止生成”
  })

  if (!res.ok) { // 拦截 HTTP 层报错（如 422 参数校验失败或 500 服务端异常）
    const errText = await res.text() // 读取原始报错文本
    throw new Error(`请求失败 (${res.status}): ${errText}`) // 抛出完整错误消息
  }

  const reader = res.body.getReader() // 获取底层二进制流读取器
  const decoder = new TextDecoder('utf-8') // 创建 UTF-8 流式文本解码器（防止多字节中文被截断乱码）
  let buffer = '' // 跨分片缓冲区，保存尚未收到完整 `\n\n` 结束符的半截事件

  /**
   * 解析单个完整 SSE 事件块（包含 event: 行和一条或多条 data: 行）并回调 onEvent
   * @param {string} rawBlock 单个事件块原始文本
   */
  const dispatchBlock = (rawBlock) => {
    const lines = rawBlock.replace(/\r\n/g, '\n').split('\n') // 统一换行符并按行切分
    let eventName = 'message' // 默认 SSE 事件名称为 message
    const dataLines = [] // 收集所有 data: 行内容

    for (const line of lines) { // 逐行解析字段前缀
      if (line.startsWith('event:')) { // 提取事件名称
        eventName = line.slice(6).trim() // 去掉 `event:` 前缀及首尾空白
      } else if (line.startsWith('data:')) { // 提取数据载荷
        dataLines.push(line.slice(5).trim()) // 去掉 `data:` 前缀并暂存
      }
    }

    if (dataLines.length === 0) return // 无数据行（如纯心跳注释）直接忽略
    const payloadText = dataLines.join('\n') // 按 SSE 规范合并多行 data
    try { // 尝试将载荷解析为 JSON 对象
      const parsed = JSON.parse(payloadText) // 反序列化 JSON
      onEvent(eventName, parsed) // 分发结构化事件给调用方
    } catch { // 若载荷不是合法 JSON 则降级包裹为 raw 字段透传
      onEvent(eventName, { raw: payloadText }) // 兜底回调
    }
  }

  // 持续循环读取网络流分片，直到服务端关闭流
  while (true) {
    const { value, done } = await reader.read() // 读取下一个 Uint8Array 数据块
    if (done) break // 流结束时跳出循环

    buffer += decoder.decode(value, { stream: true }) // 增量解码并拼接到缓冲区
    const normalized = buffer.replace(/\r\n/g, '\n') // 统一换行符，便于按 `\n\n` 切分事件帧
    const blocks = normalized.split('\n\n') // 按 SSE 帧分隔符切分出完整事件块
    buffer = blocks.pop() || '' // 最后一个元素可能是不完整残片，留回缓冲区等待下一包

    for (const block of blocks) { // 逐条分发已收全的事件块
      if (block.trim()) { // 跳过空白块
        dispatchBlock(block) // 解析并回调
      }
    }
  }

  if (buffer.trim()) { // 流结束后若缓冲区仍有残留有效事件，做最终冲刷分发
    dispatchBlock(buffer) // 解析最后一条事件
  }
}

/**
 * 查询指定代码仓库的 M2 知识库索引状态、Qdrant 连通性与语言分布
 * @param {string} repoPath 目标代码仓库路径（为空使用后端默认路径）
 * @returns {Promise<Object>} RagStatusResponse 对象
 */
export async function fetchRagStatus(repoPath = '') {
  const query = repoPath ? `?repo_path=${encodeURIComponent(repoPath)}` : '' // 按需拼接仓库路径查询参数
  const res = await fetch(`/api/rag/status${query}`) // 发起 GET 状态查询
  if (!res.ok) { // 检查 HTTP 响应状态
    throw new Error(`查询知识库状态失败 (${res.status})`) // 抛出带状态码的错误
  }
  return res.json() // 解析并返回 JSON 状态对象
}

/**
 * 发起知识库 SSE 流式建库请求（支持增量更新与全量重建），实时回传建库进度
 * @param {Object} params 请求参数集合
 * @param {string} params.repoPath 目标代码仓库路径
 * @param {boolean} params.fullRebuild 是否全量重建（false 为按文件 Hash 增量更新）
 * @param {(eventName: string, data: Object) => void} params.onEvent 进度/完成/报错事件回调
 */
export async function streamRagIndex({ repoPath = '', fullRebuild = false, onEvent }) {
  const res = await fetch('/api/rag/index/stream', { // 向后端建库 SSE 接口发起 POST 请求
    method: 'POST', // POST 传递建库参数
    headers: { 'Content-Type': 'application/json' }, // 声明 JSON 请求体
    body: JSON.stringify({ // 序列化入参
      repo_path: repoPath || null, // 目标仓库路径
      full_rebuild: Boolean(fullRebuild), // 全量重建标志
    }),
  })
  if (!res.ok) { // 拦截非 2xx 错误
    const errText = await res.text() // 读取原始报错
    throw new Error(`建库请求失败 (${res.status}): ${errText}`) // 抛出完整异常
  }

  const reader = res.body.getReader() // 获取流读取器
  const decoder = new TextDecoder('utf-8') // 创建 UTF-8 流式解码器
  let buffer = '' // 跨分片事件缓冲区

  /**
   * 解析单条建库 SSE 事件块并通知回调
   * @param {string} rawBlock 原始事件块
   */
  const dispatchBlock = (rawBlock) => {
    const lines = rawBlock.replace(/\r\n/g, '\n').split('\n') // 拆分事件行
    let eventName = 'message' // 默认事件名
    const dataLines = [] // 收集 data 行
    for (const line of lines) { // 逐行解析前缀
      if (line.startsWith('event:')) { // 读取事件名
        eventName = line.slice(6).trim() // 去除前缀
      } else if (line.startsWith('data:')) { // 读取数据载荷
        dataLines.push(line.slice(5).trim()) // 收集 JSON 文本
      }
    }
    if (dataLines.length === 0) return // 忽略空帧
    try { // 解析 JSON 载荷
      onEvent(eventName, JSON.parse(dataLines.join('\n'))) // 回调结构化事件
    } catch { // 非法 JSON 兜底透传
      onEvent(eventName, { message: dataLines.join('\n') }) // 降级透传
    }
  }

  while (true) { // 持续消费流分片直至完成
    const { value, done } = await reader.read() // 读取下一个分片
    if (done) break // 流结束跳出
    buffer += decoder.decode(value, { stream: true }) // 增量解码拼接
    const blocks = buffer.replace(/\r\n/g, '\n').split('\n\n') // 按标准 SSE 帧分隔
    buffer = blocks.pop() || '' // 保留末尾可能未收全的半帧
    for (const block of blocks) { // 逐条分发完整事件
      if (block.trim()) dispatchBlock(block) // 分发非空块
    }
  }
  if (buffer.trim()) dispatchBlock(buffer) // 冲刷残留事件
}

/**
 * 调用后端混合检索引擎（Vector + BM25 + RRF + Rerank）直接试搜代码知识库
 * @param {Object} params 检索参数
 * @returns {Promise<Object>} RagSearchResponse 对象
 */
export async function searchKnowledgeBase({ query, repoPath = '', pathPrefix = '', language = '', topK = 5 }) {
  const res = await fetch('/api/rag/search', { // 发起混合检索 POST 请求
    method: 'POST', // POST 传递查询参数
    headers: { 'Content-Type': 'application/json' }, // 声明 JSON 请求体
    body: JSON.stringify({ // 序列化检索入参
      query, // 查询问题或关键词
      repo_path: repoPath || null, // 目标仓库路径
      path_prefix: pathPrefix || '', // 可选路径前缀
      language: language || '', // 可选语言过滤
      top_k: topK, // 返回条数
    }),
  })
  if (!res.ok) { // 检查响应状态
    const errText = await res.text() // 读取错误详情
    throw new Error(`混合检索失败 (${res.status}): ${errText}`) // 抛出异常
  }
  return res.json() // 返回命中列表 JSON
}

/**
 * 提交 HITL 人工审批决议（批准/拒绝），并以 SSE 流无缝续接 Agent 后续推理与自愈执行
 * @param {Object} params 审批参数
 * @param {string} params.approvalId 待审批唯一 ID
 * @param {boolean} params.approved 是否批准执行
 * @param {string} params.reason 可选审批附言或拒绝理由
 * @param {AbortSignal} params.signal 取消信号
 * @param {(eventName: string, data: Object) => void} params.onEvent SSE 事件回调
 */
export async function streamApprovalDecision({ approvalId, approved, reason = '', signal, onEvent }) {
  const res = await fetch(`/api/approvals/${encodeURIComponent(approvalId)}`, { // 提交审批决议并建立恢复流
    method: 'POST', // POST 提交决议
    headers: { 'Content-Type': 'application/json' }, // JSON 请求体
    body: JSON.stringify({ // 序列化决议载荷
      approved: Boolean(approved), // 批准或拒绝
      reason: reason || '', // 可选附言/拒绝理由
    }),
    signal, // 支持中途停止
  })
  if (!res.ok) { // 检查 HTTP 报错（如 404/409）
    const errText = await res.text() // 读取报错文本
    throw new Error(`提交审批决议失败 (${res.status}): ${errText}`) // 抛出异常
  }

  const reader = res.body.getReader() // 获取流读取器
  const decoder = new TextDecoder('utf-8') // 创建 UTF-8 解码器
  let buffer = '' // 分片缓冲

  /**
   * 解析单条恢复流 SSE 事件块并分发
   * @param {string} rawBlock 原始事件块
   */
  const dispatchBlock = (rawBlock) => {
    const lines = rawBlock.replace(/\r\n/g, '\n').split('\n') // 拆分行
    let eventName = 'message' // 默认事件名
    const dataLines = [] // 收集 data 行
    for (const line of lines) { // 逐行解析
      if (line.startsWith('event:')) { // 提取事件名
        eventName = line.slice(6).trim()
      } else if (line.startsWith('data:')) { // 提取数据载荷
        dataLines.push(line.slice(5).trim())
      }
    }
    if (dataLines.length === 0) return // 忽略空帧
    try { // 解析 JSON 并分发
      onEvent(eventName, JSON.parse(dataLines.join('\n')))
    } catch { // 非法 JSON 兜底透传
      onEvent(eventName, { raw: dataLines.join('\n') })
    }
  }

  while (true) { // 循环读取流分片
    const { value, done } = await reader.read() // 读取分片
    if (done) break // 流结束
    buffer += decoder.decode(value, { stream: true }) // 拼接解码文本
    const blocks = buffer.replace(/\r\n/g, '\n').split('\n\n') // 按帧切分
    buffer = blocks.pop() || '' // 留存残片
    for (const block of blocks) { // 分发完整帧
      if (block.trim()) dispatchBlock(block)
    }
  }
  if (buffer.trim()) dispatchBlock(buffer) // 冲刷末尾残留事件
}

/**
 * 查询指定仓库沉淀的全部跨会话长期记忆
 * @param {string} repoPath 目标仓库路径
 * @returns {Promise<Array>} 记忆列表
 */
export async function fetchMemories(repoPath = '') {
  const query = repoPath ? `?repo_path=${encodeURIComponent(repoPath)}` : '' // 拼接路径参数
  const res = await fetch(`/api/memories${query}`) // 发起 GET 请求
  if (!res.ok) throw new Error(`加载长期记忆失败 (${res.status})`) // 抛出异常
  return res.json() // 返回记忆数组
}

/**
 * 手动新增或更新一条项目级长期记忆
 * @param {{repoPath: string, category: string, title: string, content: string}} payload 记忆内容
 * @returns {Promise<Object>} 保存后的记忆对象
 */
export async function createMemory({ repoPath = '', category = 'convention', title, content }) {
  const res = await fetch('/api/memories', { // 发起 POST 请求
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ repo_path: repoPath || null, category, title, content }),
  })
  if (!res.ok) throw new Error(`保存长期记忆失败 (${res.status})`)
  return res.json()
}

/**
 * 删除指定 ID 的长期记忆
 * @param {string} memoryId 记忆主键
 * @returns {Promise<Object>} 删除结果
 */
export async function deleteMemory(memoryId) {
  const res = await fetch(`/api/memories/${encodeURIComponent(memoryId)}`, { method: 'DELETE' }) // 发起 DELETE
  if (!res.ok) throw new Error(`删除长期记忆失败 (${res.status})`)
  return res.json()
}

/**
 * 查询全部已连接的 MCP Server 及其动态发现的工具列表
 * @returns {Promise<Array>} MCP 服务列表
 */
export async function fetchMcpServers() {
  const res = await fetch('/api/mcp/servers') // 发起 GET 查询
  if (!res.ok) throw new Error(`查询 MCP 服务失败 (${res.status})`)
  return res.json()
}

/**
 * 动态连接外部 stdio MCP Server（或一键连接内置示例 MCP Server）
 * @param {Object} payload 连接参数
 * @returns {Promise<Object>} 已连接服务详情
 */
export async function connectMcpServer(payload) {
  const res = await fetch('/api/mcp/connect', { // 发起 POST 连接
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) {
    const errText = await res.text()
    throw new Error(`连接 MCP 服务失败 (${res.status}): ${errText}`)
  }
  return res.json()
}

/**
 * 断开指定名称的 MCP Server 并卸载其动态工具
 * @param {string} serverName 服务名称
 * @returns {Promise<Object>} 断开结果
 */
export async function disconnectMcpServer(serverName) {
  const res = await fetch(`/api/mcp/servers/${encodeURIComponent(serverName)}`, { method: 'DELETE' })
  if (!res.ok) throw new Error(`断开 MCP 服务失败 (${res.status})`)
  return res.json()
}

/**
 * 查询 Trace 列表与全局聚合指标（平均步数、工具成功率、总 Token 与费用）
 * @param {string} sessionId 可选按会话过滤（空串查全部）
 * @param {number} limit 返回条数上限
 * @returns {Promise<{overview: Object, items: Array}>} 观测概览与 Trace 数组
 */
export async function fetchTraces(sessionId = '', limit = 30) {
  const params = new URLSearchParams({ limit: String(limit) }) // 构造查询参数
  if (sessionId) params.set('session_id', sessionId) // 按需附加会话过滤
  const res = await fetch(`/api/traces?${params.toString()}`) // 发起 GET 请求
  if (!res.ok) throw new Error(`加载 Trace 列表失败 (${res.status})`)
  return res.json() // 返回 JSON
}

/**
 * 查询单条 Trace 的完整元信息与有序子 Span 瀑布流详情
 * @param {string} traceId 目标 trace_id
 * @returns {Promise<{trace: Object, spans: Array}>} Trace 与 Spans
 */
export async function fetchTraceDetail(traceId) {
  const res = await fetch(`/api/traces/${encodeURIComponent(traceId)}`) // 发起详情查询
  if (!res.ok) throw new Error(`加载 Trace 详情失败 (${res.status})`)
  return res.json() // 返回详情 JSON
}
