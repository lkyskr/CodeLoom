import { createApp } from 'vue' // 导入 Vue 3 应用实例创建函数
import App from './App.vue' // 导入根组件 App.vue
import './style.css' // 导入全局暗色 IDE 风格样式表

const app = createApp(App) // 基于根组件创建 Vue 应用实例
app.mount('#app') // 将应用挂载到 index.html 中的 #app 节点
