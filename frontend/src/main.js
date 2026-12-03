import { createApp } from 'vue'
import App from './App.vue'
import { i18n } from './lib/i18n'
import './style.css'

const app = createApp(App)
app.config.errorHandler = (err, _vm, info) => {
  console.error('[FileButler UI Error]', info, err)
}
window.addEventListener('unhandledrejection', (ev) => {
  console.error('[FileButler Unhandled Promise]', ev.reason)
})
app.use(i18n).mount('#app')
