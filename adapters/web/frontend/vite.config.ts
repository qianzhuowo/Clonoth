// Vite builds the React frontend mounted under /web/.
// 构建只在构建机进行（adapters/web/README.md），这里的配置不得引入需要服务器执行的步骤。
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig } from 'vite';

// 第三方库拆成稳定的 vendor 包：业务代码每次部署都会变 hash，库代码通常不变，
// 浏览器缓存能直接命中，低带宽服务器少传一大块。粒度只分两份，不追求更细。
// js-yaml 只被懒加载的设置页使用，交给 Rollup 跟随设置页 chunk，不能强行放进首屏 vendor。
function vendorChunk(id: string): string | undefined {
  if (!id.includes('node_modules')) return undefined;
  if (/[\\/]node_modules[\\/](react|react-dom|scheduler)[\\/]/.test(id)) return 'vendor-react';
  if (/[\\/]node_modules[\\/]js-yaml[\\/]/.test(id)) return undefined;
  return 'vendor';
}

export default defineConfig({
  base: '/web/',
  plugins: [react(), tailwindcss()],
  build: {
    // 省掉逐文件 gzip 统计，减轻构建机负担；体积对比需要时自行统计。
    reportCompressedSize: false,
    rollupOptions: {
      output: { manualChunks: vendorChunk },
    },
  },
});
