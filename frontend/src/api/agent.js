/**
 * 后端 HTTP 接口与 SSE 流式对话客户端封装模块
 */

/**
 * 拉取后端配置状态、默认代码仓库路径与已注册工具列表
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
 * 通知后端清空指定 sessionId 的内存多轮对话历史
 * @param {string} sessionId 当前会话唯一标识
 * @returns {Promise<Object>} 清理结果响应
 */
export async function clearSession(sessionId) {
  const url = `/api/sessions/${encodeURIComponent(sessionId)}` // 对会话 ID 做 URL 编码后拼接接口路径
  const res = await fetch(url, { method: 'DELETE' }) // 发起 DELETE 请求清理会话
  if (!res.ok) { // 检查 HTTP 响应状态
    throw new Error(`清理会话失败 (${res.status})`) // 抛出清理失败错误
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
export async function streamChat({ sessionId, message, repoPath, signal, onEvent }) {
  const res = await fetch('/api/chat/stream', { // 向后端 SSE 流式接口发起 POST 请求
    method: 'POST', // 使用 POST 传递较长的对话内容与参数
    headers: { 'Content-Type': 'application/json' }, // 声明 JSON 请求体
    body: JSON.stringify({ // 序列化请求载荷
      session_id: sessionId, // 会话 ID
      message, // 用户消息文本
      repo_path: repoPath || null, // 目标仓库路径，为空时传 null 使用后端默认值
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
