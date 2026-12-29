import { createApp } from 'vue'
import ChatApp from '../chat/CompanionApp.vue'
import ConsoleApp from '../chat/ConsoleApp.vue'
import '../styles/variables.css'
import '../styles/global.css'

const isConsole = new URLSearchParams(window.location.search).get('view') === 'console'
createApp(isConsole ? ConsoleApp : ChatApp).mount('#app')
