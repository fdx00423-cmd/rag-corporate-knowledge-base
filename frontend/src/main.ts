import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { ElButton, ElDialog, ElInput, ElSelect, ElOption, ElTable, ElTableColumn, ElTag } from 'element-plus'
import { localeContextKey } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { computed } from 'vue'
import 'element-plus/es/components/button/style/css'
import 'element-plus/es/components/dialog/style/css'
import 'element-plus/es/components/input/style/css'
import 'element-plus/es/components/select/style/css'
import 'element-plus/es/components/option/style/css'
import 'element-plus/es/components/table/style/css'
import 'element-plus/es/components/table-column/style/css'
import 'element-plus/es/components/tag/style/css'
import 'element-plus/es/components/message/style/css'
import 'element-plus/es/components/message-box/style/css'
import './style.css'
import App from './App.vue'

const app = createApp(App).use(createPinia())
app.provide(localeContextKey, computed(() => zhCn))
for (const component of [ElButton, ElDialog, ElInput, ElSelect, ElOption, ElTable, ElTableColumn, ElTag]) {
  app.component(component.name!, component)
}
app.mount('#app')
