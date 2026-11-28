# Clonoth Web 前端

基于 React + Vite + Tailwind CSS 的 Web 管理界面。由 Supervisor 以静态文件形式挂载，提供对话、节点管理、模型配置、审批等功能。

## 目录结构

```
adapters/web/
└── frontend/
    ├── src/
    │   ├── components/     # React 组件
    │   │   ├── chat/       # 对话界面
    │   │   └── settings/   # 设置面板（节点、工具、模型、MCP 等）
    │   ├── api/            # Supervisor API 客户端
    │   ├── stores/         # Zustand 状态管理
    │   └── App.tsx         # 路由入口
    ├── dist/               # 构建产物（由 Supervisor 挂载）
    ├── vite.config.ts      # Vite 配置，base 路径为 /web/
    ├── tailwind.config.ts  # Tailwind CSS 配置
    ├── package.json
    └── tsconfig.json
```

## 前置依赖

- Node.js 18+
- npm 或 pnpm

## 构建步骤

### 1. 安装依赖

```bash
cd adapters/web/frontend
npm ci
```

`npm ci` 会严格按照 `package-lock.json` 安装依赖，更适合部署环境。日常开发需要更新依赖时再使用 `npm install`。

### 2. 开发模式

```bash
npm run dev
# 访问 http://localhost:5173/web/
```

开发模式下，API 请求需要 Supervisor 在 `http://127.0.0.1:8765` 运行。可在 `src/api/supervisorClient.ts` 中修改默认地址。

### 3. 生产构建

```bash
npm run build
```

构建产物输出到 `dist/` 目录。

### 4. 测试

```bash
npm run test:run
```

前端单测用 vitest（只在 devDependencies，不需要浏览器环境），覆盖事件 reducer、URL 路由解析、旧 chunk 自动刷新判定等纯函数。只在构建机运行；`npm run build` 不依赖测试。`python scripts/check.py --with-frontend` 会先跑测试再构建。

## Web 语音输入与 TTS 自动朗读

当前 Web 前端使用 Mimo ASR，并通过 Supervisor 的统一 TTS 接口使用 Mimo 或本地 Ryza ONNX TTS。

相关说明见：

```text
docs/web_voice_tts_mimo.md
```

主要能力包括：

- 麦克风录音自动转 wav 后提交 ASR；
- `Alt+M` 快捷键开始或停止录音；
- 麦克风录音超过 120 秒会自动停止并进入识别流程；
- 识别结果自动发送；
- 输入栏 TTS 模式按钮，支持静音、语音、总是；
- 输入栏 TTS 音色选择，支持本地 Ryza ONNX 的中文、日文及对应低语预设；
- 输入栏 TTS 音量滑块；
- `[TTS:auto]` 短标记触发 `web_tts_reply_policy` skill；
- 助手用 `<tts>...</tts>` 或 `[[tts]]...[[/tts]]` 标出适合朗读的内容；
- 多段 TTS 逐段合成并顺序播放；
- 每段 TTS 音频最多播放 120 秒，超时会自动停止并释放资源；
- 流式输出过程中提前检测完整 TTS 段并进入播放队列；
- 自动朗读只处理明确标记的 TTS 段，避免误读代码、日志和 diff。

## 部署方式

### 方式一：Supervisor 自动挂载（默认）

Supervisor 启动时会自动检测 `adapters/web/frontend/dist/` 目录。如果存在，将其挂载到 `/web/` 路径：

```
http://{supervisor_host}:{supervisor_port}/web/
```

无需额外配置。只需确保 `dist/` 目录存在即可。

### 方式二：独立 HTTP 服务

也可以用 nginx 或其他 Web 服务器单独托管 `dist/` 目录。需要配置反向代理，将 `/v1/` 路径转发到 Supervisor API：

```nginx
server {
    listen 80;
    server_name clonoth.example.com;

    location /web/ {
        alias /path/to/clonoth/adapters/web/frontend/dist/;
        try_files $uri $uri/ /web/index.html;
    }

    location /v1/ {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

## 生产部署注意事项

### 构建产物同步

在多实例部署中，应在构建机（开发仓库）中执行 `npm run build`，然后将整个 `dist/` 目录（包括 `index.html`）复制到各生产实例。不要在生产实例中单独构建：一是每次 Vite 构建会生成不同的文件名哈希，导致 `index.html` 引用的文件名与实际文件不匹配；二是低配服务器上构建前端内存压力大。

```bash
# 正确做法
cd /path/to/clonoth-dev/adapters/web/frontend
npm ci
npm run build
rm -rf /path/to/production/adapters/web/frontend/dist
mkdir -p /path/to/production/adapters/web/frontend/dist
cp -a dist/. /path/to/production/adapters/web/frontend/dist/
```

⚠️ 注意：

- `cp -a dist/. 目标目录/` 复制的是 `dist` 目录中的内容。
- 不要写成 `cp -r dist/ 目标目录/dist/`，否则在目标目录已存在时可能得到 `dist/dist/` 这种嵌套目录。
- 多实例部署时，应先在同一个构建目录生成 `dist/`，再同步到各生产实例。

### 按需加载的 chunk 与已打开的旧页面

设置页按需加载，产物里有多个 `assets/*-<hash>.js`。整目录替换 `dist/` 后，部署前就打开的页面再去加载旧 hash 的 chunk 会 404。前端的处理（`frontend/src/chunkReload.ts`）：

- 捕获 `vite:preloadError` 后自动刷新一次；`index.html` 返回 `no-cache`，刷新即拿到新入口。
- 刷新时间记在 `sessionStorage`，60 秒内再次失败不再刷新（避免服务器真缺文件时循环刷新），由该区域的错误边界显示错误和“刷新页面”按钮。
- 有未保存的编辑时，浏览器会先弹出离开确认。

服务器端流程不变，上述处理已足够。如果希望旧页面完全无感（不刷新），可以只在**构建机**上把“退役”的旧 hash 文件保留一段时间，随上面的 `cp -a dist/.` 一并同步过去。保留期按“退役时间”计算（文件不再属于当前版本的时刻），超过一天就删除，避免 `dist/` 无限增长。示例：

```bash
cd /path/to/clonoth-dev/adapters/web/frontend
RETIRED="$HOME/.cache/clonoth-web-retired"   # 构建机本地目录，不入库、不在服务器上
mkdir -p "$RETIRED"
# 1. 上一版资源即将退役：首次进入保留区时记下当前时间（cp 不带 -p）
if [ -d dist/assets ]; then
  for f in dist/assets/*; do [ -e "$RETIRED/$(basename "$f")" ] || cp "$f" "$RETIRED/"; done
fi
# 2. 删除退役超过一天的文件
find "$RETIRED" -type f -mtime +0 -delete
# 3. 正常构建，再把保留区文件放回（不覆盖同名新文件）
npm ci && npm run build
cp -n "$RETIRED"/* dist/assets/ 2>/dev/null || true
# 4. 按上文整目录同步 dist/
```

构建机内存不足时可以在构建机上设 `NODE_OPTIONS=--max-old-space-size=<MB>`；不要写进 `package.json` 或服务器脚本。

### Admin Token

设置面板中的部分功能（节点编辑、工具管理、模型配置、引擎重启等）需要 Admin Token。Token 存储在 `data/.admin_token` 文件中，首次使用时在前端设置页面输入。

### base 路径

`vite.config.ts` 中 `base` 设置为 `/web/`，与 Supervisor 的挂载路径一致。如需修改挂载路径，需同步修改 `vite.config.ts` 中的 `base` 和 Supervisor 中的 `app.mount()` 路径。

## 技术栈

- React 18
- Vite 6
- Tailwind CSS 4
- Zustand（状态管理）
- js-yaml（配置文件解析）
- react-markdown + remark-gfm（Markdown 渲染）
- Vitest + Testing Library（测试）
