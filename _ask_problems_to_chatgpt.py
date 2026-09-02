"""把项目构架 + 遇到的问题清单 写入一条长 prompt，传给 cli.py ask chatgpt 发出。
长文本含换行符，用 PowerShell 命令行传会严重转义/截断；改成先写临时 txt 再脚本化调用。
"""
import asyncio, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PROMPT_TXT = r"d:\diedai\state\prompt_to_chatgpt.txt"


def build_prompt() -> str:
    return r"""你好 ChatGPT，我正在用 Playwright Python + Firefox 双实例做一个「多模型网页版自动协同框架」，
让 8 个网页版大模型（你、Claude、Kimi、豆包、千问、DeepSeek、元宝、智谱清言）
能同时参与一个真实项目的讨论协作、五阶段流水线（Kickoff→Decompose→Produce→Review→Revise）。
现在遇到了一堆工程问题，我把整个项目的文件构架、8 个站点适配器 YAML、BrowserPool/Driver 关键类结构、
和遇到的具体问题（附已做修复+不足）全部列出来，麻烦你逐类点评一下：
我现在的做法哪些是对的、哪些是在绕弯路、每项给一个「最佳实践做法 + 关键 Playwright API /
YAML 字段 / 代码改动点」，越具体越好（尤其是你自己的 chatgpt.com 最懂该怎么稳定命中输入框、
怎么判定回复结束、怎么过 Cloudflare）。

【本轮已自行修复的部分 —— 这些请跳过，不要重复建议，重点看下面未解决的】
1. 回复检测已废弃 count 基线，改为「指纹锚点 + 流式 hint」双判据：发送前记录末块文本指纹，
   轮询中只要末块文本 != 指纹即视为新回复，连续 stability_ms 不变即完成；配了 streaming_hints
   的站点优先走流式判据（生成中→生成结束→再走文本稳定）。实测 chatgpt 19.9s / claude 均通过。
   count 基线失效根因已确认：SPA hydration 会重挂载 DOM，count 先虚高后回落，新块永远追不上 baseline。
2. 取锚点改为「等页面渲染稳定后再取」（连续 2 次采样一致，最多 12s）——否则 hydration 刷出的
   历史消息会被误判成新回复。
3. claude.ai 抽取选择器确认：div[data-cds='Prose'] 只存在于 assistant 行（human 行子树是
   UserMessage / user-message / MessageActions），抽到的正文是干净的；用整行 transcript-row 会混入
   sr-only 前缀 "Claude responded:"、正文重复一遍、以及 U+E000~U+F8FF 私有区图标字符。
4. 文本清洗加了：剥离 sr-only 前缀（不是整块丢弃，否则会误杀合法回复）+ 剔除私有区图标字符。

=============================================================================
一、项目文件构架（核心文件列表）
=============================================================================
根目录 d:\diedai\
├ cli.py                 # 命令行入口：login / doctor / ask / broadcast / debate / pipeline / project / probe / newrepo
├ chat.py                # Rich 交互式聊天台（用户日常入口）
├ requirements.txt       # playwright>=1.45  PyYAML  requests  rich
├ .gitignore             # 红线：全部 profile/、state/、logs/、cookie*.json、import_*.py、_tmp_*.py、*_key.txt
├ import_cookies_batch.py # Cookie-Editor JSON 批量转 Playwright add_cookies 注入到 profile（含 sameSite/expires 兼容）
│
├ browser/
│  ├ pool.py             # BrowserPool 类：双 Firefox 实例（private/normal）持久化 context、分组路由、自适应视口、
│  │                    #  ensure_page(已开>记忆会话URL>首页)、remember_session、forget_sessions、
│  │                    #  revive_group(name)=崩溃复活重建（driver 捕获 TargetClosed 后调用）
│  └ driver.py           # WebAgentDriver 类：ask(prompt) 通用流程 = locate_input → ensure_mode → 
│                       #  insert_text + send_confirm_3retry → wait_reply(stability_ms) → extract
│
├ agents/
│  └ registry.py         # Adapter 类(name/group/url/url_match/input_selectors/send_selectors/send_key/
│                       # assistant_selectors/mode_trigger/mode_text/login_hints)，从 config/adapters/*.yaml 动态加载
│
├ config/
│  ├ settings.yaml       # 全局：engine=firefox；groups.private.profile=ff_profile_private_v2 
│  │                    #  proxy=socks5://127.0.0.1:1080 user_agent=Firefox/140；groups.normal无代理
│  │                    #  nav_timeout=45 reply_timeout=300 stability_ms=2500 session_reuse=true 复用上限10000
│  │                    #  pipeline.max_rounds=3 converge_under=2 concurrency=group(组内串行组间并行)
│  │                    #  coordinator=智谱 glm-4-flash 云端；ollama=qwen2.5:7b；git.sync paths=[outputs/]
│  └ adapters/（8 站 yaml：chatgpt/chatglm/claude/deepseek/doubao/kimi/qwen/yuanbao）
│     chatgpt.yaml 关键字段：group=private url=chatgpt.com
│        input_selectors（Firefox 优先，降序尝试，命中可见元素即止）：
│          1. "#mobile-composer-prompt"   2. ".wm-composer-textarea"  
│          3. "textarea[data-testid='prompt-textarea']"  4. "#prompt-textarea"
│          5. "div[contenteditable='true']#prompt-textarea" (Chromium 时代桌面版兜底)
│          6. "div.ProseMirror[contenteditable='true']"
│        assistant_selectors："[data-message-author-role='assistant'] .markdown" 兜底 assistant role 整块
│     chatglm.yaml：url=https://chatglm.cn/（根首页；旧 alltoolsdetail 深链总弹 CF 验证已废弃，2026-09-03 再上提到根首页避开 Turnstile）；
│        input_selectors: textarea.scroll-display-none 兜底 textarea；assistant=.markdown-body
│     其余 6 个结构同上：输入框候选列表 + 发送按钮/回车 + 助手选择器 + 可选 mode 切换
│
├ core/
│  ├ pipeline.py         # PipelineEngine 五阶段：kickoff 统一框架 → decompose 拆 subtasks →
│  │                    #  produce 桶级并发(组间 asyncio.gather)分派 4 段 → review 交叉评审 merge issues →
│  │                    #  revise v+1 重写收敛判定 converge_under=2 max_rounds=3
│  ├ orchestrator.py     # 顶层：pool.start/stop、registry 加载、ask_one/broadcast/debate/pipeline 汇总
│  ├ project.py          # 持久化多轮项目会话（projects/<name>/）
│  ├ aggregator.py       # 多模型回复合并为统一 Markdown
│  └ models.py           # dataclass：ModelReply / Issue / Task
│
├ outputs/               # 流水线产物目录：pipeline_YYYYmmdd_HHMMSS/ 下 framework_v01.md、tasks.json、
│                       # round_01_deliverables/<agent>.md、round_01_reviews.md、round_01_issues.json、final.md
├ state/
│  ├ cookies_batch_payload.json（8 组共 112 条 Cookie-Editor JSON）
│  ├ session_urls.json   # driver 成功回复后 remember_session 写入 {agent: {url, uses}}
│  └ logs/session.jsonl  # 全量对话日志
│
└ 两个 Playwright Firefox 持久化 profile（gitignore 红线）：
   - ff_profile_normal    → 6 个国内站（chatglm/kimi/doubao/qwen/yuanbao/deepseek）
   - ff_profile_private_v2→ 2 个需代理站（chatgpt/claude），socks5://127.0.0.1:1080 + UA=Firefox/140

=============================================================================
二、八大具体问题（已做修复 + 不足），麻烦每项给最佳做法
=============================================================================
[问题 1] Firefox 实例在 new_page 时崩溃：TargetClosedError / delayedStartupPromise window null
  症状：launch_persistent_context 成功，但 context.new_page() 一调用就实例死，TargetClosed。
  已尝试：(a) 新建全新空白 profile v2（替换被反复 taskkill /F 和 Edge 时代污染的 v1）→ 立刻解决，
  8/8 站登录态粗检全过。(b) pool.py 加 revive_group(name)=关闭旧 context、重走 launch_persistent_context。
  不足：driver.ask() 外层还没把 TargetClosedError 抓起来 → revive_group → 整段 ask 重跑。
  请教：(a) 你觉得 Playwright Firefox 崩溃最佳的「崩溃-复活-重试」代码骨架应该怎么写？
  在 pool/driver/orchestrator 哪一层最合理？最多重试几次？
  (b) 除了换干净 profile 外，launch_persistent_context 还可以加哪些参数（firefox_user_prefs / args /
  ignore_default_args）能显著降低崩溃率？（尤其是代理环境下 127.0.0.1:1080 socks5 偶尔断的场景）

[问题 2] 同一站在 FirefoxUA vs ChromiumUA 下输入框 DOM 完全不同，命中黑洞
  症状：Edge(Chromium) 下 chatgpt 真实输入框是 div[contenteditable='true']#prompt-textarea（ProseMirror），
  页面上同名的 textarea[id=prompt-textarea] 是**隐藏 fallback**（类名 wcDTda_fallbackTextarea）。
  但 FirefoxUA 下又变成移动版形态，#mobile-composer-prompt 或 textarea[data-testid='prompt-textarea'] 才是可见框。
  已尝试：把所有候选按「Firefox 优先，Chromium 兜底」顺序塞 input_selectors，_locate() 循环轮询第一个 count>0 且 is_visible()。
  不足：新改版 / 新实验分支还是会出现「候选选到了可见元素但 fill 不进去」的情况。
  请教：(a) Playwright 下对于「候选选择器 + 可见 + 可写」三重判定，除了 count+is_visible 之外，
  还有什么能 100% 判定「这个框真的可以写入内容」的方法？（比如 element.isEditable / disabled / aria-readonly）
  (b) 针对你自己的 chatgpt.com 这个站，在最新 2026 版界面下，**最靠谱的输入框选择器组合（按优先级）**
  应该是什么？发送动作点哪个 button / 按 Enter 更稳？停止生成的 streaming hint 应该怎么写最准？
  (c) 回复抽取 assistant_selectors，最新 chatgpt.com 下最稳的组合是什么？
  （现在是 assistant role + markdown，有时候最后一块豆包/你是一个「再回复一个」占位空块——
  我已经写了倒序扫 14 块跳过空和噪声正则，但还是偶发抽到上一轮的。）

[问题 3] Claude tiptap 编辑器初始化慢，Enter 假发送 → 300s 假超时
  症状：第一次新会话时，聚焦输入框后 tiptap 还在初始化（PWA Service Worker / 懒加载 editor.js），
  Enter 发出后输入框里文字还在，300s 后超时，其实根本没提交（诊断脚本实测）。
  已尝试：driver._send 加了 3 次发送确认重试（每次 3.5s 窗口判定 = 输入框清空 / URL 跳转 /
  assistant 块增加，任一命中就算真发出）。
  请教：(a) Claude 这个站你能根据公开经验推测一下「tiptap 初始化完成」的信号是什么吗？
  （比如等某 .ProseMirror 类出现 + document.activeElement==editor + 可输入后再 Enter）
  (b) Playwright 侧判断「内容已成功提交」的最可靠信号组合，除了输入框清空/URL跳/块增加，
  你还有哪些更普适的建议？（比如 websocket frame 计数？xhr/fetch 拦截统计请求数变化？
  或 button[aria-label=Stop generating] 出现这种流式信号？）

[问题 4] Cloudflare + cf_clearance 对抗
  症状：chatgpt / claude 偶尔跳 Cloudflare Turnstile 挑战（尤其是换 profile / 改 UA 后）。
  已尝试：(a) 加 add_init_script 隐藏 navigator.webdriver。(b) 把 cf_clearance 从 Chrome Cookie-Editor 导出后
  直接 add_cookies 注入到 Playwright Firefox 配合伪装 UA（Mozilla/5.0 rv:140 Firefox/140）
  —— 8/8 站登录态粗检全过，说明 cf 是放行的。(c) 用 socks5 本地代理固定出口 IP。
  请教：(a) Playwright Firefox 过 Cloudflare 的最佳实践完整 checklist 你会怎么列？
  （launch 参数 / persistent_context args / userAgent / 指纹插件 / proxy / cookie 顺序）
  (b) 如果真的碰到 Turnstile 滑块，自动化最佳策略是什么？
  是加一个「打开人工介入窗口」（非 headless 窗口给用户手滑）还是有其它可自动化过的方式？
  （用户电脑是 Win11 + 15.5 英寸笔记本，headless=false，允许出现人操作窗口）

[问题 5] private 组代理 socks5://127.0.0.1:1080 偶发断导致整组（你+Claude）启动全失败
  症状：之前 pool.start 用 for 循环裸 _launch_group，private 代理断抛异常后 start 整体报错，
  normal 组也起不来。
  已尝试：pool.start 加了组级 try/except，单组失败跳过打印警告，至少一组成功就继续。
  请教：(a) 我还想加一个「代理健康预检查」，在 launch private 前先 TCP ping 127.0.0.1:1080，
  不通直接标记 private 组 SKIP，不走 launch 避免 30s 握手超时浪费时间。这个你觉得对吗？
  Python 里用什么方式测 socks5 socket 在线最快最准？
  (b) 如果代理中途断（已经 launch 好了，正在 ask 时代理断了），此时页面 goto 会报
  Playwright 的 Proxy Error，这层应该在哪个 catch 里触发 revive_group（同时提醒用户检查代理）？

[问题 6] probe 诊断 8 站并发误报（asyncio.gather 同一 BrowserContext 抢 DOM）
  症状：cli.py cmd_probe 原来 8 站一起 asyncio.gather(probe_one(n))，normal 组的 6 个站
  共用同一个 BrowserContext，导致 4 个站误报（deepseek 单发正常，但并发时抢输入框）。
  已尝试：定位到根因，但代码还没改成串行。
  请教：(a) 我的 pipeline.py produce 阶段是「桶级并发 = 按 group gather，组内串行」，
  这样是否正确？一个 BrowserContext 里同时跑多个 page/tab 并发发消息到不同站点（不是同一个站点），
  实际 Playwright 是否支持、会不会互相干扰（焦点/事件循环层面）？
  (b) probe 改成串行 for-await probe_one，你会建议保留 group 间并行吗（即 2 组 gather，组内串行）？
  这样 6+2 总体速度最快，又不会同 context 内抢资源。

[问题 7] 回复结束判定：stability_ms 连续无变化 = 生成完，容易在「长文本生成中途思考停顿」时提前截断
  症状：driver._wait_reply 文本相等 stable_deadline=2.5s 就算完，有时候模型长文中间停了 3s 后又继续写，
  抽到一半内容。
  已尝试：stability_ms=2500；poll=800；倒序跳过空/噪声。
  请教：(a) Playwright 流式生成结束判定最稳健的业界组合是什么？我想到的几个信号：
  1. 文本 stability；2. Stop 按钮消失 + Send 按钮再次出现（发送→停止→发送状态机）；
  3. URL 中带新会话 uuid 跳转后 5s 无变化；4. assistant 选择器最后一块出现之后 N 秒无新块。
  你推荐什么权重组合？
  (b) 对于像你这样的「生成完之后还可能继续补一段 follow-up clarification」的站点，
  有没有信号能区分「模型真的结束输出」和「短暂思考空白」？

[问题 8] 会话复用记忆 + 10000 次上限，到上限后无缝切新会话，如何判断新旧会话的边界？
  症状：session_urls.json uses 达到上限 uses_limit 后返回 None → ensure_page 走 url=首页新会话。
  但旧 tab 已经有 old 会话页（about:blank 之外），会被复用导致还在旧会话里发。
  已尝试：ensure_page 逻辑：先找已开匹配 url_match → 如果找到且非 about:blank 直接返回；
  否则走 remembered_session 或首页。uses 超限时我只删了 session_urls 记忆，但没把已有 tab 关掉。
  请教：(a) 正确的「切换新会话边界」逻辑该怎么写？我想到三种：
  ① uses 超限：先 close 旧匹配 tab 再开新 tab goto 首页；
  ② uses 超限：保持旧 tab 不关，但在新 tab 里开首页（开多个 tab）；
  ③ uses 超限：直接在原 tab 里 page.goto(adapter.url)（相当于同一个 tab 开新会话，少开 tab 省内存）
  你推荐哪种？（考虑：内存 / 上下文污染风险 / 发送时序复杂度）
  (b) 记住 session URL 恢复后 baseline 计数不对（页面还在异步渲染历史消息），
  我现在是 goto(resume) 后 sleep(2.5s)，有没有更可靠的「历史消息已渲染完毕」的信号？

=============================================================================
三、当前真实项目任务（背景）
=============================================================================
我们正在做一个「吉他识谱 App」：用户可以导入音频文件 / 听手机实时麦克风声音 → App 输出吉他谱，
包含：五线谱、六线谱（TAB）、和弦名、扫弦节奏。五阶段 pipeline 第一轮：
Kickoff ✅ / Decompose ✅（29 子任务 + framework_v01.md）/ Produce 8/8 模型交付物因 Firefox 崩溃全缺失 / 
Review + Revise 仅靠 1 个模型收敛。现在把你以上问题的回答反馈给我们工程端，
我们立刻修完后重跑整个 Produce 阶段（8 模型），争取 8/8 deliverables 完整产出。

请按以上 8 个问题的编号顺序，用「✅ 你现在做法里对的部分」「⚠️ 弯路/坑」「💡 最佳实践 + 具体代码片段」
三段式结构逐一回答；最后再给 3 条「今天就能立刻见效」的紧急优先级建议（明天早上要交付原型）。
多谢！"""


async def main():
    prompt = build_prompt()
    with open(PROMPT_TXT, "w", encoding="utf-8") as f:
        f.write(prompt)
    print(f"[prompt_to_chatgpt] 字数: {len(prompt)} 字节，已写入 {PROMPT_TXT}")
    # 调用 cli.ask chatgpt
    from cli import load_settings, build_orchestrator, show_replies
    s = load_settings()
    orch = build_orchestrator(s)
    await orch.pool.start()
    try:
        r = await orch.ask_one("chatgpt", prompt)
        show_replies({"chatgpt": r})
        # 保留原文到 outputs/（Rich Panel 在窄终端会把长回复折成难读的格式，丢失原貌）
        if r.ok:
            import time as _t
            out = os.path.join(os.path.dirname(__file__), "outputs",
                               f"chatgpt_review_{_t.strftime('%Y%m%d_%H%M%S')}.md")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "w", encoding="utf-8") as f:
                f.write(f"# ChatGPT 对 8 个问题的回复（{_t.strftime('%Y-%m-%d %H:%M:%S')}）\n\n")
                f.write(f"> 调用耗时: {r.elapsed}s\n\n")
                f.write(r.text)
            print(f"\n[prompt_to_chatgpt] 原文已保存: {out}")
        else:
            print(f"\n[prompt_to_chatgpt] 调用失败: {r.error}")
    finally:
        await orch.pool.stop()


if __name__ == "__main__":
    asyncio.run(main())
