// This entry file is added by the React Vite skeleton to mount the Clonoth web app.
// It imports the global Duties theme once and renders App inside React StrictMode for development checks.
// The purpose is to keep startup minimal while the real Supervisor connection is deferred.
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import App from './App';
import { installStaleChunkReload } from './chunkReload';
import { installThemeSync } from './theme';
import './styles/index.css';
// 提示词结构编辑器的共享样式：设置「提示词」页直接使用，插件面板经 themeBridge 注入同一份规则。
import './styles/prompt-layout.css';

// 必须先于渲染安装：首屏之后的任何懒加载都可能撞上部署后的旧 chunk。
installStaleChunkReload();
// 接管 index.html 首屏脚本设置的主题类，之后偏好 / 系统配色变化即时生效。
installThemeSync();

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
