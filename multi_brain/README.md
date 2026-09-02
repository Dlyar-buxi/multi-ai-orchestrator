# multi_brain — 多大脑调度系统 MVP

> 架构来自 2026-09-02 ChatGPT 总调度咨询（`outputs/chatgpt_consults/20260902-0731__ask_workbuddy_cc_deploy.md`）：
> **不做 8 脑自由竞争，做「ChatGPT 总调度 + 能力注册表 + WorkBuddy 执行 + 少量专家节点」。**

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

现役脑（`data/brains.json` enabled）：**glm52**（API）、**chatgpt / qwen / deepseek / kimi**（网页）、
claude（网页，cookie 过期熔断中）、workbuddy（执行端）。doubao/yuanbao/chatglm 已验证登录态，按需启用。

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
  `AUTH_EXPIRED`（登录过期）→ 直接 OPEN 30min；成功一次 → 立即复位。
  `pick_brain` 跳过 OPEN 中的脑（即使 ChatGPT prefer 也不尊重，防每轮白烧 30s）。
- **登录态日检** `health_check.py`：复用 VERIFY_URLS 只读巡检 8 站，写
  `data/runtime/brain_health.json`（运行态文件，已 gitignore）；
  `run()` 启动时把 AUTH_EXPIRED 的脑联动熔断（`last_success` 防旧巡检覆盖新成功）。
  已注册 WorkBuddy 每日 09:00 自动化跑巡检 + 告警。
- 运行链路对比：以前「claude 登录失效 → 每轮白烧 30s → fallback」，
  现在「日检发现 AUTH_EXPIRED → 熔断 → 调度根本不选它」。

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
- ✅ **熔断 + 巡检联动**（t11 + 实测）：3 连败 OPEN / AUTH_EXPIRED 立即 OPEN /
  成功复位 / 冷却翻倍；巡检判 claude AUTH_EXPIRED 后 prefer=claude 被跳过改选 qwen
- ✅ **真实联网调度**（--web，134.9s）：ChatGPT 路由 T1 deepseek 独立检索 ✓（21s 首秀）
  / T2 kimi（gate 超时 → fallback chatgpt ✓）/ T3 chatgpt 核验汇总 ✓；
  链式上下文让 T3 拿到双份检索结果做去重
- ✅ 能力画像 EMA 回写

## 测试

```bash
python multi_brain/tests/test_dispatch.py            # 全部（含 1 个真实 GLM 集成用例）
python multi_brain/tests/test_dispatch.py --offline  # 跳过真实 API
```

## 已修 bug（2026-09-02）

- **fallback 会挑回同一个失败脑**：`pick_brain` 不排除已试过的脑，失败后重新评分
  可能把刚挂的脑再挑回来，循环随即退出、其他候选轮不到。修法：`pick_brain` 加
  `exclude` 参数，fallback 时传入 `tried` 集合。回归测试：「失败脑只被调 1 次」。

## 下一步（按 ChatGPT 建议排）

1. ~~失败 fallback 演练~~ ✅ 已测
2. 把 claude_web / qwen_web 纳入实际调度（本次真实 run 演练中）
3. ~~验收标准驱动~~ ✅ acceptance 引号字面值机检，不达标视同失败换脑
4. ~~质量分接真实验收~~ ✅ quality EMA 写回 + 参与 rule_score（×20）
5. 待启用 deepseek/豆包/元宝/kimi 适配器；验收标准从字面值升级到「跑测试看 exit code」
