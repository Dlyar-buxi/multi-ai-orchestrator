"""回复有效性校验（Fake-Success Guard）——2026-08-31 全员两轮咨询落地

为什么需要它：
  第 1 轮全员咨询里 yuanbao 返回 `ok=True` 但正文只有 4 个字符；doubao 返回 298 字符
  截断在半句。**驱动层认为"发送成功+等到了稳定"就算成功，但内容其实是垃圾**，
  这些垃圾会一路流进 P4 评审和黑板，污染所有其他 agent 的判断。

  5 家模型在第 2 轮一致把这条排到实施清单第一位：
    chatgpt: "顺序应提前：降级链和假成功校验应放在黑板改造之前，
              否则错误回复可能进入共享状态，污染后续所有 agent。"
    deepseek: "最短长度阈值设为普通回复≥50字符，摘要产出≥200字符"
    doubao:   "有效输出最小阈值100字符；剔除纯符号、空白；最多允许2次重试"
    qwen:     "假成功的最短长度阈值建议设为50字符——低于此长度的有效回复几乎不存在，
              yuanbao 的4字符假成功可被直接拦截并重试"

设计原则：
  * 这是**纯函数**，不碰网络、不碰浏览器 —— 可以在 orchestrator 层、driver 层、
    pipeline 层随便调用，也能单测。
  * 返回 (ok, reason) 而不是 raise，让调用方决定是重试还是降级。
  * 阈值宁松勿紧：校验的目的是拦住"明显是垃圾"的输出，不是给模型打分。
    误杀正常回复的代价比放过一次假成功高得多。
"""
from __future__ import annotations

import re

# 最小有效字符数。
#
# 【踩坑 2026-08-31】模型给的数值不能直接抄。chatgpt 说 80、deepseek 说 50、
# doubao 说 100，我第一版取了 50，自测立刻打脸：
#   "收到。下面开始执行第一步，先做校验层，然后接入黑板。"（28 字，完全正常的回复）
#   被判 too_short 拒收。
# 原因：模型给的阈值建立在"任务回复都很长"的假设上，但本框架确实存在
#   `只回答两个字：收到` 这类极短但 100% 合法的 smoke test 调用。
# 误杀正常回复的代价 >> 放过一次假成功，所以取 20：
#   - yuanbao 的 4 字符假成功（"好的。"）          -> 拦住
#   - doubao 截断在 "我认为应该这样做："            -> 靠 unfinished_tail 拦，不靠长度
#   - 28 字的正常短回复                            -> 放行
# 真需要更严的场景由调用方显式传 min_chars，不在这里一刀切。
MIN_CHARS = 20

# 摘要类产出（黑板摘要、manager 轮次摘要）的下限。
# 【踩坑 2026-08-31】第一版定 60，我自己的中文摘要样例（36 字）当场被拒。
# 中文信息密度高，30 字已经能说完一个要点；再高就开始误杀正常摘要。
MIN_SUMMARY_CHARS = 30

# 明显未写完的结尾。注意只匹配**尾部**，正文中出现冒号是正常的。
_UNFINISHED_TAILS = (
    "：", ":", "…", "...", "。。。",
    "正在", "请稍", "待续", "未完", "稍等",
    "（下", "(下", "to be continued",
)

# 纯符号/空白判定：去掉空白和标点后还剩多少"真内容"
_STRIP_JUNK = re.compile(r"[\s，。、；：！？,.;:!?\-—_*/#`~|\[\]{}()<>《》「」『』\"'+=]")

# 独占一行的代码块围栏。
# 【踩坑 2026-08-31】不能用 `text.count("```") % 2` 判配对——正文里**行内提到**
# 三连反引号太常见了（"不依赖 ``` 围栏" 是在描述概念，不是开代码块）。
# doubao 第 3 轮咨询整份回复完整却被判 broken_code_block，
# driver 不肯收尾、干等到 force finish，pipeline 还会拒收重问。
# 所以只认独占一行的围栏：允许 <=3 个前导空格 + 语言标识（python / json / c++ 等）。
_FENCE_LINE_RE = re.compile(r"^[ \t]{0,3}`{3}[\w+#.\-]*[ \t]*$", re.MULTILINE)


def structural_complete(text: str) -> tuple[bool, str]:
    """结构完整性检查（qwen / deepseek 建议）：不依赖任何前端按钮，纯文本侧判据。

    用于回答一个 driver 回答不了的问题：
      "文本已经 N 秒不变了，但它到底是'说完了'还是'卡住了没说完'？"
    未闭合的代码块 / 不平衡的括号 / 未写完的结尾 = 还没说完，应该继续等。
    """
    t = (text or "").strip()
    if not t:
        return False, "empty"

    # 1) Markdown 代码块必须配对
    #    【踩坑 2026-08-31 · 真实误伤】原来是 `t.count("```") % 2`，
    #    把**正文里行内提到**的三连反引号也算进去了。doubao 第 3 轮咨询原话：
    #      "……要求 JSON 本体放在文本最末尾，orchestrator 从原始 DOM 文本里
    #       直接提取 JSON 子串，不依赖 ``` 围栏，围栏仅作为模型侧书写规范"
    #    这里的 ``` 是**描述概念**，不是开代码块。整份回复 Q1-Q5 完整无缺，
    #    却被判 broken_code_block —— driver 因此不肯收尾，一路干等到
    #    force finish（15s）；更糟的是 pipeline 的 _ask_guarded 会
    #    **拒收这份正常回复并重问一轮**，还记一条 severity=high 的 GUARD issue。
    #    修法：只认**独占一行**的围栏（允许前导空格 + 语言标识），
    #    正文里行内出现的 ``` 一律不算。
    if len(_FENCE_LINE_RE.findall(t)) % 2:
        return False, "broken_code_block"

    # 2) 括号平衡。
    #    【为什么只对长文本启用 + 允许 ±1】
    #    这条判据天生容易误伤：模型写"（见上文"、"(1)" 这类半开括号极其常见，
    #    短回复里出现一次就占了全部括号的一半。误判的代价是 driver 多等十几秒
    #    （有 force 兜底，不致命），但 pipeline 会**拒收正常回复并重问一轮**。
    #    所以：只在 >= 200 字符时启用，且差值 <= 1 视为笔误放行。
    if len(t) >= 200:
        for l, r, name in (("(", ")", "paren"), ("（", "）", "cn_paren"),
                           ("[", "]", "bracket"), ("【", "】", "cn_bracket")):
            diff = t.count(l) - t.count(r)
            if abs(diff) >= 2:
                return False, f"unbalanced_{name}"

    # 3) 尾部未完成标记（这条对短回复同样有效，不受上面的长度门槛限制）
    for tail in _UNFINISHED_TAILS:
        if t.endswith(tail):
            return False, "unfinished_tail"

    # 4) Markdown 表格行是否被截断（qwen 建议："markdown 表格行列是否对齐"）
    #    真实事故形态：第 1 轮 qwen 的 1394 字回复截断在 "| qwen | 应" —— 结尾
    #    既不是冒号也不是省略号，前面 3 条判据一条都抓不到。
    ok_t, why_t = _table_complete(t)
    if not ok_t:
        return False, why_t

    return True, "ok"


def _table_complete(text: str) -> tuple[bool, str]:
    """表格行完整性：只在**最后一行是表格行**时才判定（正文里的表格不管）。

    抓住了两种典型截断：
      ① 缺右侧竖线：`| qwen | 应`          （最最常见）
      ② 列数不齐：`| qwen | 应 | 还` 对比表头 3 列
    """
    lines = [ln.rstrip() for ln in (text or "").rstrip().splitlines()]
    if not lines or "|" not in lines[-1]:
        return True, "ok"                 # 结尾不是表格行，跳过
    last = lines[-1]
    if not last.endswith("|"):
        return False, "table_row_incomplete"

    # 往上回溯找这个表格的表头（第一条连续的表格行）
    i = len(lines) - 1
    while i > 0 and "|" in lines[i - 1]:
        i -= 1
    header = lines[i]
    # 回溯到的第一行可能只是分隔行 |---|---|，那就取它下面一行
    stripped = header.replace("|", "").replace("-", "").replace(":", "").strip()
    if not stripped and i + 1 < len(lines):
        header = lines[i + 1]
    # 列数比对放宽：差 >= 2 才算截断。差 1 往往是模型写表格时少一根竖线的排版习惯，
    # 不是被截断——按截断处理会白白多等一轮 force 兜底。
    if abs(header.count("|") - last.count("|")) >= 2:
        return False, "table_row_incomplete"
    return True, "ok"


def validate_reply(text: str, min_chars: int | None = None,
                   check_tail: bool = True) -> tuple[bool, str]:
    """判断一份回复是否为"假成功"。返回 (ok, reason)。

    ok=False 时 reason 是机器可读的原因码，供上层决定：
      too_short / too_junk / unfinished / broken_code_block / unbalanced_* / empty
    """
    t = (text or "").strip()
    thresh = MIN_CHARS if min_chars is None else int(min_chars)

    if not t:
        return False, "empty"

    # 1) 长度（deepseek 50 / doubao 100 -> 取 50，避免误杀短问答）
    if len(t) < thresh:
        return False, "too_short"

    # 2) 纯符号剔除（doubao）：去掉空白与标点后仍要有实质内容
    if len(_STRIP_JUNK.sub("", t)) < max(8, thresh // 6):
        return False, "too_junk"

    # 3) 结构完整性（qwen）：代码块配对 / 括号平衡 / 结尾未写完
    if check_tail:
        okc, why = structural_complete(t)
        if not okc:
            return False, why

    return True, "ok"


def validate_summary(text: str) -> tuple[bool, str]:
    """摘要类产出校验：比普通回复宽松（不查结尾），但要求更高下限。"""
    return validate_reply(text, min_chars=MIN_SUMMARY_CHARS, check_tail=False)


def human_reason(reason: str) -> str:
    """原因码 -> 中文说明，用于日志与台账。"""
    return {
        "empty": "空回复",
        "too_short": f"过短（<{MIN_CHARS}字）",
        "too_junk": "几乎全是符号/空白",
        "unfinished_tail": "结尾明显未写完",
        "broken_code_block": "代码块未闭合（判定为截断）",
        "unbalanced_paren": "英文括号不平衡",
        "unbalanced_cn_paren": "中文括号不平衡",
        "unbalanced_bracket": "方括号不平衡",
        "unbalanced_cn_bracket": "【】不平衡",
        "ok": "通过",
    }.get(reason, reason)
