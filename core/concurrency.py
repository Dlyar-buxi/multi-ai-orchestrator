"""组级并发调度：组内串行、组间并行。

为什么不能无脑 asyncio.gather（这是 2026-08-31 才彻底查清的事故）：
  Playwright 在同一 BrowserContext 下是**单线程**的，gather(同实例的多个标签页)
  实际还是轮询切换，而且多个页面的 DOM 操作会互相踩——
  表现就是"A 页面正在等自己的输入框渲染，B 页面的操作把 A 的状态冲了"，
  报出来的错却是 `未找到元素，候选选择器全部失效`，极具误导性。

  只有**组间**（normal vs private）才是两个独立 Firefox 进程，才真的能并行。

事故回顾：
  `Orchestrator.broadcast` 一直用 `asyncio.gather` 全并发，而 `PipelineEngine`
  早就按"组内串行"写了 `_group_concurrent`。于是走 pipeline 的任务好好的，
  走 broadcast 的全员咨询每轮都大面积失败（qwen / yuanbao / chatglm / doubao
  第 0 次尝试集体"未找到元素"）。
  用串行探针逐个查时 5 个站点输入框全在、登录全正常——因为串行就没有踩踏。

所以这个模块存在的意义：**把"组内串行"这条规则只实现一次，两处共用**。
"""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable


async def group_concurrent(
    names: list[str],
    group_of: Callable[[str], str],
    worker: Callable[[str], Awaitable],
    max_parallel: int = 2,
) -> dict:
    """按 group 分桶，桶内串行、桶间并行。返回 {name: result}。

    max_parallel 限的是**同时活跃的桶数**（ChatGPT 第二轮建议：Semaphore(2)，
    防 CPU / IO / Websocket 峰值打满）。
    """
    buckets: dict[str, list[str]] = {}
    for n in names:
        buckets.setdefault(group_of(n), []).append(n)

    sem = asyncio.Semaphore(max(1, int(max_parallel)))

    async def bucket_worker(group_names: list[str]) -> dict:
        async with sem:
            out = {}
            for n in group_names:          # 关键：组内串行
                # 【踩坑 2026-08-31】必须给**每个任务**单独兜异常。
                # 只在 gather 层 return_exceptions 是不够的：桶内某个任务一抛，
                # 整个 bucket_worker 协程就中止了，同组排在它后面的站点
                # 全部得不到结果——又是一次"一个失败连坐一片"。
                # 异常作为值返回，让调用方看得见失败原因（broadcast 会转成
                # ok=False 的 Reply）。
                try:
                    out[n] = await worker(n)
                except BaseException as e:  # noqa: BLE001 - 刻意兜住，不连坐同组
                    print(f"[group_concurrent] {n} 失败（不连坐同组）: "
                          f"{type(e).__name__}: {str(e)[:120]}")
                    out[n] = e
            return out

    results = await asyncio.gather(
        *(bucket_worker(ns) for ns in buckets.values()),
        return_exceptions=True,
    )
    merged: dict = {}
    for r in results:
        if isinstance(r, BaseException):
            # 走到这里说明 bucket_worker 自身崩了（正常路径下每个任务都已兜住）
            print(f"[group_concurrent] 某个分组整体失败: {type(r).__name__}: {r}")
            continue
        merged.update(r)
    return merged
