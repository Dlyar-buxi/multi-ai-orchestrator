"""Profile 生命周期管理器（ChatGPT P0 建议：防强杀损坏 + 三目录活管理）

布局（对每个 group）：
    profiles/<group>/
        active/       ← 正在用的 profile（launch_persistent_context 指向这里）
        backup.zip    ← 上次正常退出的压缩备份
        quarantine/   ← 启动失败的坏 profile 归档（便于事后分析，不删）

启动流程（active → backup 恢复 → 新建）：
    1. active 存在 + cookies.sqlite/places.sqlite 通过 PRAGMA integrity_check → 直接用
    2. 否则 quarantine 归档 active；若 backup.zip 存在则解压恢复
    3. backup 也损坏或不存在 → 新建空 active（调用方随后注 cookie）

备份触发：
    - 正常 stop() 退出时：backup_profile(src, dst_root)
    - 每完成 N 轮任务：调用 maybe_snapshot() （简单时间节流，避免 profile 数 GB 反复 zip）
    - 异常 taskkill /F 被 revive 捕获：**禁止覆盖 backup.zip**（ChatGPT 明确要求）
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path

# Playwright Firefox 常见可能损坏的核心 SQLite 文件
_INTEGRITY_DBS = ("cookies.sqlite", "places.sqlite", "webappsstore.sqlite")
_SNAPSHOT_COOLDOWN_SEC = 3600  # 快照 1 小时只做 1 次（防 GB 级反复压缩）


# 防污染 prefs（ChatGPT 第二轮建议）：新 profile 生成时写入 user.js，
# 关掉首次运行向导/默认浏览器检查/遥测/崩溃恢复（taskkill 后"恢复会话"弹窗会挡输入框）
_USER_JS = """\
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.startup.page", 0);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.warnOnQuit", false);
"""


def _write_user_js(active: Path):
    try:
        uj = active / "user.js"
        if not uj.exists():
            uj.write_text(_USER_JS, encoding="utf-8")
    except Exception:
        pass


class ProfileManager:
    def __init__(self, root: str | os.PathLike):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        # group → 上次快照时间戳（秒），避免反复 zip
        self._last_snap: dict[str, float] = {}

    # ---------- 目录布局 ----------
    def group_dirs(self, group: str) -> dict[str, Path]:
        base = self.root / group
        return {
            "base": base,
            "active": base / "active",
            "backup": base / "backup.zip",
            "quarantine": base / "quarantine",
        }

    def active_path(self, group: str) -> str:
        """launch_persistent_context 直接传这个路径。若 active 不存在会在 ensure() 新建。"""
        return str(self.group_dirs(group)["active"])

    # ---------- 完整性校验 ----------
    def integrity_ok(self, group_or_path: str) -> bool:
        """对 active profile 做 SQLite PRAGMA integrity_check；传入 group 名或绝对路径均可。"""
        p = Path(group_or_path)
        if not p.exists() or not p.is_dir():
            # 有可能是 group 名
            alt = self.group_dirs(group_or_path)["active"]
            if alt == p or not alt.exists():
                return False  # 空目录也算"需要创建"，不算损坏
            p = alt
        for dbn in _INTEGRITY_DBS:
            f = p / dbn
            if not f.exists():
                continue  # 新 profile 没建库不算损坏
            try:
                conn = sqlite3.connect(str(f))
                try:
                    cur = conn.execute("PRAGMA integrity_check")
                    rows = cur.fetchall()
                    # 单个 OK 或多行全部 OK 才算通过
                    if not rows or any(r and str(r[0]).strip().lower() != "ok" for r in rows):
                        conn.close()
                        return False
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                return False
        return True

    # ---------- 启动前三检 ----------
    def ensure(self, group: str) -> tuple[str, str]:
        """返回 (active_path, action)，action = used_active|restored_backup|created_new|quarantined_active_then_new"""
        d = self.group_dirs(group)
        d["base"].mkdir(parents=True, exist_ok=True)
        d["quarantine"].mkdir(exist_ok=True)

        active = d["active"]
        if active.exists() and self.integrity_ok(str(active)):
            _write_user_js(active)
            return str(active), "used_active"

        # active 损坏或不存在：先归档
        action_tail = ""
        if active.exists():
            ts = time.strftime("%Y%m%d_%H%M%S")
            dst = d["quarantine"] / f"active_{ts}"
            try:
                shutil.move(str(active), str(dst))
                action_tail = "quarantined_active_then_"
            except Exception:
                # 锁还在（残留）也尝试清掉
                try:
                    shutil.rmtree(active, ignore_errors=True)
                    action_tail = "removed_broken_active_then_"
                except Exception:
                    pass

        # 尝试恢复 backup.zip
        backup = d["backup"]
        if backup.exists():
            tmp = active.with_name("active_restore_tmp")
            try:
                if tmp.exists():
                    shutil.rmtree(tmp, ignore_errors=True)
                with zipfile.ZipFile(backup, "r") as z:
                    z.extractall(tmp)
                if self.integrity_ok(str(tmp)):
                    tmp.rename(active)
                    _write_user_js(active)
                    return str(active), action_tail + "restored_backup"
                # 恢复出来的也坏了 → 归档 quarantine
                ts = time.strftime("%Y%m%d_%H%M%S")
                shutil.move(str(tmp), str(d["quarantine"] / f"bad_restore_{ts}"))
            except Exception:
                if tmp.exists():
                    shutil.rmtree(tmp, ignore_errors=True)

        # 新建空 active
        active.mkdir(parents=True, exist_ok=True)
        _write_user_js(active)
        return str(active), action_tail + "created_new"

    # ---------- 快照 ----------
    def snapshot(self, group: str, force: bool = False) -> bool:
        """把 active 打成 backup.zip（正常退出/完成 N 轮时调用）。失败不抛异常。"""
        if not force:
            last = self._last_snap.get(group, 0)
            if time.time() - last < _SNAPSHOT_COOLDOWN_SEC:
                return False
        d = self.group_dirs(group)
        active = d["active"]
        if not active.exists():
            return False
        # 先写到 .tmp，写完再 rename，避免异常 kill 时覆盖 backup
        tmp_backup = d["base"] / "backup.zip.tmp"
        try:
            if tmp_backup.exists():
                tmp_backup.unlink()
            with zipfile.ZipFile(tmp_backup, "w", zipfile.ZIP_DEFLATED) as z:
                for f in active.rglob("*"):
                    if f.is_file():
                        try:
                            z.write(f, f.relative_to(active))
                        except Exception:
                            pass  # 打开中的 lock 文件跳过即可
            tmp_backup.replace(d["backup"])
            self._last_snap[group] = time.time()
            return True
        except Exception:
            try:
                if tmp_backup.exists():
                    tmp_backup.unlink()
            except Exception:
                pass
            return False


def default_manager() -> ProfileManager:
    """默认把 profiles/ 放在仓库根，与 settings.yaml 中 ./ff_profile_* 同级兼容。
    pool.py 会：每个 group 通过 ProfileManager(group) 拿到 active 路径，
    然后把 settings 里原来的 profile: ./xxx 作为 fallback 兼容（用户不改 YAML 也能跑）。"""
    return ProfileManager(Path(__file__).resolve().parent.parent / "profiles")
