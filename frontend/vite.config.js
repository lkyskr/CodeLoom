import { defineConfig } from 'vite' // 导入 Vite 配置辅助函数，提供类型提示
import vue from '@vitejs/plugin-vue' // 导入官方 Vue 3 单文件组件编译插件

// 导出 Vite 构建与本地开发服务器配置
export default defineConfig({
  plugins: [vue()], // 注册 Vue 3 插件以解析 .vue 文件
  server: {
    host: '0.0.0.0', // 监听本机全部网卡，同时支持 127.0.0.1、localhost 与局域网 IP（如 192.168.x.x）访问
    port: 5555, // 前端开发服务器监听端口
    proxy: {
      '/api': { // 将所有 /api 开头的请求自动转发给 FastAPI 后端
        target: 'http://127.0.0.1:8000', // FastAPI 后端服务地址
        changeOrigin: true, // 修改请求头中的 Origin，避免跨域校验问题
      },
    },
  },
})
