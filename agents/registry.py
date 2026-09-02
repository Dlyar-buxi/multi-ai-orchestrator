"""适配器注册表：加载 config/adapters/*.yaml"""
import glob
import os
import yaml


class Adapter:
    def __init__(self, cfg: dict):
        self.__dict__.update(cfg)

    @property
    def name(self) -> str:
        return self.__dict__["name"]

    @property
    def group(self) -> str:
        return self.__dict__.get("group", "normal")

    @property
    def role(self) -> str:
        """角色：`manager`（调度 / 评审 / 汇总，不接执行任务）或 `worker`（接执行任务）。

        【第 3 轮全员咨询 · A 项 · 2026-08-31】
        qwen / doubao / yuanbao 三家给的最小可行做法高度一致，都是"只动路由层"：
          doubao: "仅修改路由层，ChatGPT 会话只允许派发 manager 类型任务，
                   拒绝 worker 任务，不改动其余调度逻辑"
          qwen:   "只在站点配置中给 ChatGPT 加 role: manager、其余加 role: worker，
                   P3 prompt 注入逻辑暂不改"
          yuanbao:"只做三件事——session_urls 按 role 分池、ChatGPT 从 worker 池移除、
                   per-role 提示词模板，别一上来建权限体系"

        三家都明确反对一上来就建权限体系。所以这里只做一个**标记 + 过滤**：
        默认全是 worker，只有显式写了 `role: manager` 的站点才不接子任务。
        """
        return str(self.__dict__.get("role") or "worker").strip().lower()

    @property
    def session_reuse(self) -> bool:
        """是否允许记忆 / 复用「历史会话深链」（默认允许）。

        【2026-09-03 修 · 绕 CF 的第 7 个入口，前 6 个都白改了】
        claude.yaml / chatglm.yaml 已把 `url` 上提到根首页来绕 Turnstile，但
        `pool.ensure_page` 的取址优先级是 **remembered_session > adapter.url**
        （pool.py:693 先 goto(resume)，只有失败才落到 714 的 goto(adapter.url)）。
        于是 `state/session_urls.json` 里残留的
          claude  -> https://claude.ai/chat/<uuid>
          chatglm -> https://chatglm.cn/main/alltoolsdetail?...
        会把首页改动**整个盖掉**——yaml 里的 url 永远不被执行，照样撞 CF。
        光删 json 只能顶一次：下轮一旦成功，remember_session 又把深链写回来。

        所以给 CF 高危站点一个开关：`session_reuse: false`。
        代价是这些站每轮都开新会话（无跨轮上下文），换来入口地址完全可控、
        永远只走不触发验证的根首页。对 claude/chatglm 这两个本来就进不去的脑，
        「能用但无记忆」严格优于「有记忆但打不开」。
        """
        return bool(self.__dict__.get("session_reuse", True))

    @property
    def info(self) -> str:
        """用于任务分解时的"专业方向参考"，有 info 就写，否则返回默认分类。"""
        return self.__dict__.get("info") or {
            "deepseek": "强推理·代码实现·深度思考",
            "qwen": "长文档处理·中文规划·thinking",
            "yuanbao": "产品体验设计·运营文案·专家模式",
            "kimi": "信息整合·快速响应·常识问答",
            "doubao": "产品功能规划·用户手册·中文自然工作模式",
            "chatglm": "结构化设计·接口规范·中文免费API",
            "chatgpt": "英文资源·通用综合能力",
            "claude": "长文审查·代码评审·一致性检查",
        }.get(self.name, "综合能力")


class Registry:
    def __init__(self, adapters_dir: str):
        self._adapters: dict[str, Adapter] = {}
        self._disabled: list[str] = []
        for path in glob.glob(os.path.join(adapters_dir, "*.yaml")):
            with open(path, encoding="utf-8") as f:
                cfg = yaml.safe_load(f)
            a = Adapter(cfg)
            # adapter yaml 里 `enabled: false` → 全局排除（不发、不派活、不进 names()）
            if cfg.get("enabled") is False:
                self._disabled.append(a.name)
                continue
            self._adapters[a.name] = a
        if self._disabled:
            print(f"[registry] 已禁用站点: {', '.join(sorted(self._disabled))}")

    @property
    def disabled(self) -> list[str]:
        return list(self._disabled)

    def get(self, name: str) -> Adapter:
        if name not in self._adapters:
            raise KeyError(f"未找到站点适配器: {name}，可用: {list(self._adapters)}")
        return self._adapters[name]

    def names(self) -> list[str]:
        return list(self._adapters)

    def by_role(self, role: str) -> list[str]:
        """按角色取站点名列表。"""
        want = str(role or "worker").strip().lower()
        return [n for n, a in self._adapters.items() if a.role == want]

    def workers(self) -> list[str]:
        """可接执行任务（P3 produce）的站点。"""
        return self.by_role("worker")

    def managers(self) -> list[str]:
        """只做调度 / 评审 / 汇总的站点。"""
        return self.by_role("manager")

    def role_of(self, name: str) -> str:
        try:
            return self.get(name).role
        except KeyError:
            return "worker"

    def all(self) -> dict[str, Adapter]:
        return dict(self._adapters)
