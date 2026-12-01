import { createApp } from 'vue'
import { createPinia } from 'pinia'

import 'element-plus/es/components/message/style/css'
import 'element-plus/es/components/message-box/style/css'
import 'element-plus/es/components/loading/style/css'
import 'element-plus/theme-chalk/dark/css-vars.css'
import 'nprogress/nprogress.css'
import './styles/theme.css'

import {
  Platform, Fold, Expand, Moon, Sunny, ArrowDown,
  Odometer, Upload, VideoPlay, MagicStick, Connection, Files,
  CircleCheck, Document, Message, Iphone, Share,
  Loading, Select, CircleClose, Refresh, CopyDocument,
  Download, Delete, Link, Search, Menu, Warning, CreditCard,
} from '@element-plus/icons-vue'

import App from './App.vue'
import router from './router'

const ICONS = {
  Platform, Fold, Expand, Moon, Sunny, ArrowDown,
  Odometer, Upload, VideoPlay, MagicStick, Connection, Files,
  CircleCheck, Document, Message, Iphone, Share,
  Loading, Select, CircleClose, Refresh, CopyDocument,
  Download, Delete, Link, Search, Menu, Warning, CreditCard,
}

const app = createApp(App)
for (const [name, comp] of Object.entries(ICONS)) app.component(name, comp)

app.config.errorHandler = (err, _instance, info) => {
  console.error('[Regix UI Error]', info, err)
}

app.use(createPinia())
app.use(router)
app.mount('#app')
