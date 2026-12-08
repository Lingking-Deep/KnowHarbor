import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router from './router'
import './styles/theme.css'
import './styles/layout.css'
import './styles/components.css'
import './styles/parity.css'
import { installAutoTranslate } from './i18n/runtime'

// 所有请求直连真实后端（A 8010 / B 8001，经 Nginx 8080 分流）。

const app = createApp(App)

// 运行时翻译层：把模板里没写 t() 的长尾文案也纳入字典（同一本字典，同一套译文）
installAutoTranslate()

app.use(createPinia())
app.use(router)
app.mount('#app')