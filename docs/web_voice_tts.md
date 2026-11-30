# Clonoth 语音输入与 TTS 实现参考

本文记录 Clonoth 的语音输入（Mimo ASR）、统一 TTS（Mimo 在线、本地 Ryza ONNX）与 `<tts>` 标记协议的当前实现。Web、QQ（OneBot）、Discord 使用同一套标记和同一个合成接口。

## 1. 配置：`data/config.yaml` 的 `audio` 块

所有语音配置只在这一处。没有写的后端不会启用，例如生产机不写 `ryza_onnx` 就不会加载本地模型。

```yaml
audio:
  tts:
    default: mimo              # 标签和请求都没指定 backend 时使用的后端
  mimo:                        # ASR 与 TTS 共用；值可写 ${ENV_NAME}
    base_url: "https://api.xiaomimimo.com"
    api_key: "${MIMO_API_KEY}"
    asr_path: /v1/chat/completions
    asr_model: mimo-v2.5-asr
    asr_language: auto
    tts_path: /v1/chat/completions
    tts_model: mimo-v2.5-tts
    tts_voice: mimo_default    # 默认音色
    tts_format: wav
    timeout: "60"
    ffmpeg_path: ""            # 可选，QQ 等非 wav/mp3 输入转码用
  ryza_onnx:                   # 可选，需要模型包和 onnxruntime
    package_dir: /path/to/ryza_v2proplus_onnx_deploy
    device: cpu                # cpu | cuda | hybrid
    default_voice: normal_cn   # normal_cn | normal_ja | whisper_cn | whisper_ja
    seed: 1234
    idle_unload_sec: 30        # 空闲多久卸载模型；0 = 常驻
    validate_hashes: false
```

Web“设置 → 语音”页读写这个块（`GET/POST /v1/config/audio`，写入经配置审计），保存后立即生效。

**一次性迁移**：Supervisor 加载配置时，如果发现旧的 `mimo_audio` 段，或 `config/runtime*.yaml` 里的 `tts_backend`、`local_onnx_tts_*` 键，会先把 `data/config.yaml` 备份为 `data/config.yaml.bak-audio`，再原子写入新的 `audio` 块，并从本机覆盖文件 `runtime.local.yaml`（config 目录下，不入库）删除旧键。`mimo_audio` 原样移到 `audio.mimo`；只有配置了模型包路径时才生成 `audio.ryza_onnx`。平台级 `CLONOTH_TTS_BACKEND`、`CLONOTH_{ONEBOT,DISCORD}_TTS_{VOICE,INSTRUCTION,BACKEND}` 已删除，平台只决定音频格式（`*_TTS_FORMAT`）。

## 2. 接口

| 接口 | 说明 |
|---|---|
| `POST /v1/audio/transcribe` | Mimo ASR，表单字段 `file`；未配置 `audio.mimo` 返回 503 |
| `GET /v1/audio/tts/backends` | 已启用的后端、默认后端，以及每个后端的 `max_chars`、`formats`、`voices`（空表示任意音色名）、`default_voice`、`instruction_max` |
| `POST /v1/audio/synthesize` | `{text, backend?, voice?, instruction?, format?, conversation_key?}`，返回音频附件 |

合成规则：

1. `backend` 为空时用 `audio.tts.default`；指定了未启用的后端返回 400；一个后端都没启用返回 503。
2. 文本、格式、音色、演绎指导都按该后端的限制校验，不合法返回 400，不做静默改写。
3. 音频保存在 `data/attachments/<会话>/` 下，随附件一起由 `engine/data_cleanup.py` 清理。

后端实现在 `supervisor/tts/`：`base.py`（`TtsBackend` 协议、`TtsLimits`）、`mimo.py`、`ryza_onnx.py`、`service.py`（`TtsService`）、`migration.py`。

### 2.1 Mimo

V2.5 chat-completions 风格接口，鉴权用 `api-key` 头。ASR 的音频以 data URL 放在 `input_audio.data`，只接受 wav/mp3（其他格式经 ffmpeg 转码）。TTS 的目标文本放在 `assistant` 消息，`instruction` 放在 `user` 消息，音频参数放在 `audio` 字段，返回从 `message.audio.data` 读取 base64。支持格式 wav、mp3、pcm16；音色为任意名称（默认 `tts_voice`）。

### 2.2 本地 Ryza ONNX

四个参考音频音色：`normal_cn`、`normal_ja`、`whisper_cn`、`whisper_ja`。单次最长 510 字符，只输出 wav，不支持 `instruction`。模型在首次请求时延迟加载，合成串行执行，空闲 `idle_unload_sec` 秒后卸载（用事件循环计时器，不开线程）。音色由标签或请求明确给出，不做语言检测改写。

## 3. `<tts>` 标记协议

```text
<tts voice="whisper_cn" instruction="轻声" backend="ryza_onnx">请慢慢放松下来。</tts>
```

1. 三个属性都可省略：`voice` 是后端的音色名，`instruction` 是演绎提示（仅支持它的后端），`backend` 是已启用的后端名。省略时用后端默认值。
2. 标记内的文字**仍显示在正文中**；标记只表示“这段也要读出来”。
3. 每段单独合成，同一条回复可以混用后端和音色。
4. 代码块与行内代码里的标记按普通文字处理；标签不区分大小写；嵌套标签并入外层段；多余的 `</tts>` 被丢弃；未闭合的 `<tts>` 只显示不朗读；空段跳过；属性值可用 `&quot; &#39; &lt; &gt; &amp;`。
5. 旧的 `[[tts]]...[[/tts]]` 与 `preset=` 属性已删除，按普通文字/未知属性处理。

解析器只有两份，规则相同：Python 的 `clonoth_sdk/speech.py`（QQ、Discord 共用，也负责调用合成接口）与 Web 的 `adapters/web/frontend/src/utils/ttsMarkup.ts`。两者都用 `tests/data/tts_markup_cases.json` 的测试向量校验，改规则时先改向量。

不应放进 `<tts>` 的内容：代码、日志、表格、diff、工具结果、长列表、文件路径、命令和复杂符号。需要时在 `<tts>` 里改写成简短自然语言。`<tts>` 内也不要用 Markdown 列表、横杠项目符号、引用块等排版符号；“第一、第二”这类口语顺序表达可以用。

### 3.1 Mimo 风格标签

整体风格标签放在文本开头，例如 `（温柔）`、`(开心)`、`[粤语]`；音频标签可插入任意位置，例如 `[深呼吸]`、`[轻笑]`。克制使用，默认不用 `（唱歌）`，除非用户明确要求。

## 4. Web

- 麦克风按钮或 `Alt+M` 开始/停止录音，上限 120 秒；录音转 wav 后调用 ASR，识别结果自动发送。
- TTS 模式（本地偏好）：`off`“静音”、`voice-input`“语音”（默认，语音输入后的下一条回复自动朗读）、`always`“总是”。需要自动朗读时前端在消息末尾加 `[TTS:auto]`，由 `skills/web_tts_reply_policy` 给出完整规则，UI 隐藏该标记。
- 输入栏的“引擎”“音色”选项从 `/v1/audio/tts/backends` 读取：启用了多个后端才显示引擎选择；所选后端有固定音色表时才显示音色选择。标签上的 `backend`/`voice` 优先于本地偏好；偏好音色只发给偏好后端。
- 自动朗读只处理完整闭合的标记段，流式阶段一出现就入队；历史消息不自动朗读；已读段记 key 防重复。手动朗读在没有标记时回退为全文（去掉代码）。
- 全局播放队列与 120 秒单段上限保持不变；不要为 TTS 改动 WorkingGroup 的生命周期。

## 5. QQ 与 Discord

- 两个适配器用 `clonoth_sdk.speech.parse_segments` 解析，`speech.synthesize` 合成，只传自己的 `format`。
- 语音输入需要语音回复但模型没有标记时，用 `speech.fallback_text` 取一段去掉代码的正文（最长 600 字）。
- QQ 是否发送语音由 QQ 行为配置决定（`adapters/onebot/voice.py` 的 `voice_reply_allowed`）；Discord 由 `CLONOTH_DISCORD_VOICE_REPLY*` 决定。
- Discord 环境变量：`CLONOTH_DISCORD_VOICE_INPUT`、`CLONOTH_DISCORD_VOICE_REPLY`、`CLONOTH_DISCORD_VOICE_REPLY_ON_VOICE_INPUT`、`CLONOTH_DISCORD_TTS_FORMAT`、`CLONOTH_DISCORD_DELETE_AUDIO_AFTER_USE`。
