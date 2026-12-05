import vue from '@vitejs/plugin-vue';
import { defineConfig } from 'vitest/config';

/**
 * 只 build 不 serve（单端口纪律，2026-10 用户定调）：产物 web/dist 由平台
 * 自托管——python cerebellum/platform/server.py 即 :5006 出页，页面与 API
 * 同源（客户端 base /cerebellum，服务端自带该前缀别名，见 http_api.py）。
 * 静态服务逐请求读盘（response_mixin）：改前端后 pnpm build、浏览器刷新
 * 即新版本，后端无需重启。不配置 dev server——前端开发同样走 build+刷新。
 */
export default defineConfig({
  plugins: [vue()],
  test: {
    environment: 'happy-dom',
    setupFiles: ['./test/setup.ts'],
  },
});
