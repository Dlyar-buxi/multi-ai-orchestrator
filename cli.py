"""多模型网页版自动协同框架 - 命令行入口（Firefox 双实例版）

用法示例:
  python cli.py login                          # 首次：打开两个 Firefox 实例和全部站点，人工登录一次
  python cli.py doctor                         # 体检：双实例/各站点登录态/Ollama/Git
  python cli.py ask deepseek "你好"            # 单发给某个站点
  python cli.py broadcast "方案A和方案B哪个好"  # 广播给全部（或 --to deepseek,kimi）
  python cli.py debate "..." --proponent chatgpt --critic claude
  python cli.py pipeline "做一个XX项目" --to deepseek kimi chatglm   # 五阶段全自动协同（推荐）
  python cli.py project new/ask/iterate/status/pick                 # 多轮项目会话
  python cli.py newrepo 新项目名 --desc "描述" [--public] [--push]   # GitHub 新建仓库（默认 private）
  python chat.py                                                    # 浏览器聊天台（推荐日常入口）
"""
import argparse
import asyncio
import inspect
import os
import time

import yaml
from rich.console import Console
from rich.panel import Panel

from agents.registry import Registry
from browser.pool import BrowserPool
from core.models import Reply
from core.orchestrator import Orchestrator
from gitops.sync import GitSync

console = Console()
ROOT = os.path.dirname(os.path.abspath(__file__))


def load_settings() -> dict:
    with open(os.path.join(ROOT, "config", "settings.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def build_orchestrator(settings: dict) -> Orchestrator:
    return Orchestrator(
        BrowserPool(settings),
        Registry(os.path.join(ROOT, "config", "adapters")),
        settings,
    )


def save_output(name: str, content: str) -> str:
    out_dir = os.path.join(ROOT, "outputs")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{name}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def show_replies(replies: dict[str, Reply]):
    for name, r in replies.items():
        if r.ok:
            console.print(Panel(r.text, title=f"[green]{name}[/] ({r.elapsed}s)"))
        else:
            console.print(Panel(f"[red]{r.error}[/]", title=f"[red]{name} 失败[/]"))


# ---------------- 命令 ----------------

async def cmd_login(args):
    """首次使用：启动两个 Firefox 实例（隐私版/正常版），打开全部站点标签页，
    轮询检测各站点登录态，全部就绪后自动保存退出；也可等 --wait 超时。"""
    settings = load_settings()
    orch = build_orchestrator(settings)
    reg = orch.registry
    await orch.pool.start()

    for name in reg.names():
        adapter = reg.get(name)
        page = await orch.pool.ensure_page(adapter)
        print(f"  [{adapter.group}] {name:<9} -> {page.url}")

    console.print(Panel(
        "请在两个 Firefox 窗口中完成各站点登录\n"
        "  隐私版窗口: ChatGPT / Claude\n"
        "  正常版窗口: 豆包 / DeepSeek / Qwen / Kimi / 元宝\n"
        f"框架每 5 秒自动检测，全部就绪或 {args.wait}s 超时后自动保存",
        title="[cyan]人工登录[/]",
    ))

    def login_state() -> dict[str, bool]:
        """login_hints: URL 中出现这些片段 = 尚未登录"""
        out = {}
        for name in reg.names():
            a = reg.get(name)
            page = orch.pool.find_page(a)
            url = page.url if page else ""
            hints = a.__dict__.get("login_hints") or []
            out[name] = page is not None and not any(h in url for h in hints)
        return out

    elapsed = 0
    states = {}
    # 仅当所有站点都能通过 URL 自动判定且全部通过时才提前结束；
    # 存在无法判定的站点（如 chatgpt 登录前后 URL 不变）则等满 --wait
    detectable = [n for n in reg.names() if reg.get(n).__dict__.get("login_hints")]
    all_detectable = len(detectable) == len(reg.names())
    while elapsed < args.wait:
        await asyncio.sleep(5)
        elapsed += 5
        states = login_state()
        if all_detectable and all(states.values()):
            break
        pend = [n for n, ok in states.items() if not ok]
        if pend:
            console.print(f"  [{elapsed:>3}s] 待登录: {', '.join(pend)}")

    await orch.pool.stop()
    ok = [n for n, s in states.items() if s]
    pend = [n for n, s in states.items() if not s]
    console.print(f"[green]已保存登录态:[/] {', '.join(ok)}")
    if pend:
        console.print(f"[yellow]未确认（可随时重跑 login 继续补登）:[/] {', '.join(pend)}")


async def cmd_doctor(args):
    settings = load_settings()
    orch = build_orchestrator(settings)

    console.print("[bold]1. Ollama[/]", end=" ")
    console.print("[green]OK[/]" if orch.ollama.available()
                  else "[red]不可达[/]（任务分解/汇总将降级为拼接模式）")

    console.print(f"[bold]2. Firefox 双实例[/] (engine={orch.pool.engine})")
    try:
        await orch.pool.start()
        for group, ctx in orch.pool.contexts.items():
            console.print(f"   [green]{group} 实例已启动[/] 标签页 {len(ctx.pages)} 个")
        console.print("[bold]3. 站点归属[/]")
        reg = orch.registry
        for name in reg.names():
            a = reg.get(name)
            hit = orch.pool.find_page(a) is not None
            console.print(
                f"   [{'green' if hit else 'yellow'}] {name:<9} "
                f"实例={a.group:<8} {'已打开' if hit else '未打开(自动新建)'}"
            )
        await orch.pool.stop()
    except Exception as e:
        console.print(f"[red]启动失败: {e}[/]")
        console.print("请先运行: python -m playwright install firefox")

    git = GitSync(settings)
    console.print("[bold]4. Git[/]", end=" ")
    console.print("[green]仓库就绪[/]" if git.has_repo() else "[red]不是 git 仓库[/]")


async def cmd_ask(args):
    settings = load_settings()
    orch = build_orchestrator(settings)
    await orch.pool.start()
    try:
        prompt = args.prompt
        if getattr(args, "prompt_file", None):
            with open(args.prompt_file, encoding="utf-8") as f:
                prompt = f.read()
        if not prompt or not prompt.strip():
            raise SystemExit("ask 需要 prompt 或 --prompt-file")
        r = await orch.ask_one(args.name, prompt)
        show_replies({args.name: r})
    finally:
        await orch.pool.stop()


async def cmd_broadcast(args):
    settings = load_settings()
    orch = build_orchestrator(settings)
    await orch.pool.start()
    try:
        prompt = args.prompt
        if getattr(args, "prompt_file", None):
            with open(args.prompt_file, encoding="utf-8") as f:
                prompt = f.read()
        if not prompt or not prompt.strip():
            raise SystemExit("broadcast 需要 prompt 或 --prompt-file")
        replies = await orch.broadcast(prompt, args.to)
        if getattr(args, "raw", False):
            # 长回复（架构方案动辄上万字）在 90 字符宽的 Rich 面板里会被折成乱码，
            # 只打摘要，全文落盘。参见 ISSUES.md「Rich Panel 窄终端截断」。
            for n, r in replies.items():
                status = f"ok={r.ok} {len(r.text)}字符 {r.elapsed}s" if r.ok else f"失败: {r.error}"
                console.print(f"[bold]{n}[/] {status}")
        else:
            show_replies(replies)
        md = f"# 广播任务\n\n{prompt}\n\n"
        md += "\n\n".join(
            f"## {n}\n\n{r.text if r.ok else f'失败: {r.error}'}"
            for n, r in replies.items()
        )
        path = save_output(f"broadcast_{prompt[:12]}", md)
        console.print(f"已保存: {path}")
    finally:
        await orch.pool.stop()


async def cmd_debate(args):
    settings = load_settings()
    orch = build_orchestrator(settings)
    await orch.pool.start()
    try:
        final = await orch.debate(args.prompt, args.proponent, args.critic, args.rounds)
        console.print(Panel(final, title="[cyan]辩论结论[/]"))
        save_output(f"debate_{args.proponent}_vs_{args.critic}", final)
    finally:
        await orch.pool.stop()


async def cmd_pipeline(args):
    settings = load_settings()
    orch = build_orchestrator(settings)
    await orch.pool.start()

    # 带阶段回调显示进度
    from core.pipeline import STAGE_EMOJI
    def on_progress(stage, payload):
        short = payload.get("__short__", "")
        console.print(f"[dim][pipeline {STAGE_EMOJI.get(stage,'·')} {stage}][/] {short}")
    orch.settings.setdefault("pipeline", {})
    orch.settings["pipeline"]["progress_cb"] = staticmethod(on_progress).__func__
    # 临时落到 outputs 下的 run_id 子目录
    run_id = time.strftime("pipeline_%Y%m%d_%H%M%S")
    pdir = os.path.join(ROOT, "outputs", run_id)

    try:
        final = await orch.pipeline(args.task, args.to, project_dir=pdir)
        console.print(Panel(final, title="[cyan]流水线产出·五阶段协同[/]"))
        console.print(f"[dim]完整项目目录: {pdir}[/]")
    finally:
        await orch.pool.stop()
    GitSync(settings).run(f"pipeline 协同产出: {args.task[:50]} ({run_id})")


# ---------------- 项目会话（多轮迭代） ----------------

def _proj(args):
    from core.project import Project
    return Project.load(args.name)


async def cmd_project(args):
    from core.project import Project

    settings = load_settings()

    if args.action == "list":
        names = Project.list_all()
        console.print("\n".join(names) if names else "（暂无项目，用 project new 创建）")
        return

    if args.action == "new":
        p = Project.create(args.name, args.extra or "")
        console.print(f"[green]项目已创建[/]: projects/{p.name}/")
        console.print(f"需求: {args.extra}")
        return

    if args.action == "status":
        p = _proj(args)
        console.print("\n".join(p.status_lines()))
        return

    if args.action == "pick":
        p = _proj(args)
        r = p.pick(int(args.extra))
        console.print(f"[green]当前版本已切换[/] -> 第{r['n']}轮 [{r['agent']}] {r['file']}")
        return

    # ask / iterate：带项目上下文发给模型（4 段式：需求 + 统一框架 + 其他模型近况 + 本轮指示）
    p = _proj(args)
    orch = build_orchestrator(settings)
    await orch.pool.start()
    try:
        if args.action == "ask":
            prompt = p.build_prompt(args.instruction, multi_agent=[args.extra])
            r = await orch.ask_one(args.extra, prompt)
            show_replies({args.extra: r})
            if r.ok:
                rec = p.record(args.extra, args.instruction, r.text)
                console.print(f"[green]已记录[/]: 第{rec['n']}轮 (当前版本)")
                # 如果模型提了"对统一框架的建议", 记录到统一框架的建议区块
                self_snippet = r.text[:80]
                if "对统一框架的建议" in r.text:
                    fw_path = os.path.join(p.dir, "framework.md")
                    try:
                        old = open(fw_path, encoding="utf-8").read() if os.path.exists(fw_path) else ""
                    except OSError:
                        old = ""
                    with open(fw_path, "w", encoding="utf-8") as f:
                        f.write((old + ("\n\n" if old else "") +
                                 f"## 建议来源 {p.name} 第{rec['n']}轮 {args.extra}\n"
                                 + r.text.split("对统一框架的建议", 1)[1].lstrip("：: \n")))
                    console.print(f"[dim]→ 该模型的【对统一框架的建议】已合并到 framework.md[/]")
        else:  # iterate
            names = args.to or orch.registry.names()
            # 每个模型单独 build_prompt(带参与的其他模型名单)
            prompts = {n: p.build_prompt(args.instruction, multi_agent=names) for n in names}
            # 并发(组间并行 + 组内串行)，不再等用户关页面
            from browser.pool import BrowserPool
            # borrow pool 的分桶 + asyncio gather
            buckets: dict[str, list[str]] = {}
            for n in names:
                g = orch.registry.get(n).group
                buckets.setdefault(g, []).append(n)
            async def bucket_worker(group_name: str, group_names: list[str]):
                out = {}
                for n in group_names:
                    out[n] = await orch.ask_one(n, prompts[n])
                return group_name, out
            results = await asyncio.gather(*(bucket_worker(g, ns) for g, ns in buckets.items()))
            replies = {}
            for _, b in results:
                replies.update(b)
            show_replies(replies)
            for n_, r in replies.items():
                if r.ok:
                    rec = p.record(n_, args.instruction, r.text)
                    console.print(f"[green]{n_} 已记录[/]: 第{rec['n']}轮")
            console.print("用 [cyan]project pick <轮次号>[/] 选定权威版本，下轮迭代将基于它")
    finally:
        await orch.pool.stop()


# ---------------- 入口 ----------------

async def cmd_probe(args):
    """全站校准：逐站发送测试消息，输出 输入框命中selector/回复抽取/失败原因 诊断表"""
    from rich.table import Table
    from browser.driver import WebAgentDriver

    settings = load_settings()
    settings["browser"]["reply_timeout"] = 120  # 校准用短超时
    orch = build_orchestrator(settings)
    reg = orch.registry
    await orch.pool.start()
    names = args.to or reg.names()

    async def probe_one(name):
        a = reg.get(name)
        drv = WebAgentDriver(orch.pool, a, settings)
        r = {"name": name, "group": a.group, "input": "-", "reply": "-", "error": ""}
        try:
            page = await orch.pool.ensure_page(a)
            hints = a.__dict__.get("login_hints") or []
            if any(h in page.url for h in hints):
                r["error"] = f"未登录({page.url[:40]})"
                return r
            r["reply"] = (await drv.ask("只回复两个字：收到"))[:24]
            r["input"] = drv.last_hit_selector or "?"
        except Exception as e:
            if "未找到元素" in str(e):
                r["input"] = "全部失效"
                r["error"] = str(e)[:80]
            else:
                r["error"] = f"{type(e).__name__}: {str(e)[:70]}"
        return r

    # ChatGPT P3 建议：同 group 共享同一个 BrowserContext，Web AI 产品强依赖 active tab / focus / websocket，
    # gather 并行操作多个 tab 会抢焦点导致输入框失效（实测 deepseek/chatglm 单发都正常，但 gather 8 并行就误报）。
    # 因此改为：按 group → 站点名排序后**串行 for-await**；不同 group 也串行（减少 CPU 峰值）。
    sorted_names = sorted(names, key=lambda n: (reg.get(n).group, n))
    results = []
    for n in sorted_names:
        results.append(await probe_one(n))

    t = Table(title="站点校准诊断")
    t.add_column("站点")
    t.add_column("实例")
    t.add_column("输入框命中")
    t.add_column("回复抽取")
    t.add_column("问题")
    for r in results:
        ok = not r["error"]
        t.add_row(
            f"[green]{r['name']}[/]" if ok else f"[red]{r['name']}[/]",
            r["group"], r["input"], r["reply"], r["error"],
        )
    console.print(t)
    await orch.pool.stop()


def cmd_newrepo(args):
    """在 GitHub 上新建仓库；--push 把当前项目推上去"""
    from gitops.github import GitHubClient, GitHubError

    settings = load_settings()
    gh = GitHubClient(settings)
    if not gh.ready:
        console.print(
            f"[red]缺少 token[/]：把 GitHub PAT 写入 [cyan]github_token.txt[/] "
            f"（见 gitops/github.py 头部说明），或设置环境变量 GITHUB_TOKEN"
        )
        raise SystemExit(1)
    user = gh.me()  # 验证 token 有效性
    try:
        repo = gh.create_repo(
            args.name,
            private=not args.public,
            description=args.desc or "",
            auto_init=args.init,
        )
    except GitHubError as e:
        console.print(f"[red]创建失败[/]: {e}")
        raise SystemExit(1)
    vis = "private" if repo.get("private") else "public"
    console.print(f"[green]仓库已创建[/] ({vis}): {repo['html_url']}")
    if args.push:
        gitsync = GitSync(settings)
        rc, out = gitsync._git("remote", "add", "origin", repo["clone_url"])
        if rc != 0:
            gitsync._git("remote", "set-url", "origin", repo["clone_url"])
        gitsync._git("add", ".")  # 首推整库（.gitignore 红线自动过滤隐私）
        gitsync._git("commit", "-m", f"init: {args.name}")
        rc, out = gitsync._git("push", "-u", "origin", gitsync.branch)
        print(out[:400] if rc == 0 else f"[red]push 失败: {out}[/]")


def main():
    p = argparse.ArgumentParser(description="多模型网页版自动协同框架")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("newrepo", help="在 GitHub 上新建仓库（默认 private）")
    s.add_argument("name", help="仓库名")
    s.add_argument("--public", action="store_true", help="建公开仓库（默认 private）")
    s.add_argument("--desc", default="", help="仓库描述")
    s.add_argument("--init", action="store_true", help="带 README 初始化")
    s.add_argument("--push", action="store_true", help="把当前项目推上去")
    s.set_defaults(fn=cmd_newrepo)

    s = sub.add_parser("login", help="首次使用：打开双 Firefox 实例与全部站点，人工登录")
    s.add_argument("--wait", type=int, default=600, help="等待登录秒数，默认 600")
    s.set_defaults(fn=cmd_login)

    s = sub.add_parser("probe", help="全站校准诊断（发送测试消息，检查链路）")
    s.add_argument("--to", nargs="*", help="站点名列表，缺省为全部")
    s.set_defaults(fn=cmd_probe)

    s = sub.add_parser("doctor", help="环境体检")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("ask", help="单发一个站点")
    s.add_argument("name")
    s.add_argument("prompt", nargs="?", default="")
    s.add_argument("--prompt-file", help="从文件读 prompt（UTF-8），绕过 PowerShell 中文编码问题；与 prompt 二选一")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("broadcast", help="广播给多个站点")
    s.add_argument("prompt", nargs="?", default="")
    s.add_argument("--to", nargs="*", help="站点名列表，缺省为全部")
    s.add_argument("--prompt-file", help="从文件读 prompt（UTF-8），绕过 Windows 控制台 GBK 乱码；与 prompt 二选一")
    s.add_argument("--raw", action="store_true", help="回复落盘不经过 Rich 面板（长回复在窄终端会被折成乱码）")
    s.set_defaults(fn=cmd_broadcast)

    s = sub.add_parser("debate", help="两个站点交叉辩论")
    s.add_argument("prompt")
    s.add_argument("--proponent", required=True)
    s.add_argument("--critic", required=True)
    s.add_argument("--rounds", type=int, default=1)
    s.set_defaults(fn=cmd_debate)

    s = sub.add_parser("pipeline", help="任务分解→分派→汇总")
    s.add_argument("task")
    s.add_argument("--to", nargs="*")
    s.set_defaults(fn=cmd_pipeline)

    s = sub.add_parser("project", help="项目会话：new/list/status/pick/ask/iterate（多轮迭代）")
    s.add_argument("action", choices=["new", "list", "status", "pick", "ask", "iterate"])
    s.add_argument("name", nargs="?", help="项目名（new/status/pick/ask/iterate 需要）")
    s.add_argument("extra", nargs="?", help="new=需求文本; pick=轮次号; ask=模型名")
    s.add_argument("instruction", nargs="?", help="ask/iterate 的本轮指示")
    s.add_argument("--to", nargs="*", help="iterate 的目标模型列表，缺省全部")
    s.set_defaults(fn=cmd_project)

    args = p.parse_args()
    if inspect.iscoroutinefunction(args.fn):
        box = _start_watchdog()

        async def _amain():
            hb = asyncio.create_task(_heartbeat(box))
            try:
                await args.fn(args)
            finally:
                hb.cancel()

        asyncio.run(_amain())
    else:
        args.fn(args)


def _start_watchdog(timeout_s: int = 180):
    """ChatGPT 第二轮建议·Supervisor 雏形：事件循环心跳 + 看门狗线程。
    心跳协程在事件循环里每 10s 打点；看门狗线程发现超过 timeout_s 没心跳
    （= 事件循环卡死，HealthMonitor 也已无人驾驶）→ os._exit(1) 让外层监督者拉起。"""
    import threading
    box = {"t": time.time()}

    def watchdog():
        while True:
            time.sleep(timeout_s / 3)
            if time.time() - box["t"] > timeout_s:
                print(f"[watchdog] 事件循环心跳丢失 > {timeout_s}s，强制退出让监督者拉起", flush=True)
                os._exit(1)

    threading.Thread(target=watchdog, daemon=True, name="cli-watchdog").start()
    return box


async def _heartbeat(box: dict):
    while True:
        box["t"] = time.time()
        await asyncio.sleep(10)


if __name__ == "__main__":
    main()
