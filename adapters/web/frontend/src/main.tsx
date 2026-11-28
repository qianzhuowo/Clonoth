// This entry file is added by the React Vite skeleton to mount the Clonoth web app.
// It imports the global Duties theme once and renders App inside React StrictMode for development checks.
// The purpose is to keep startup minimal while the real Supervisor connection is deferred.
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import App from './App';
import { installStaleChunkReload } from './chunkReload';
import './styles/index.css';

// 必须先于渲染安装：首屏之后的任何懒加载都可能撞上部署后的旧 chunk。
installStaleChunkReload();

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
