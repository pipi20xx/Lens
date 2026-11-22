import { createApp } from 'vue'
import { createPinia } from 'pinia'
import vuetify from './plugins/vuetify'
import App from './App.vue'
import router from './router'
import { installChunkLoadRecovery } from '@/utils/chunkLoadRecovery'
import { glassI18n } from '@/glass/host/i18n'

// MDI 图标字体：本地打包（不再走 CDN），Vuetify 的 mdi 图标集依赖它
import '@mdi/font/css/materialdesignicons.css'

// 全局样式 — 四层架构入口（结构 → 令牌 → 视觉 → 主题）
// 第 4 层 ACG 主题由 DefaultLayout.vue 动态加载/卸载
import '@/styles/index.css'

const app = createApp(App)

app.use(createPinia())
app.use(vuetify)

// 懒加载 chunk 失效（重新构建/升级后旧哈希文件已删除）时自动刷新一次，
// 否则表现为「点左侧导航任意一项都加载不出来，只能强制刷新」。
// 必须在 app.use(router) 之前安装：vue-router 会在安装时立即发起首次导航，
// 首个 chunk 加载失败同样要能被接管。
installChunkLoadRecovery(router)

app.use(router)
app.use(glassI18n)

app.mount('#app')
