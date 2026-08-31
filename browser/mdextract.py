# -*- coding: utf-8 -*-
"""DOM → Markdown 保真抽取。

【为什么需要这个模块 · 2026-08-31 重大发现】

原来的 `_last_nonempty_text()` 用的是 `await el.inner_text()`。
**innerText 是渲染后的可见文本，Markdown 的语法标记本来就不在渲染结果里。**

实测 chatgpt 的回复（`outputs/all_consults/20260831-0439_r0_guard4/chatgpt.md`）：
    原始 Markdown 表格  | 要点 | 说明 |
                       |---|---|
                       | 目标明确 | ...   |
    innerText 抽出来 →  要点<TAB>说明
                       目标明确<TAB>...        ← 竖线没了，分隔行没了

    原始代码块  ```python
              def f(): ...
              ```
    innerText 抽出来 →  Python
                       Run                    ← 围栏没了，只剩语言标签 + 复制按钮

后果有两层，第二层才是致命的：
  1. `core/reply_validator.structural_complete()` 的「代码块围栏配对」「表格行闭合」
     两条判据**恒为通过**——围栏数永远是 0，表格行永远是 0，没东西可判。死代码。
  2. 黑板要求模型输出「```json 包裹的结构化 JSON」，围栏没了 parse 必然失败，
     **整条共享状态链路跑不通**。

教训：我在 `state/_test_guard.py` 里喂的是手写的 Markdown 源码，13 项全绿。
测试用理想输入，生产不是。这是继 "inline import 假通过" 之后的第二种假绿。

所以：**抽取必须保真，校验才有意义。先有保真抽取，才有判据。**
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from playwright.async_api import Locator

# ---------------------------------------------------------------------------
# 浏览器端执行的 DOM → Markdown 转换。
#
# 写成字符串而不是 Python 函数，是因为它必须**在浏览器里**跑（要 DOM API）。
# 注意：这里刻意不用 Python 的 str.format / f-string，JS 里大量的 { } 会被吃掉。
# ---------------------------------------------------------------------------
DOM_TO_MARKDOWN_JS = r"""
(el) => {
  const FENCE = String.fromCharCode(96).repeat(3);   // 避免和 Python 字符串定界冲突

  const SKIP = ['SCRIPT','STYLE','NOSCRIPT','SVG','PATH','BUTTON','SELECT','OPTION',
                'TEXTAREA','INPUT','IFRAME','CANVAS','VIDEO','AUDIO'];
  const BLOCK = ['P','DIV','SECTION','ARTICLE','HEADER','FOOTER','ASIDE','MAIN','NAV',
                 'LI','TR','BLOCKQUOTE','PRE','H1','H2','H3','H4','H5','H6',
                 'TABLE','THEAD','TBODY','TFOOT','UL','OL','DL','DT','DD','HR',
                 'FIGURE','FIGCAPTION','DETAILS','SUMMARY'];

  // 常见语言名单。猜语言时**只认名单内的**，避免把 "Run" / "Copy" 之类的
  // UI 文案当成语言名写进围栏后面。
  const LANGS = ['python','py','javascript','js','jsx','typescript','ts','tsx','java',
                 'c','cpp','c++','csharp','c#','go','golang','rust','ruby','php','sql',
                 'bash','shell','sh','zsh','powershell','json','yaml','yml','toml','xml',
                 'html','css','scss','less','markdown','md','text','plaintext','kotlin',
                 'swift','scala','r','matlab','perl','lua','dart','objective-c','vb',
                 'ini','conf','diff','dockerfile','makefile','csv','tsv','regex'];

  function hidden(n) {
    if (n.nodeType !== 1) return false;
    if (n.hasAttribute('hidden')) return true;
    if (n.getAttribute('aria-hidden') === 'true') return true;
    const cs = getComputedStyle(n);
    if (cs.display === 'none' || cs.visibility === 'hidden') return true;
    return false;
  }

  function raw(n) { return (n.textContent || '').replace(/\u00a0/g, ' '); }

  // ---------- inline 层：还原行内标记，不产生换行 ----------
  function inline(node) {
    let out = '';
    for (let c = node.firstChild; c; c = c.nextSibling) {
      if (c.nodeType === 3) { out += c.nodeValue; continue; }
      if (c.nodeType !== 1) continue;
      const tag = c.tagName;
      if (SKIP.indexOf(tag) >= 0 || hidden(c)) continue;
      if (tag === 'BR') { out += ' '; continue; }
      if (tag === 'CODE') { out += '`' + raw(c) + '`'; continue; }
      if (tag === 'STRONG' || tag === 'B') { out += '**' + inline(c) + '**'; continue; }
      if (tag === 'EM' || tag === 'I') { out += '*' + inline(c) + '*'; continue; }
      if (tag === 'DEL' || tag === 'S' || tag === 'STRIKE') { out += '~~' + inline(c) + '~~'; continue; }
      if (tag === 'A') {
        const t = inline(c).trim();
        const h = c.getAttribute('href') || '';
        out += (t && h && !/^javascript:/i.test(h)) ? ('[' + t + '](' + h + ')') : (t || h);
        continue;
      }
      if (tag === 'IMG') { const a = c.getAttribute('alt'); if (a) out += a; continue; }
      if (tag === 'PRE' || tag === 'TABLE') { out += ' ' + blockOf(c) + ' '; continue; }
      out += inline(c);
    }
    return out;
  }

  // ---------- 代码块 ----------
  function langOf(pre) {
    const code = pre.querySelector('code');
    const cls = (code ? (code.className || '') : '') + ' ' + (pre.className || '');
    const m = /language-([\w+#.-]+)/i.exec(cls) || /\blang(?:uage)?-([\w+#.-]+)/i.exec(cls);
    if (m) return m[1];
    // ChatGPT / 多数渲染器：语言名渲染成代码块上方的一行纯文本（"Python"）
    let host = pre.parentElement;
    for (let d = 0; host && d < 3; d++, host = host.parentElement) {
      const head = (host.innerText || '').split('\n')[0].trim();
      if (!head) continue;
      if (LANGS.indexOf(head.toLowerCase()) >= 0) return head.toLowerCase();
      // 布局差异：header 里的 span 和 button 可能渲染在同一行（"Python Run"），
      // 也可能分两行。所以整行匹配不上时再逐个 token 试一次。
      // 安全边界：只认名单内的，"Run" / "Copy" 这类 UI 文案不会被误当成语言。
      const toks = head.split(/\s+/);
      for (let k = 0; k < toks.length; k++) {
        if (LANGS.indexOf(toks[k].toLowerCase()) >= 0) return toks[k].toLowerCase();
      }
    }
    return '';
  }

  function preToMd(pre) {
    const code = pre.querySelector('code');
    const body = raw(code || pre).replace(/\n+$/, '');
    return FENCE + langOf(pre) + '\n' + body + '\n' + FENCE;
  }

  // ---------- 表格 ----------
  function tableToMd(table) {
    const rows = [];
    const trs = table.querySelectorAll('tr');
    for (let i = 0; i < trs.length; i++) {
      const tr = trs[i];
      if (hidden(tr)) continue;
      const cells = tr.querySelectorAll('th,td');
      if (!cells.length) continue;
      const parts = [];
      for (let j = 0; j < cells.length; j++) {
        parts.push(inline(cells[j]).replace(/\|/g, '\\|').replace(/\s+/g, ' ').trim());
      }
      rows.push(parts);
    }
    if (!rows.length) return '';
    let cols = 0;
    rows.forEach(r => { cols = Math.max(cols, r.length); });
    const lines = [];
    rows.forEach((r, ri) => {
      while (r.length < cols) r.push('');
      lines.push('| ' + r.join(' | ') + ' |');
      if (ri === 0) {
        const sep = [];
        for (let k = 0; k < cols; k++) sep.push('---');
        lines.push('| ' + sep.join(' | ') + ' |');
      }
    });
    return lines.join('\n');
  }

  function blockOf(node) {
    const tag = node.tagName;
    if (tag === 'PRE') return preToMd(node);
    if (tag === 'TABLE') return tableToMd(node);
    return '';
  }

  // ---------- block 层遍历 ----------
  function walk(node, arr) {
    for (let c = node.firstChild; c; c = c.nextSibling) {
      if (c.nodeType === 3) {
        const s = c.nodeValue;
        if (s && s.trim()) arr.push(s.replace(/[ \t]+/g, ' '));
        continue;
      }
      if (c.nodeType !== 1) continue;
      const tag = c.tagName;
      if (SKIP.indexOf(tag) >= 0 || hidden(c)) continue;

      if (tag === 'PRE')   { arr.push('\n' + preToMd(c) + '\n'); continue; }
      if (tag === 'TABLE') { const md = tableToMd(c); if (md) arr.push('\n' + md + '\n'); continue; }
      if (/^H[1-6]$/.test(tag)) {
        const t = inline(c).trim();
        if (t) arr.push('\n' + '#'.repeat(parseInt(tag[1], 10)) + ' ' + t + '\n');
        continue;
      }
      if (tag === 'LI') { const t = inline(c).trim(); if (t) arr.push('\n- ' + t); continue; }
      if (tag === 'HR') { arr.push('\n\n---\n\n'); continue; }
      if (tag === 'BR') { arr.push('\n'); continue; }
      if (tag === 'BLOCKQUOTE') {
        const sub = [];
        walk(c, sub);
        const t = sub.join('').trim();
        if (t) {
          arr.push('\n' + t.split('\n').map(l => (l.trim() ? '> ' + l.trim() : '>')).join('\n') + '\n');
        }
        continue;
      }
      if (tag === 'P') { const t = inline(c).trim(); if (t) arr.push('\n' + t + '\n'); continue; }
      if (BLOCK.indexOf(tag) >= 0) { arr.push('\n'); walk(c, arr); arr.push('\n'); continue; }

      const t = inline(c);
      if (t.trim()) arr.push(t);
    }
  }

  const out = [];
  walk(el, out);

  let md = out.join('');
  md = md.replace(/\r\n?/g, '\n');
  md = md.replace(/[ \t]+\n/g, '\n');      // 行尾空白
  md = md.replace(/\n{3,}/g, '\n\n');      // 压缩连续空行（代价：代码块内部的多空行会被压）
  return md.trim();
}
"""


async def extract_markdown(loc: "Locator") -> str:
    """把一个 Locator 的 DOM 转成 Markdown 源码（保真）。失败返回空串，由调用方降级。"""
    try:
        md = await loc.evaluate(DOM_TO_MARKDOWN_JS)
    except Exception:
        return ""
    return (md or "").strip()


async def extract_markdown_safe(loc: "Locator", fallback) -> str:
    """带降级的抽取。

    fallback 是一个 async callable（通常就是 `el.inner_text`）。

    【踩坑 2026-08-31】不能无脑信转换器。如果转出来的 Markdown **显著短于**
    渲染文本，说明转换器把内容吃了（比如某个标签落进了 SKIP 名单却装着正文）。
    这时候宁可退回 innerText——丢结构标记只是判据失效，丢正文是数据丢失。
    阈值取 0.6：正常转换只会因为补上围栏和竖线而变长，不该变短。
    """
    md = ""
    try:
        md = await extract_markdown(loc)
    except Exception:
        md = ""
    try:
        plain = (await fallback()) or ""
    except Exception:
        plain = ""
    if not md:
        return plain.strip()
    if plain and len(md) < len(plain.strip()) * 0.6:
        return plain.strip()
    return md
