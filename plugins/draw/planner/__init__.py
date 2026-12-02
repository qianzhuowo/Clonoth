"""NovelAI 场景规划协议（移植自 LittleWhiteBox modules/draw/shared，Apache-2.0，见 NOTICE）。

不访问网络、不依赖引擎运行时；只有 assembly 经 engine.prompt 读预设引用的片段。
- profile：后端可消费的字段能力（center/interact/uc/post_prompt）。
- contract：submit_scene_plan 的校验合同、错误码、纠错文案、JSON 修复。
- tool：submit_scene_plan 的工具 schema 与字段说明覆写。
- preset：提示词预设 target draw.planner 的槽位词表（阶段槽位与片段位），经 prompts face 注册。
- handoff / frame / assembly / messages：预置交换消息链的模板与组装（预设 + 阶段文本 → 消息）、消息链断言。
"""
