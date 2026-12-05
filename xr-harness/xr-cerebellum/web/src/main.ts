import { createApp } from 'vue';
import App from './App.vue';
import { initializeLocale } from './i18n';
import { initializePlatformTheme } from './platformTheme';
import './style.css';
import './workflow.css';
import './diagnostics.css';
import './interactions.css';
import './theme.css';

initializeLocale();
initializePlatformTheme();
createApp(App).mount('#app');
