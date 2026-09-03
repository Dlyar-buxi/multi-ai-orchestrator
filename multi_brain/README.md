# multi_brain — 多大脑调度系统 MVP

> 架构来自 2026-09-02 ChatGPT 总调度咨询（`outputs/chatgpt_consults/20260902-0731__ask_workbuddy_cc_deploy.md`）：
> **不做 8 脑自由竞争，做「ChatGPT 总调度 + 能力注册表 + WorkBuddy 执行 + 少量专家节点」。**

## ⚠️ 最高层不变量（2026-09-03 ChatGPT 裁决，不得违反）

> **No User Goal, No Production Run.**
>
> 生产驱动输入**只能来自老板（用户）的真实目标**。职责铁律：
> - 老板 = 决定「做什么」
> - ChatGPT = 理解/澄清/拆解/调度「怎么做」
> - 各脑 = 完成子任务
> - WorkBuddy = 执行**已被老板批准**的具体动作（**绝不自行创造生产目标，绝不替老板选项目**）
>
> 没有老板确认的目标时，系统处于 `WAITING_FOR_GOAL`，只允许 **NON_PRODUCTION** 活动：
> health check / brain 巡检 / 能力画像 EMA 收敛 / doctor / 测试既有代码 / 修复已明确批准的基础设施 issue。
> **WorkBuddy 不得以「演示/自造任务」替代真实需求、假装在推进项目。**

下文「快速开始」里的 `python -m multi_brain.main ...` 一律是 **NON_PRODUCTION** 的 pipeline 验证示例
（可证明技术闭环能跑，**不计入任何真实项目进度 / 业务成功率 / 生产 artifact**）。


## 角色

```
        用户（老板，最终决策）
          │
          ▼
   ChatGPT（总调度：拆任务 / 选脑 / 定验收 / 决定 fallback）
          │
   ┌──────┼───────┬─────────┐
   ▼      ▼       ▼         ▼
 glm52  claude   qwen    （deepseek/豆包/元宝/kimi 待启用）
   │      │       │         │
   └──────┴───┬───┴─────────┘
              ▼
        WorkBuddy（手和脚：写文件/跑命令/改代码）
              │  硬护栏 > 现场事实 > 大脑计划
              ▼
        Windows 实机 + 沙盒执行
```

## 快速开始

```bash
cd D:\diedai

# 完整闭环：ChatGPT 拆任务 → 脑生成 → WorkBuddy 执行
python -m multi_brain.main --exec "写一个 Python 函数求列表中偶数平方和，大脑给代码，执行端运行验证"

# 纯规则（不启动浏览器，最快，只用 GLM）
python -m multi_brain.main --no-router "用 Python 写 is_prime，带 docstring 和三个 assert"

# 只要大脑回答，不执行
python -m multi_brain.main "解释一下什么是依赖注入"

# 联网检索任务（web 维度参与打分，网页脑优先）
python -m multi_brain.main --web "联网查今天的 AI 新闻，两个脑独立检索，一个脑汇总"
```

现役脑（`data/brains.json` enabled，9 个）：**glm52**（API）、
**chatgpt / qwen / deepseek / kimi / doubao / yuanbao**（网页）、
claude（网页，卡 Cloudflare 验证页，熔断中）、workbuddy（执行端）。
chatglm 未启用（首页能开但一交互就卡 CF 滑块，需人工过一次验证）。

用项目 Python（有 playwright）跑：`C:/Users/2013/AppData/Local/Python/pythoncore-3.14-64/python.exe`

## 数据流

```
任务 → ChatGPT Task Router（严格 JSON 契约，brain_id 白名单校验）
     → 不合格/不可用 → 本地规则兜底（rule_fallback_plan）
     → 逐个子任务：优先尊重计划指定的脑；前序脑的回答自动带给后续脑（链式上下文）
     → 每个回答过机检验收（acceptance 里引号字面值必须出现，不达标视同失败）
     → 失败/不达标按规则评分 fallback 到下一个脑（排除已试过的）
     → needs_execution / workbuddy 子任务 → WorkBuddy 沙盒执行（从全部历史答案找代码）
     → 执行输出再过验收；质量分/成功率/延迟 EMA 回写 data/brains.json
     → 每步留痕 data/runs.jsonl
```

## 机检验收（acceptance）

ChatGPT 给每个子任务写 `acceptance` 文本。约定：**引号包裹的字面值是硬指标**，
例如「输出包含 "PASS"」→ 脑回答或执行输出里必须真出现 `PASS`。
没有引号 → 没有可机检项，自动放行（不阻断）。不达标 = 失败，触发换脑。
质量分因此是真实的：拿到答案且验收过 → 1.0，答案不达标 → 0.0，
传输层失败 → 不记质量分（只记成功率），EMA(alpha=0.2) 写入画像的 `quality` 字段，
并参与规则评分（`rule_score` 里 quality×20）。

## 可靠性双机制 + 登录态巡检（2026-09-02 ChatGPT 拍板）

职责分开：**success_rate 影响「选谁」，熔断决定「现在还能不能选」**。

- `rule_score` 含 `success_rate×30`（EMA 近期加权，慢性降权）
- **CircuitBreaker**（`dispatcher.py`，内存 only，绝不写 brains.json）：
  3 连败 → OPEN 5min；HALF_OPEN 试探失败 → 冷却翻倍（10/20/40/60min 上限）；
  成功一次 → 立即复位。`pick_brain` 跳过 OPEN 中的脑（即使 ChatGPT prefer 也不尊重，防每轮白烧 30s）。
- **登录态日检** `health_check.py`：复用 VERIFY_URLS 只读巡检 8 站，写
  `data/runtime/brain_health.json`（运行态文件，已 gitignore）；
  `run()` 启动时按 `UNHEALTHY_COOLDOWN` 把不可用的脑联动熔断
  （`last_success` 防旧巡检覆盖新成功）。已注册 WorkBuddy 每日 09:00 自动化跑巡检 + 告警。
- 运行链路对比：以前「claude 登录失效 → 每轮白烧 30s → fallback」，
  现在「日检发现不可用 → 熔断 → 调度根本不选它」。

**巡检三态**（2026-09-03 修正：此前是两态，存在假绿）：

| 状态 | 含义 | 恢复动作 | 进熔断 |
|---|---|---|---|
| `AUTH_OK` | 可用 | — | 否 |
| `AUTH_EXPIRED` | 凭证失效（看到登录按钮 / URL 带 login） | 重导 cookie | 是 |
| `AUTH_CHALLENGE` | 卡 Cloudflare / 滑块验证页 | **人工过验证**（重导 cookie 无效） | 是 |
| `UNKNOWN` | 没查到（如浏览器没起来） | — | **否**（没查到 ≠ 不可用） |

判据顺序必须是「**先查验证页，再查登录标志**」——CF 挑战页既没有登录按钮、URL 也不带 login，
反了就会被算成健康。此前正是因此报"8 站全部健康"，调度每轮挑中 claude 白烧一整轮
（详见 `state/ISSUES.md`「巡检 CF 假绿」）。

> ⚠️ **已知盲区**：巡检是"访问首页 + 看标题/登录标志"的**轻量探测**，
> 探不到"首页能开、一交互就触发 CF"的情况（chatglm 实测：巡检 `AUTH_OK`，
> 真实发消息卡滑块）。撞到时由调度层熔断兜底，根治方案已问 ChatGPT。

### 入口地址优先级（改 url 前必读）

`pool.ensure_page` 的取址顺序是 **`remembered_session` > `adapter.url`**
（`pool.py:693` 先 `goto(resume)`，只有失败才落到 `714` 的 `goto(adapter.url)`）。

所以**光改 yaml 的 `url` 可能一点用都没有**：`state/session_urls.json`
（gitignore，跨进程保留）里残留的历史会话深链会把它整个盖掉。
2026-09-03 实测踩过：claude/chatglm 6 处入口全改成根首页绕 CF，结果 yaml 里的 url
一次都没被执行，chatglm 照旧走那条必弹滑块的 `main/alltoolsdetail?...`。

CF 高危站点用 `session_reuse: false` 关掉深链复用（`Adapter.session_reuse`，默认 True）。
**读写两侧都必须挡**——只清 `session_urls.json` 只能顶一轮，下次成功回复后
`remember_session` 又把深链写回来。代价是每轮开新会话、无跨轮上下文。

## 文件

| 文件 | 职责 |
| --- | --- |
| `tasks.py` | Task / SubTask / DispatchPlan + ChatGPT 输出契约与校验 |
| `result.py` | BrainResult 统一返回 |
| `dispatcher.py` | 规则评分 + ChatGPT 路由 + 兜底 |
| `registry.py` | 从 brains.json 实例化脑 |
| `brains/base.py` | Brain 接口 + BrainState |
| `brains/glm_cli.py` | GLM 脑（直连智谱端点，读 ~/.claude 配置） |
| `brains/web_brain.py` | 网页脑（复用 diedai 编排器，懒启动共享浏览器池） |
| `execution/guards.py` | 硬护栏（Decision: EXECUTE/BLOCK/ASK/REPLAN） |
| `execution/workbuddy.py` | 沙盒执行器（run_python / run_shell） |
| `data/brains.json` | 能力画像（五维 + 并发 + 延迟 + 成功率 + 样本数） |
| `data/runs.jsonl` | 每次运行留痕 |

## 加一个新脑

1. 网页脑：确认 `config/adapters/<site>.yaml` 存在且 enabled → 在 `data/brains.json` 加一条 `kind:"web"` 即可，调度代码零改动。
2. API 脑：在 `brains/` 下写个继承 `Brain` 的类，注册进 `registry.build_registry`。

## 已验证（2026-09-02）

- ✅ ChatGPT 总调度拆任务（T1 给 glm52 / T2 给 workbuddy）
- ✅ GLM 生成代码 → WorkBuddy 沙盒执行 → 输出正确（56）
- ✅ **失败自动换脑**：`tests/test_dispatch.py` 22/22 通过，含
  「高分失败脑 → 自动换低分成功脑」「失败脑只调 1 次不死磕」「真实 GLM 接住 fallback」
- ✅ **验收驱动换脑**：答案缺 acceptance 引号字面值 → 视同失败自动换下一个脑
  （t9/t10 用例）；质量分 EMA 写回画像并参与评分
- ✅ **熔断 + 巡检联动**（t11/t12 + 实测）：3 连败 OPEN / 不可用状态立即 OPEN /
  成功复位 / 冷却翻倍；巡检判 claude 不可用后 prefer=claude 被跳过改选 qwen
- ✅ **真实联网调度**（--web，134.9s）：ChatGPT 路由 T1 deepseek 独立检索 ✓（21s 首秀）
  / T2 kimi（gate 超时 → fallback chatgpt ✓）/ T3 chatgpt 核验汇总 ✓；
  链式上下文让 T3 拿到双份检索结果做去重
- ✅ 能力画像 EMA 回写

## 已验证（2026-09-03）

- ✅ **巡检三态修复**（真实巡检，非单测）：claude 从"误报健康"改为正确判
  `AUTH_CHALLENGE`（`reason=标题命中 CF: Just a moment...`），
  结果 `AUTH_OK 7 / AUTH_CHALLENGE 1 / AUTH_EXPIRED 0`，退出码 1 告警
- ✅ **启动超时修复**：`launch_persistent_context` 180s 超时 → **71.5s** 正常启动，
  8 站全部拿到真实判定
- ✅ **doubao / yuanbao 启用**：trio e2e 全链路通过（doubao send-ack
  `mode=message_id ids=10`（有 message-id 能力）；yuanbao `mode=fallback ids=0`（无））
- ✅ **入口地址优先级踩坑修复**：绕 CF 的 6 处入口改成根首页后实测**完全没生效**，
  被 `session_urls.json` 的残留深链盖掉。新增 `session_reuse` 开关，
  claude/chatglm 置 false 并读写双侧拦截（详见上文「入口地址优先级」）
- ✅ 测试集 **72/72** 全绿（t11b 交互级 CF 一次即 OPEN 30min；t12 巡检三态联动 7 项；
  t13 会话复用开关读写双侧 6 项；t14 真实 yaml 断言 claude/chatglm = 根首页+关复用 4 项；
  t15 effective_config 揪出"深链盖掉 adapter.url"；t16 深链隔离区；t17 黑板单测 9 项；
  t18 黑板注入后续子任务 prompt 集成 5 项）
- ✅ **交互级 CF 熔断**（Q3 主方案落地）：首页能开、但 send 被 Turnstile 拦 → 一次即 OPEN 30min，
  `dispatcher.record_interaction_cf` + `main.run` 检测（`cloudflare`/`turnstile`/`captcha` 态 /
  `BrainState.CAPTCHA`），权重高于轻量巡检（修正"巡检证明能用"的假绿）
- ✅ **跨脑共享黑板（Blackboard MVP，Q4 #2 落地）**：`multi_brain/blackboard.py` 四类字段
  （facts/decisions/artifacts/open_questions）启发式 ingest；`main.run` 每轮子任务成功后灌入，
  后续子任务 prompt 注入 `summary()`，取代原来的"链式上下文截断 2000 字符"

## 已验证（2026-09-03 续 · ChatGPT 落地前审计第一批）

> 把「整体资料」发给 ChatGPT 做落地前漏洞审计（归档 `outputs/chatgpt_consults/20260903-0800__ask_20260903_land.md`），
> 按审计 Top5 + 安全项落地第一批可立即修的项。测试 **72 → 95/95** 全绿。

- ✅ **P0-1 执行端隔离加固（最大安全缺口）**：`execution/workbuddy.py` 重写——
  ① 每子任务独立 workspace（`sandbox/<task_id>/`）② 子进程只继承**白名单**环境变量
  （不继承完整 os.environ，防代理/令牌泄露）③ 输出上限 500K 字符 ④ 文件名含 `../` 逃逸被拦
  （`_within` 目录 containment）⑤ 执行元数据（命令/退出码/耗时/产物）落 `ExecutionResult`
- ✅ **P1-7 日志凭证红线**：新 `multi_brain/util.py` 的 `redact()` 打码
  `cookie/session/api_key/token/Bearer/...` 等敏感键值；`log_run` 写盘前对 trace 的
  error/output/reason/answer_head 与 goal 统一脱敏
- ✅ **P1-3 全链路追踪 ID**：`run()` 生成 `run_id`，每个脑尝试带 `attempt` 序号，
  全部写进 trace 与 `runs.jsonl`，"哪一轮哪个脑第几次尝试"可回溯
- ✅ **P1-1 熔断不可用态冷启动恢复**：`dispatcher.persist_unavailable/restore_unavailable`
  只持久化 auth/challenge/CF 档（1800s）、不持久化瞬态 3 连败；进程崩溃重启后仍在冷却期内的脑
  直接 OPEN，避免首轮撞墙（`main.run` 启动恢复 + 关机落盘）
- ✅ **P2-2 低样本探索加分**：`rule_score` 加 `0.1/√(samples+1)`，防「早期成功→越选越集中」的画像自我强化
- ✅ **修复 latent bug**：`main.run` 调用 `record_interaction_cf` 却从未 import → 真实交互级 CF 命中会
  `NameError`；补 import（该分支此前测试未覆盖，已补 t11b/t19/t22）

## 已验证（2026-09-03 续 · ChatGPT 落地前审计第二批）

> 承接第一批，继续落地审计 punch-list 的 P0/P1 安全与正确性项。测试 **95 → 115/115** 全绿（t23–t27）。

- ✅ **P1-6 JSON 原子写**：新增 `util.atomic_write_json`（temp+fsync+os.replace）；
  `main.update_capability`（brains.json）与 `dispatcher.persist_unavailable`（circuits.json）统一走它，
  写到一半被强杀不再留半截 JSON 拖垮下次解析
- ✅ **P1-4 失败原因结构化**：`result.FailureReason{cause,is_retryable,is_auth}` + `classify_failure()`，
  把散落的 `error` 字符串（"cloudflare"/"登录过期"/"超时"/"硬护栏"）归一成枚举，供熔断/告警/自愈决策；
  脑尝试失败时写入 trace 的 `failure_reason` 字段
- ✅ **P0-4 / P1-5 run 终态枚举**：`result.RunStatus{SUCCESS,BLOCKED,EXECUTED_UNKNOWN,NEEDS_HUMAN,...}` +
  `classify_run()`，取代裸 bool；`main.run` 把终态写进 `runs.jsonl` 的 `run_status`（全失败→NEEDS_HUMAN、
  命中硬护栏→BLOCKED、执行超时→EXECUTED_UNKNOWN），不再静默返回空
- ✅ **P0-3 执行超时 EXECUTED_UNKNOWN**：`ExecutionResult.ambiguous` 标记；`workbuddy` 超时杀进程后
  不再当"干净失败"去重试副作用，终态归 EXECUTED_UNKNOWN（副作用是否发生不确定）

## 测试

```bash
python multi_brain/tests/test_dispatch.py            # 全部（含 1 个真实 GLM 集成用例）
python multi_brain/tests/test_dispatch.py --offline  # 跳过真实 API
```

## 已修 bug（2026-09-02）

- **fallback 会挑回同一个失败脑**：`pick_brain` 不排除已试过的脑，失败后重新评分
  可能把刚挂的脑再挑回来，循环随即退出、其他候选轮不到。修法：`pick_brain` 加
  `exclude` 参数，fallback 时传入 `tried` 集合。回归测试：「失败脑只被调 1 次」。

## 已修 bug（2026-09-03）

- **巡检 CF 假绿（比不巡检更危险）**：原判据只有"登录按钮可见 or URL 带 login"，
  而 Cloudflare 挑战页两者都不满足 → 被判 `AUTH_OK`。实测 claude 的 title 是
  `"Just a moment..."`（就是 CF 页）却报"8 站全部健康"，导致调度每轮挑中它、
  跑完一整轮才撞 LoginExpired 白烧。修法：复用 `browser/guard.detect_cloudflare`，
  判据顺序改成「先查验证页、再查登录标志」，两态改三态，两类不可用都进熔断。
- **persistent profile 崩溃恢复拖垮启动**：profile 涨到 1.1GB 且残留 `recovery.jsonlz4`
  时，Firefox 每次启动都去恢复崩溃前的全部标签页（含卡在 CF 页的 chatglm），
  握手 180s 完不成 → 巡检 8 站全 UNKNOWN，整轮 361s。
  排查关键：用临时 profile 冷启动只要 0.8s → 锁定是 profile 而非资源问题
  （当时内存 89.4% 差点误判）。修法：启动加 `firefox_user_prefs` 关掉会话恢复
  ——登录态在 cookies.sqlite，与"恢复标签页"无关，不受影响。

## 下一步（按 ChatGPT 建议排）

1. ~~失败 fallback 演练~~ ✅ 已测
2. 把 claude_web / qwen_web 纳入实际调度（本次真实 run 演练中）
3. ~~验收标准驱动~~ ✅ acceptance 引号字面值机检，不达标视同失败换脑
4. ~~质量分接真实验收~~ ✅ quality EMA 写回 + 参与 rule_score（×20）
5. 待启用 deepseek/豆包/元宝/kimi 适配器；验收标准从字面值升级到「跑测试看 exit code」
