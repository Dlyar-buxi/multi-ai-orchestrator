"""multi_brain — 多大脑调度系统 MVP

架构（ChatGPT 2026-09-02 总调度方案）：

    用户任务
      ↓
    ChatGPT 总调度（Task Router，输出结构化 JSON 计划）
      ↓
    本地规则校正（brain_id 必须在 registry 内，否则回退规则派发）
      ↓
    Brain.ask()（chatgpt_web / glm_cli / 后续挂其他脑）
      ↓
    WorkBuddy 执行（硬护栏 > 现场事实 > 大脑计划）
      ↓
    观察 / 验收 / fallback

设计原则（来自 ChatGPT 咨询，逐条对应）：
- 不接 8 脑自由竞争，先做"总调度 + 注册表 + 执行"闭环
- dispatcher 第一版规则式，ChatGPT 只做高层 Task Router
- provider 是可替换 backend，调度只认 brain_id 不认具体模型
- 能力画像用运行数据 EMA 更新，质量分来自验收结果而非 LLM 打分
"""
__version__ = "0.1.0"
