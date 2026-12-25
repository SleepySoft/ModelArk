#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ModelArk 监控台 —— 本地 Web UI（只读，不修改任何归档状态）

用法：
    .venv\\Scripts\\python.exe archive.py ui            # 启动并打开浏览器 http://127.0.0.1:8765/
    .venv\\Scripts\\python.exe archive.py ui --no-open  # 只启动服务
    .venv\\Scripts\\python.exe archive.py ui --port 9000

只依赖 Python 标准库 + 项目里的 archive.py（复用其清单加载与本地状态识别）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import archive as ark

GB = 1024 ** 3
MB = 1024 ** 2
CST = timezone(timedelta(hours=8))
HERE = Path(__file__).resolve().parent

BAR_RX = re.compile(
    r'^\[#(?P<id>\w+)\s+(?P<done>[\d.]+[KMGTP]?i?B)/(?P<total>[\d.]+[KMGTP]?i?B)'
    r'(?:\((?P<pct>\d+)%\))?\s+CN:(?P<cn>\d+)\s+DL:(?P<dl>[\d.]+[KMGTP]?i?B)'
    r'(?:\s+ETA:(?P<eta>[^\]]+))?\]'
)
_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4,
          "kB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3}


def _parse_bytes(s: str) -> float:
    m = re.match(r"\s*([\d.]+)\s*([KMGTP]?i?B)", s or "")
    if not m:
        return 0.0
    return float(m.group(1)) * _UNITS.get(m.group(2), 1)


def _read_tail(p: Path, nbytes: int = 400_000) -> str:
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            data = f.read()
        return data.decode("utf-8", errors="replace")
    except Exception:
        return ""


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    if m:
        return f"{m}分{s}秒"
    return f"{s}秒"


def _latest_sync_log(reports: Path):
    try:
        logs = [p for p in reports.glob("sync_tier*.log") if not p.name.endswith(".err.log")]
        logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return logs[0] if logs else None
    except Exception:
        return None


def _tier_from_log(logfile: Path | None) -> int:
    if logfile is not None:
        m = re.search(r"sync_tier(\d+)", logfile.name)
        if m:
            return int(m.group(1))
    return 1


def _scope_from_log(logfile: Path | None):
    """从日志首行读本轮 sync 的筛选条件（档位 / 分类 / 仅）。老日志没有筛选信息时退化为 (档位, None, None)。"""
    tier = _tier_from_log(logfile)
    cat_filter = None
    only_filter = None
    if logfile is not None:
        try:
            with open(logfile, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(4000)
            m = re.search(r"分类=([A-Za-z0-9_\-]+)", head)
            if m:
                cat_filter = m.group(1)
            m = re.search(r"仅=([^；\r\n]+)", head)
            if m:
                only_filter = m.group(1).strip()
        except OSError:
            pass
    return tier, cat_filter, only_filter


STAGE_RX = re.compile(r"^\[(开始|跳过|完成|失败|更新|空间|磁带|选配)\]\s+(\S+)")


def _current_stage(logfile: Path | None):
    """看日志里最后一个 [开始] 之后有没有出现 [完成]/[跳过] 等结束行；有则说明当前正在处理该来源。"""
    if logfile is None:
        return None
    try:
        tail = _read_tail(logfile, 200_000)
    except Exception:
        return None
    cur = None
    for ln in tail.splitlines():
        m = STAGE_RX.match(ln.strip())
        if not m:
            continue
        cur = m.group(2) if m.group(1) == "开始" else None
    return cur


def restart_sync(monitor: "Monitor", tier: int | None = None, category: str | None = None,
                 only: str | None = None, reason: str = "手动点击") -> dict:
    """停掉当前 sync/aria2 并用全新连接重启（换节点后让下载立即恢复）。已有的 .aria2 分片保留，自动续传。
    重启时沿用最近一轮日志开头的筛选条件（例如 tier4 的 --category uncensored），否则会退化成整档下载。"""
    reports = ark.reports_dir(monitor.cat)
    last = _latest_sync_log(reports)
    log_tier, log_cat, log_only = _scope_from_log(last)
    if tier is None:
        tier = log_tier
    if int(tier) == int(log_tier):
        if category is None:
            category = log_cat
        if only is None:
            only = log_only
    # 先只杀 sync 的 Python 进程：aria2 通过 --stop-with-process 感知父进程退出后会自己收尾并保存 .aria2 断点；
    # 直接 force-kill aria2 会丢掉自上次自动保存以来最多 10 秒的进度。之后再兜底清理残留。
    ps = (
        "$s = Get-CimInstance Win32_Process | Where-Object { "
        "$_.CommandLine -match 'archive\\.py\\s+sync' -and $_.Name -match 'python' }; "
        "$s | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
        "for ($i = 0; $i -lt 12; $i++) { Start-Sleep -Milliseconds 500; "
        "if (-not (Get-Process aria2c -ErrorAction SilentlyContinue)) { break } }; "
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.CommandLine -match 'archive\\.py\\s+sync' -or $_.Name -eq 'aria2c.exe' "
        "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
    time.sleep(1.0)
    lock = HERE / ark.LOCK_NAME
    try:
        if lock.exists():
            lock.unlink()
    except OSError:
        pass
    date = datetime.now(CST).strftime("%Y%m%d")
    base = f"sync_tier{tier}_{date}"
    cand, n = f"{base}.log", 0
    while (reports / cand).exists():
        n += 1
        cand = f"{base}_{chr(ord('a') + n - 1)}.log"
        if n > 26:
            cand = f"{base}_{datetime.now(CST).strftime('%H%M%S')}.log"
            break
    out, err = reports / cand, reports / cand.replace(".log", ".err.log")
    flags = 0
    for name in ("CREATE_NO_WINDOW", "DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP"):
        flags |= getattr(subprocess, name, 0)
    fo = open(out, "wb")
    fe = open(err, "wb")
    cmd = [sys.executable, str(HERE / "archive.py"), "sync", "--tier", str(tier)]
    if category:
        cmd += ["--category", str(category)]
    if only:
        cmd += ["--only", str(only)]
    try:
        p = subprocess.Popen(
            cmd,
            cwd=str(HERE), stdin=subprocess.DEVNULL, stdout=fo, stderr=fe,
            creationflags=flags, close_fds=True,
        )
    finally:
        fo.close()
        fe.close()
    scope_txt = f"--tier {tier}" + (f" --category {category}" if category else "") + (f" --only {only}" if only else "")
    msg = f"{reason}：已重启 sync {scope_txt}（PID {p.pid}，日志 {cand}）"
    monitor.last_action = {"ts": time.time(), "text": msg}
    return {"ok": True, "pid": p.pid, "tier": tier, "category": category, "log": cand, "message": msg}


def _run_ended_with_no_space(logfile: Path) -> bool:
    """这一轮 sync 是否正常跑完（有 '汇总:' 行）且其中有 no_space 跳过。"""
    try:
        tail = _read_tail(logfile, 12000)
    except Exception:
        return False
    if "汇总:" not in tail:
        return False
    last_sum = tail.rsplit("汇总:", 1)[-1]
    return "no_space=" in last_sum


def watchdog_loop(monitor: "Monitor"):
    """后台看门狗（每 20 秒）：
    1) sync 活着但最新日志 >240 秒无更新（换节点后连接卡死 / 回退空转）→ 自动重启 sync；
    2) 上一轮 sync 因磁盘空间不足（no_space）跳过一部分来源而结束，之后空间被释放
       （例如删掉 cuts\\<卷名> 目录）→ 自动重新拉起同一档位，补下被跳过的来源。"""
    while True:
        time.sleep(20)
        try:
            lock_file = HERE / ark.LOCK_NAME
            reports = ark.reports_dir(monitor.cat)
            if not lock_file.exists():
                # ---- 空间腾出后的自动续下 ----
                logfile = _latest_sync_log(reports)
                if (logfile is not None and logfile.name not in monitor._space_resume_done
                        and _run_ended_with_no_space(logfile)):
                    try:
                        free_b = shutil.disk_usage(str(monitor.root)).free
                    except Exception:
                        free_b = 0
                    min_free_b = int(float((monitor.cat.get("settings") or {}).get("min_free_gb", 300)) * GB)
                    last_free = getattr(monitor, "_last_space_resume_free", None)
                    grew = last_free is None or free_b >= last_free + 50 * GB
                    if free_b >= min_free_b + 100 * GB and grew:
                        monitor._space_resume_done.add(logfile.name)
                        monitor._last_space_resume_free = free_b
                        restart_sync(monitor, tier=_tier_from_log(logfile),
                                     reason=f"空间已释放（剩余 {free_b / GB:.0f} GB），自动续下")
                continue
            try:
                lock = json.loads(lock_file.read_text(encoding="utf-8"))
                pid = int(lock.get("pid", 0))
            except Exception:
                continue
            if not pid or not ark.pid_alive(pid):
                # 锁里的 pid 已经死了：上一轮 sync 是被外部干掉的（正常跑完会释放锁）。
                # 以前这里直接 continue —— 陈旧锁一直挂在那儿，看门狗从此什么都不做，
                # 结果就是「夜里被杀 → 挂到早上」。现在自动清锁续下；10 分钟内只拉起一次，防止重启风暴。
                last_ts = float((monitor.last_action or {}).get("ts") or 0)
                if time.time() - last_ts >= 600:
                    logfile = _latest_sync_log(reports)
                    if logfile is not None:
                        try:
                            restart_sync(monitor, tier=_tier_from_log(logfile),
                                         reason=f"看门狗（sync 进程 {pid or '?'} 已不在，自动续下）")
                        except Exception as ex:
                            monitor.last_action = {"ts": time.time(),
                                                   "text": f"看门狗自动续下失败: {type(ex).__name__}: {ex}"}
                continue
            # 锁刚写入（<120 秒）：可能刚启动或正在执行 cut，先不动
            try:
                if time.time() - lock_file.stat().st_mtime < 120:
                    continue
            except OSError:
                continue
            logfile = _latest_sync_log(ark.reports_dir(monitor.cat))
            if logfile is None:
                continue
            age = time.time() - logfile.stat().st_mtime
            if age > 240:
                restart_sync(monitor, reason=f"看门狗（日志已 {int(age)} 秒无更新，自动重连）")
        except Exception as ex:
            monitor.last_action = {"ts": time.time(), "text": f"看门狗异常: {type(ex).__name__}: {ex}"}


class Monitor:
    """按需计算一次快照（供 /api/state 使用），并保存历史采样点。"""

    def __init__(self, cat: dict, root: Path):
        self.cat = cat
        self.root = root
        self.lock_file = HERE / ark.LOCK_NAME
        self.history: list = []          # [[ts, aria2_mb_s, disk_mb_s]]
        self._prev_free = None
        self._prev_ts = None
        self.cats_cn = getattr(ark, "CATEGORY_CN", {})
        self.status_cn = getattr(ark, "STATUS_CN", {})
        self.last_action = None          # 最近一次操作/看门狗动作（给前端展示）
        self._stage = {"label": None, "ts": None}   # 当前正在处理的来源（来自日志 [开始] 行）
        self._space_resume_done: set = set()   # 已经为哪些日志做过"空间释放后自动续下"，避免重复拉起

    # ---------- 动态快照 ----------
    def build_state(self) -> dict:
        cat, root = self.cat, self.root
        now = time.time()

        rows = []
        led = ark.load_ledger()
        for e in cat["models"]:
            for s in e.get("sources", []):
                d = ark.source_path(root, e, s)
                st, m, missing, actual = ark.local_state(d)
                tm = ark.tape_mark(led, e, s)
                if tm and st != "COMPLETE":
                    st = "TAPE"
                    actual = int(tm.get("bytes") or 0)
                sm = None if tm else ark.stash_mark(led, e, s)
                if sm and st != "COMPLETE":
                    st = "STASH"
                    actual = int(sm.get("bytes") or 0)
                downloaded_at = (m or {}).get("downloaded_at") or ""
                dl_ts = 0.0
                if downloaded_at:
                    try:
                        dl_ts = datetime.strptime(downloaded_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST).timestamp()
                    except Exception:
                        dl_ts = 0.0
                rows.append({
                    "key": e.get("key"), "name": e.get("name"), "category": e.get("category"),
                    "tier": int(e.get("tier", 99)), "source": s.get("id"), "site": s.get("site", "hf"),
                    "repo": s.get("repo"), "role": s.get("role"),
                    "approx_gb": float(s.get("approx_gb") or 0),
                    "optional": bool(s.get("optional")),
                    "state": st, "actual": actual, "dir": str(d),
                    "downloaded_at": downloaded_at, "dl_ts": dl_ts,
                    "missing": len(missing) if missing else 0,
                    "tape_cut": (tm or {}).get("cut") if tm else None,
                    "stash_at": (sm or {}).get("at") if sm else None,
                })

        DONE = ("COMPLETE", "TAPE", "STASH")
        complete = [r for r in rows if r["state"] == "COMPLETE"]
        tape = [r for r in rows if r["state"] == "TAPE"]
        stash = [r for r in rows if r["state"] == "STASH"]
        partial = [r for r in rows if r["state"] in ("INCOMPLETE", "UNMARKED")]
        done_bytes = sum(r["actual"] for r in complete)
        tape_bytes = sum(r["actual"] for r in tape)
        stash_bytes = sum(r["actual"] for r in stash)

        # 当前未完成的目录（有数据写进来过 / 正在下的）
        incomplete = []
        for r in partial:
            d = Path(r["dir"])
            if d.exists() and any(d.iterdir()):
                try:
                    size = ark.dir_bytes(d)
                except Exception:
                    size = r["actual"]
                newest = 0.0
                for f in d.rglob("*"):
                    try:
                        if f.is_file() and f.name != ark.STATE_NAME:
                            mt = f.stat().st_mtime
                            if mt > newest:
                                newest = mt
                    except OSError:
                        pass
                incomplete.append({
                    "key": r["key"], "source": r["source"], "category": r["category"],
                    "dir_bytes_gb": round(size / GB, 2), "approx_gb": round(r["approx_gb"], 2),
                    "last_write_ts": newest, "state": r["state"],
                })
        incomplete.sort(key=lambda x: -x["last_write_ts"])

        # 档位汇总
        tiers = []
        for T in (1, 2, 3, 4):
            # 1–3 档是累进关系（tier ≤ T）；4 档（破甲）是独立分类，只统计 tier == 4
            if T == 4:
                sub = [r for r in rows if r["tier"] == 4 and not r["optional"]]
            else:
                sub = [r for r in rows if r["tier"] <= T and not r["optional"]]
            est = sum(r["approx_gb"] for r in sub)
            done_est = sum(r["approx_gb"] for r in sub if r["state"] in DONE)
            done_src = sum(1 for r in sub if r["state"] in DONE)
            done_b = sum(r["actual"] for r in sub if r["state"] in DONE)
            if sub and done_src >= len(sub):
                pct = 100.0          # 来源全部完成即 100%（实际体积可能比清单估算少几 GB）
            else:
                pct = round(done_b / GB / est * 100, 1) if est else 0.0
            tiers.append({
                "tier": T, "sources": len(sub), "done_sources": done_src,
                "est_gb": round(est, 1), "done_gb": round(done_b / GB, 2),
                "pending_est_gb": round(max(0.0, est - done_est), 1),
                "pct": min(pct, 100.0),
            })

        # 排队（未完成的来源，按清单顺序；只列当前 sync 档位真正会下载的来源）
        _lf = _latest_sync_log(ark.reports_dir(cat))
        run_tier, run_cat, run_only = _scope_from_log(_lf) if _lf is not None else (1, None, None)
        only_set = {x.strip() for x in str(run_only).split(",") if x.strip()} if run_only else None
        queue = []
        for r in rows:
            if only_set is not None and r["key"] not in only_set and f"{r['key']}/{r['source']}" not in only_set:
                continue
            if (r["tier"] <= run_tier and (not run_cat or r["category"] == run_cat)
                    and r["state"] not in DONE and not r["optional"]):
                queue.append({
                    "key": r["key"], "name": r["name"], "source": r["source"], "category": r["category"],
                    "tier": r["tier"], "approx_gb": round(r["approx_gb"], 2), "repo": r["repo"],
                    "site": r["site"], "state": r["state"],
                })

        # 最近完成
        recent = sorted(complete, key=lambda r: r["dl_ts"] or 0, reverse=True)[:10]
        recent_out = [{
            "key": r["key"], "name": r["name"], "source": r["source"], "category": r["category"],
            "site": r["site"], "gb": round(r["actual"] / GB, 2), "time": r["downloaded_at"] or "",
            "time_ts": r["dl_ts"],
        } for r in recent]

        # 锁 / 进程
        lock = None
        running = False
        if self.lock_file.exists():
            try:
                lock = json.loads(self.lock_file.read_text(encoding="utf-8"))
                pid = int(lock.get("pid", 0))
                running = ark.pid_alive(pid) if pid else False
            except Exception:
                lock = None
        lock_out = None
        if lock:
            started_ts = 0.0
            try:
                started_ts = datetime.strptime(lock.get("started", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST).timestamp()
            except Exception:
                pass
            lock_out = {"pid": lock.get("pid"), "started": lock.get("started"),
                        "started_ts": started_ts,
                        "uptime": _fmt_dur(now - started_ts) if started_ts else ""}

        # 磁盘
        try:
            du = shutil.disk_usage(str(root))
            free_gb, total_gb = du.free / GB, du.total / GB
        except Exception:
            free_gb, total_gb = 0.0, 0.0

        # 最新日志 & aria2 进度
        log_dir = ark.reports_dir(cat)
        logfile = _latest_sync_log(log_dir)
        jobs = []
        log_age = None
        log_name = ""
        if logfile is not None:
            log_name = logfile.name
            try:
                log_age = max(0.0, now - logfile.stat().st_mtime)
            except Exception:
                log_age = None
            jobs = self._parse_jobs(logfile)
            if not running:
                # sync 已退出：日志里残留的最后一条进度快照（100% 时 1MB/s 之类）不是在下载
                jobs = []

        # 当前正在处理的来源（日志最后一个 [开始] 行的标签；完成后自动清空）
        cur_stage = _current_stage(logfile) if logfile is not None else None
        if cur_stage != self._stage.get("label"):
            self._stage = {"label": cur_stage, "ts": now if cur_stage else None}
        stage_site = None
        if cur_stage:
            for r in rows:
                if f"{r['key']}/{r['source']}" == cur_stage:
                    stage_site = r["site"]
                    break
        stage_out = {"label": cur_stage, "site": stage_site,
                     "elapsed": round(now - self._stage["ts"], 1) if (cur_stage and self._stage.get("ts")) else None}

        for j in jobs:
            j["done_mb"] = round(j["done"] / MB, 1)
            j["total_gb"] = round(j["total"] / GB, 2)
            j["done_gb"] = round(j["done"] / GB, 2)
            j["dl_mb_s"] = round(j["dl"] / MB, 2)
            j.pop("done", None)
            j.pop("total", None)
            j.pop("dl", None)
        aria2_mb = round(sum(j["dl_mb_s"] for j in jobs), 2)

        # 速度采样（磁盘余量下降速率，受其他 IO 轻微影响）
        disk_mb = None
        try:
            cur_free = du.free
            if self._prev_free is not None and self._prev_ts is not None:
                dt = now - self._prev_ts
                if dt > 0.5:
                    disk_mb = max(0.0, (self._prev_free - cur_free) / MB / dt)
            self._prev_free = cur_free
            self._prev_ts = now
        except Exception:
            pass
        self.history.append([round(now, 1), aria2_mb, round(disk_mb or 0.0, 2)])
        if len(self.history) > 900:
            self.history = self.history[-900:]

        # 最近日志事件（完成/失败/ERROR）
        events = self._parse_events(logfile) if logfile is not None else []

        return {
            "now": now,
            "root": str(root),
            "running": running,
            "lock": lock_out,
            "action": self.last_action,
            "disk": {"free_gb": round(free_gb, 2), "total_gb": round(total_gb, 2),
                     "used_pct": round((1 - free_gb / total_gb) * 100, 1) if total_gb else 0},
            "summary": {
                "entries": len(cat["models"]),
                "sources": len(rows),
                "complete_sources": len(complete),
                "complete_gb": round(done_bytes / GB, 2),
                "tape_sources": len(tape),
                "tape_gb": round(tape_bytes / GB, 2),
                "stash_sources": len(stash),
                "stash_gb": round(stash_bytes / GB, 2),
                "partial_sources": len(partial),
                "partial_dirs": len(incomplete),
            },
            "tiers": tiers,
            "incomplete": incomplete[:6],
            "jobs": jobs,
            "aria2_mb_s": aria2_mb,
            "disk_mb_s": round(disk_mb or 0.0, 2) if disk_mb is not None else None,
            "log": {"name": log_name, "age": round(log_age, 1) if log_age is not None else None,
                    "tier": _tier_from_log(logfile)},
            "recent": recent_out,
            "stage": stage_out,
            "queue": queue[:15],
            "queue_total": len(queue),
            "run_tier": run_tier,
            "run_category": run_cat,
            "events": events,
            "history": self.history[-300:],
        }

    def _parse_jobs(self, logfile: Path) -> list:
        tail = _read_tail(logfile, 500_000)
        lines = tail.splitlines()
        blocks: list = []
        cur: dict = {}
        pend = None
        for ln in lines:
            s = ln.strip()
            if "Download Progress Summary" in s:
                if cur:
                    blocks.append(cur)
                cur = {}
                pend = None
                continue
            m = BAR_RX.match(s)
            if m:
                pend = {
                    "id": m.group("id"),
                    "done": _parse_bytes(m.group("done")),
                    "total": _parse_bytes(m.group("total")),
                    "pct": int(m.group("pct")) if m.group("pct") else 0,
                    "cn": int(m.group("cn")),
                    "dl": _parse_bytes(m.group("dl")),
                    "eta": (m.group("eta") or "").strip(),
                    "file": "",
                }
                continue
            if s.startswith("FILE:") and pend is not None:
                fp = s[5:].strip().replace("\\", "/")
                # 不调用 Path.resolve()：D 盘繁忙时它走 nt._getfinalpathname 每次 ~0.1s，
                # 几十个 FILE 行能让 /api/state 卡十几秒；纯字符串前缀比较足够
                root_s = getattr(self, "_root_s", None)
                if root_s is None:
                    root_s = str(self.root).replace("\\", "/").rstrip("/") + "/"
                    self._root_s = root_s
                rel = fp[len(root_s):] if fp.lower().startswith(root_s.lower()) else fp
                pend["file"] = rel
                cur[pend["id"]] = pend
                pend = None
        if cur:
            blocks.append(cur)
        jobs = blocks[-1] if blocks else {}
        out = list(jobs.values())
        out.sort(key=lambda j: -j["total"])
        return out

    def _parse_events(self, logfile: Path) -> list:
        tail = _read_tail(logfile, 120_000)
        out = []
        for ln in tail.splitlines():
            s = ln.strip()
            m = re.match(r"^\[(完成|失败|空间|更新)\]\s+(.*)$", s)
            if m:
                out.append({"tag": m.group(1), "text": m.group(2)[:200]})
            elif " [ERROR] " in s:
                mm = re.search(r"\[ERROR\]\s+(.*)$", s)
                if mm:
                    out.append({"tag": "错误", "text": mm.group(1)[:160]})
        return out[-12:]

    # ---------- 静态馆藏表 ----------
    def build_catalog(self) -> dict:
        cat, root = self.cat, self.root
        led = ark.load_ledger()
        out = []
        for e in cat["models"]:
            srcs = []
            for s in e.get("sources", []):
                d = ark.source_path(root, e, s)
                st, m, missing, actual = ark.local_state(d)
                tm = ark.tape_mark(led, e, s)
                if tm and st != "COMPLETE":
                    st = "TAPE"
                    actual = int(tm.get("bytes") or 0)
                elif not tm and ark.stash_mark(led, e, s) and st != "COMPLETE":
                    st = "STASH"
                    actual = int(ark.stash_mark(led, e, s).get("bytes") or 0)
                srcs.append({
                    "id": s.get("id"), "site": s.get("site", "hf"), "repo": s.get("repo"),
                    "role": s.get("role"), "approx_gb": s.get("approx_gb"),
                    "state": st, "actual_gb": round(actual / GB, 2),
                    "downloaded_at": (m or {}).get("downloaded_at", ""),
                    "tape_cut": (tm or {}).get("cut") if tm else None,
                })
            out.append({
                "key": e.get("key"), "name": e.get("name"), "category": e.get("category"),
                "category_cn": self.cats_cn.get(e.get("category"), e.get("category")),
                "tier": e.get("tier"), "license": e.get("license"), "tags": e.get("tags") or [],
                "about": " ".join(str(e.get("about", "")).split()),
                "sources": srcs,
            })
        return {"entries": out, "category_cn": self.cats_cn}


# --------------------------------------------------------------------------- #
# 前端页面（单文件内联）
# --------------------------------------------------------------------------- #
PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ModelArk 模型方舟 · 监控台</title>
<style>
:root{
  --bg:#0d1117; --panel:#161b22; --panel2:#1c2330; --line:#2b3442; --txt:#e6edf3;
  --mut:#8b98a9; --acc:#58a6ff; --ok:#3fb950; --warn:#d29922; --bad:#f85149; --pur:#bc8cff;
}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 600px at 70% -10%,#132033 0%,var(--bg) 60%) no-repeat var(--bg);
     color:var(--txt);font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",system-ui,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:14px 22px;border-bottom:1px solid var(--line);
       background:rgba(13,17,23,.85);backdrop-filter:blur(6px);position:sticky;top:0;z-index:5;flex-wrap:wrap}
h1{font-size:18px;margin:0;letter-spacing:.5px}
h1 span{color:var(--acc)}
.pill{padding:3px 10px;border-radius:999px;font-size:12px;border:1px solid var(--line);background:var(--panel)}
.pill.run{color:var(--ok);border-color:#1f4d2b;background:#0e2a17}
.pill.stop{color:var(--mut)}
.pill.err{color:var(--bad);border-color:#5c2320;background:#2a1214}
.spacer{flex:1}
.small{color:var(--mut);font-size:12px}
main{padding:18px 22px 60px;max-width:1500px;margin:0 auto}
.grid{display:grid;gap:14px}
.cards{grid-template-columns:repeat(auto-fit,minmax(230px,1fr))}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.card .k{font-size:12px;color:var(--mut)}
.card .v{font-size:26px;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}
.card .s{font-size:12px;color:var(--mut);margin-top:4px}
.bar{height:8px;background:#0b1017;border-radius:6px;overflow:hidden;margin-top:8px;display:flex}
.bar>i{display:block;height:100%}
.bar .done{background:linear-gradient(90deg,#2ea043,#3fb950)}
.bar .part{background:repeating-linear-gradient(45deg,#9e6a03,#d29922 6px,#9e6a03 12px)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-top:14px}
.panel h2{font-size:14px;margin:0 0 10px;color:var(--acc);font-weight:600;letter-spacing:.4px}
.cols{display:grid;gap:14px;grid-template-columns:1.25fr 1fr}
@media(max-width:1000px){.cols{grid-template-columns:1fr}}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle}
th{color:var(--mut);font-weight:500;font-size:12px}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.job{display:grid;grid-template-columns:minmax(0,1fr) 220px 90px 90px;gap:10px;align-items:center;padding:8px 0;border-bottom:1px solid var(--line)}
.job:last-child{border-bottom:0}
.job .fn{font-family:ui-monospace,Consolas,monospace;font-size:12px;word-break:break-all}
.tag{display:inline-block;padding:1px 6px;border-radius:5px;font-size:11px;border:1px solid var(--line);margin-right:4px;white-space:nowrap}
.tag.ok{color:var(--ok);border-color:#1f4d2b}
.tag.no{color:var(--mut)}
.tag.part{color:var(--warn);border-color:#5c4400}
.tag.t1{color:var(--acc);border-color:#1f3a5f}
.tag.t2{color:var(--pur);border-color:#4b3a6b}
.tag.t3{color:var(--mut)}
.tag.tape{color:var(--pur);border-color:#4b3a6b}
.tag.ms{color:#7ee787;border-color:#1f4d2b}
.tag.hf{color:#e3b341;border-color:#5c4400}
.list{max-height:330px;overflow:auto}
.list .row{display:flex;justify-content:space-between;gap:10px;padding:5px 0;border-bottom:1px dashed var(--line);font-size:13px}
.list .row:last-child{border-bottom:0}
svg.spark{width:100%;height:70px;display:block}
input[type=text]{background:#0b1017;border:1px solid var(--line);border-radius:8px;color:var(--txt);
                  padding:6px 10px;outline:none;min-width:220px}
input[type=text]:focus{border-color:var(--acc)}
.btn{background:var(--panel2);border:1px solid var(--line);border-radius:8px;color:var(--txt);
     padding:5px 10px;cursor:pointer;font-size:12px}
.btn:hover{border-color:var(--acc)}
.btn.on{border-color:var(--acc);color:var(--acc)}
.tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px}
.about{color:var(--mut);font-size:12px}
.ellipsis{max-width:520px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.banner{margin-top:14px;padding:10px 14px;border-radius:10px;border:1px solid #5c4400;background:#2a2110;color:#e3b341;font-size:13px}
.hidden{display:none}
code{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#9cdcfe}
</style>
</head>
<body>
<header>
  <h1>⛵ ModelArk <span>模型方舟</span> · 监控台</h1>
  <span id="pill" class="pill">连接中…</span>
  <span id="uptime" class="small"></span>
  <div class="spacer"></div>
  <span id="clock" class="small"></span>
  <button class="btn" onclick="refresh()">立即刷新</button>
  <button class="btn" id="restartBtn" onclick="restartSync()" title="杀掉当前 sync 与 aria2，用新连接重新开始下载（已下载分片保留，自动续传）" style="border-color:#238636;color:#7ee787">↻ 重启下载</button>
</header>
<main>
  <div id="banner" class="banner hidden"></div>
  <div id="actMsg" class="small" style="color:#7ee787;margin:-4px 0 8px"></div>

  <section class="grid cards" id="cards"></section>

  <div class="cols" style="margin-top:14px">
    <section class="panel" style="margin-top:0">
      <h2>正在下载（aria2 实时）</h2>
      <div id="jobs"></div>
    </section>
    <section class="panel" style="margin-top:0">
      <h2>下载速度曲线（近 10 分钟，MB/s）</h2>
      <div id="chart"></div>
      <div class="small" id="chartLegend"></div>
    </section>
  </div>

  <section class="panel">
    <h2>档位进度</h2>
    <div id="tiers"></div>
  </section>

  <div class="cols">
    <section class="panel" style="margin-top:0">
      <h2>刚完成的来源</h2>
      <div class="list" id="recent"></div>
    </section>
    <section class="panel" style="margin-top:0">
      <h2 id="queueTitle">接下来要下的（按清单顺序）</h2>
      <div class="list" id="queue"></div>
    </section>
  </div>

  <section class="panel">
    <h2>日志事件（最近）</h2>
    <div class="list" id="events" style="max-height:160px"></div>
  </section>

  <section class="panel">
    <h2>馆藏清单（catalog.yaml）</h2>
    <div class="tools">
      <input type="text" id="q" placeholder="搜索 key / 名称 / 仓库 / 标签…" oninput="renderCatalog()">
      <button class="btn on" data-f="all" onclick="setFilter(this,'all')">全部</button>
      <button class="btn" data-f="t1" onclick="setFilter(this,'t1')">档位1</button>
      <button class="btn" data-f="t2" onclick="setFilter(this,'t2')">档位2</button>
      <button class="btn" data-f="t3" onclick="setFilter(this,'t3')">档位3</button>
      <button class="btn" data-f="t4" onclick="setFilter(this,'t4')">破甲档</button>
      <button class="btn" data-f="incomplete" onclick="setFilter(this,'incomplete')">未完成</button>
      <span class="small" id="catCount"></span>
    </div>
    <div style="max-height:560px;overflow:auto"><table id="catalog"></table></div>
  </section>
</main>

<script>
let STATE = null, CATALOG = null, FILTER = 'all';

const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtGB = x => (x == null ? '-' : (Math.round(x*100)/100).toFixed(1));
const fmt2 = x => (Math.round(x*100)/100).toFixed(2);
const timeStr = ts => ts ? new Date(ts*1000).toLocaleTimeString('zh-CN',{hour12:false}) : '';
const dateStr = ts => ts ? new Date(ts*1000).toLocaleString('zh-CN',{hour12:false}) : '';

function stateTag(st){
  if(st === 'COMPLETE') return '<span class="tag ok">已归档</span>';
  if(st === 'TAPE') return '<span class="tag tape">已上磁带</span>';
  if(st === 'STASH') return '<span class="tag tape">已暂存</span>';
  if(st === 'INCOMPLETE') return '<span class="tag part">不完整</span>';
  if(st === 'UNMARKED') return '<span class="tag part">未登记</span>';
  return '<span class="tag no">未下载</span>';
}
function tierTag(t){ return `<span class="tag t${t}">档位${t}</span>`; }
function siteTag(site){
  if(site === 'modelscope') return '<span class="tag ms" title="魔搭 ModelScope · 国内直连，不走代理">魔搭·国内</span>';
  if(site === 'hf') return '<span class="tag hf" title="Hugging Face · 需要代理">HF·代理</span>';
  return `<span class="tag no">${esc(site || '?')}</span>`;
}

async function refresh(){
  try{
    const r = await fetch('/api/state', {cache:'no-store'});
    if(!r.ok) throw new Error('HTTP '+r.status);
    STATE = await r.json();
    render();
  }catch(e){
    $('pill').textContent = '服务断开：' + e.message;
    $('pill').className = 'pill err';
  }
}

async function restartSync(){
  if(!confirm('停止当前的 sync 与 aria2 进程，并用新连接重新开始下载？\n已下载的分片会保留并自动续传。')) return;
  const btn = $('restartBtn');
  btn.disabled = true; btn.textContent = '重启中…';
  try{
    const tier = (STATE && STATE.log && STATE.log.tier) || 1;
    const r = await fetch('/api/restart', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({tier})});
    const j = await r.json();
    if(j.ok){ $('actMsg').textContent = j.message; }
    else { alert('重启失败：' + (j.error || '未知错误')); }
    setTimeout(refresh, 1200);
  }catch(e){
    alert('重启失败：' + e.message);
  }finally{
    btn.disabled = false; btn.textContent = '↻ 重启下载';
  }
}

function render(){
  const s = STATE;
  // ---- 顶部 ----
  const pill = $('pill');
  if(s.running){
    pill.textContent = `下载中 · PID ${s.lock.pid}`;
    pill.className = 'pill run';
    $('uptime').textContent = `已运行 ${s.lock.uptime}（自 ${s.lock.started}）`;
  }else{
    pill.textContent = '同步进程未运行';
    pill.className = 'pill stop';
    $('uptime').textContent = '';
  }
  $('clock').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN',{hour12:false});
  if(s.action && s.action.text){
    $('actMsg').textContent = `最近操作（${timeStr(s.action.ts)}）：${s.action.text}`;
  }

  // ---- 提示条 ----
  const b = $('banner');
  let warn = '';
  if(s.running && s.jobs.length === 0){
    if(s.log.age != null && s.log.age > 120) warn = `同步进程在运行，但 aria2 已 ${Math.round(s.log.age)} 秒没有输出进度 —— 可能卡在 huggingface_hub 回退下载或正在等待网络恢复（日志：${s.log.name}）。`;
    else if(s.stage && s.stage.label) warn = `正在处理 ${s.stage.label}（已 ${Math.round(s.stage.elapsed||0)} 秒）：获取文件清单 / 校验本地分片 / 启动 aria2…`;
    else warn = '正在准备任务…（刚启动或切换文件）';
  }
  if(s.running && s.jobs.length && s.aria2_mb_s < 0.3) warn = `aria2 报告的总速度只有 ${s.aria2_mb_s} MB/s，偏慢，可考虑在 Clash 里换节点。`;
  b.className = warn ? 'banner' : 'banner hidden';
  b.textContent = warn;

  // ---- 概览卡片 ----
  const TIER_CN = ['', '精简档', '推荐档', '全量档', '破甲档'];
  const rt = s.run_tier || 1;
  const tc = s.tiers[Math.max(0, Math.min(4, rt) - 1)] || s.tiers[0];
  const speed = s.aria2_mb_s;
  const cards = [
    {k:'已归档', v:`${fmtGB(s.summary.complete_gb)} GB`,
     s:`${s.summary.complete_sources} / ${s.summary.sources} 个来源  ·  ${s.summary.entries} 个条目`
       + (s.summary.tape_sources ? `  ·  已上磁带 ${s.summary.tape_sources} 个（${fmtGB(s.summary.tape_gb)} GB）` : '')
       + (s.summary.stash_sources ? `  ·  已暂存移出 ${s.summary.stash_sources} 个（${fmtGB(s.summary.stash_gb)} GB）` : ''),
     bar:((s.summary.complete_sources+s.summary.tape_sources+s.summary.stash_sources)/s.summary.sources*100)},
    {k:`当前档位 ${rt}（${TIER_CN[rt] || ''}）进度`, v:`${tc.pct}%`,
     s:`已归档 ${fmtGB(tc.done_gb)} GB / 估算 ${fmtGB(tc.est_gb)} GB  ·  还差约 ${fmtGB(tc.pending_est_gb)} GB（${tc.sources-tc.done_sources} 个来源）`, bar:tc.pct},
    {k:'当前下载速度（aria2 合计）', v:`${fmt2(speed)} MB/s`,
     s: s.jobs.length ? `${s.jobs.length} 个文件并行下载中` : '空闲', bar:null},
    {k:'D 盘剩余空间', v:`${fmtGB(s.disk.free_gb)} GB`,
     s:`总 ${fmtGB(s.disk.total_gb)} GB · 已用 ${s.disk.used_pct}%`, bar:100-s.disk.used_pct},
  ];
  $('cards').innerHTML = cards.map(c=>`
    <div class="card">
      <div class="k">${esc(c.k)}</div>
      <div class="v">${esc(c.v)}</div>
      ${c.bar!=null?`<div class="bar"><i class="done" style="width:${Math.min(100,Math.max(0,c.bar))}%"></i></div>`:''}
      <div class="s">${esc(c.s)}</div>
    </div>`).join('');

  // ---- 进行中的任务 ----
  if(s.jobs.length){
    $('jobs').innerHTML = s.jobs.map(j=>`
      <div class="job">
        <div class="fn">${esc(j.file || j.id)}</div>
        <div class="bar"><i class="done" style="width:${j.pct}%"></i></div>
        <div class="num">${j.pct}%  ·  ${fmt2(j.done_gb)}/${j.total_gb} GB</div>
        <div class="num">${fmt2(j.dl_mb_s)} MB/s</div>
      </div>`).join('');
  }else if(s.running && s.stage && s.stage.label){
    $('jobs').innerHTML = `<div class="small">正在处理 <b>${esc(s.stage.label)}</b> ${siteTag(s.stage.site)}（已 ${Math.round(s.stage.elapsed||0)} 秒）：获取文件清单 / 校验本地分片 / 下载中…，有进度后会在这里显示进度条。</div>`;
  }else{
    $('jobs').innerHTML = '<div class="small">当前没有 aria2 任务在跑。</div>';
  }

  // ---- 速度曲线 ----
  renderChart(s.history || []);

  // ---- 档位 ----
  $('tiers').innerHTML = s.tiers.map(t=>`
    <div style="margin:6px 0 12px">
      <div style="display:flex;justify-content:space-between;font-size:13px">
        <span>${['','① 精简档（tier ≤ 1）','② 推荐档（tier ≤ 2）','③ 全量档（tier ≤ 3）','④ 破甲档（仅 tier = 4，独立）'][t.tier]}${t.tier === rt ? ' <span class="tag ok">当前 sync</span>' : ''}</span>
        <span class="small">${t.done_sources}/${t.sources} 来源 · ${fmtGB(t.done_gb)} / 约 ${fmtGB(t.est_gb)} GB · ${t.pct}%</span>
      </div>
      <div class="bar"><i class="done" style="width:${Math.min(100,t.pct)}%"></i></div>
    </div>`).join('');

  // ---- 最近完成 ----
  $('recent').innerHTML = s.recent.length ? s.recent.map(r=>`
    <div class="row">
      <span><b>${esc(r.key)}</b> <span class="tag no">${esc(r.source)}</span> ${siteTag(r.site)}</span>
      <span class="num">${fmt2(r.gb)} GB <span class="small">${esc(r.time)}</span></span>
    </div>`).join('') : '<div class="small">暂无</div>';

  // ---- 队列 ----
  const qt = $('queueTitle');
  if(qt) qt.textContent = `接下来要下的（档位 ≤${s.run_tier || 1}${s.run_category ? ' · 分类 ' + s.run_category : ''} · 按清单顺序）`;
  $('queue').innerHTML = (s.queue.length ? s.queue.map(q=>`
    <div class="row">
      <span>${tierTag(q.tier)} <b>${esc(q.key)}</b> <span class="tag no">${esc(q.source)}</span> ${siteTag(q.site)}
        ${q.state==='INCOMPLETE'?'<span class="tag part">续传中</span>':''}</span>
      <span class="num small">约 ${fmtGB(q.approx_gb)} GB</span>
    </div>`).join('') : '<div class="small">全部完成 🎉</div>')
    + (s.queue_total > s.queue.length ? `<div class="small" style="margin-top:6px">… 其余 ${s.queue_total - s.queue.length} 个来源</div>` : '');

  // ---- 事件 ----
  $('events').innerHTML = s.events.length ? s.events.slice().reverse().map(ev=>`
    <div class="row"><span>${esc(ev.tag)}</span><span class="small ellipsis" style="max-width:1000px">${esc(ev.text)}</span></div>`).join('')
    : '<div class="small">暂无</div>';
}

function renderChart(hist){
  if(!hist.length){ $('chart').innerHTML = '<div class="small">采样中…</div>'; return; }
  const W=600, H=70, pad=4;
  const vals = hist.map(h=>h[1] || 0);
  const t0 = hist[0][0], t1 = hist[hist.length-1][0] || t0+1;
  const vmax = Math.max(1, ...vals);
  const xs = h => pad + (h[0]-t0)/((t1-t0)||1)*(W-2*pad);
  const ys = v => H - pad - (v/vmax)*(H-2*pad);
  const pts = hist.map(h=>`${xs(h).toFixed(1)},${ys(h[1]||0).toFixed(1)}`).join(' ');
  const last = hist[hist.length-1];
  $('chart').innerHTML = `
    <svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <polyline fill="none" stroke="#58a6ff" stroke-width="1.6" points="${pts}"/>
    </svg>
    <div class="small" style="display:flex;justify-content:space-between">
      <span>峰值 ${fmt2(vmax)} MB/s</span><span>当前 ${fmt2(last[1]||0)} MB/s</span>
    </div>`;
}

// ---- 馆藏表 ----
function setFilter(btn, f){
  FILTER = f;
  document.querySelectorAll('.tools .btn').forEach(b=>b.classList.remove('on'));
  btn.classList.add('on');
  renderCatalog();
}
async function loadCatalog(){
  try{
    const r = await fetch('/api/catalog', {cache:'no-store'});
    CATALOG = await r.json();
    renderCatalog();
  }catch(e){}
}
function renderCatalog(){
  if(!CATALOG) return;
  const q = $('q').value.trim().toLowerCase();
  const rows = CATALOG.entries.filter(e=>{
    if(FILTER === 't1' && !(e.tier <= 1)) return false;
    if(FILTER === 't2' && !(e.tier <= 2)) return false;
    if(FILTER === 't3' && !(e.tier <= 3)) return false;
    if(FILTER === 't4' && e.tier !== 4) return false;
    if(FILTER === 'incomplete' && e.sources.every(s=>s.state === 'COMPLETE' || s.state === 'TAPE' || s.state === 'STASH')) return false;
    if(q){
      const hay = [e.key, e.name, e.license, (e.tags||[]).join(' '), (e.sources||[]).map(s=>s.repo+' '+s.role+' '+(s.site==='modelscope'?'魔搭 国内':'hf 代理')).join(' '), e.about].join(' ').toLowerCase();
      if(!hay.includes(q)) return false;
    }
    return true;
  });
  $('catCount').textContent = `显示 ${rows.length} / ${CATALOG.entries.length} 个条目`;
  const html = [`<thead><tr><th>条目</th><th>分类</th><th>档位</th><th>来源与状态</th><th>体积</th><th>说明</th></tr></thead><tbody>`];
  for(const e of rows){
    const srcs = e.sources.map(s=>`
      <div style="margin:2px 0">${stateTag(s.state)}
        <span class="tag no">${esc(s.id)}</span> ${siteTag(s.site)}
        <span class="small">${esc(s.repo)}</span></div>`).join('');
    const gb = e.sources.filter(s=>s.state==='COMPLETE' || s.state==='TAPE' || s.state==='STASH').reduce((a,s)=>a+s.actual_gb,0);
    html.push(`<tr>
      <td><b>${esc(e.name || e.key)}</b><br><code>${esc(e.key)}</code></td>
      <td class="small">${esc(e.category_cn || e.category)}</td>
      <td>${tierTag(e.tier)}</td>
      <td>${srcs}</td>
      <td class="num">${gb?fmtGB(gb)+' GB':'<span class="small">—</span>'}</td>
      <td class="about" style="max-width:420px">${esc((e.about||'').slice(0,170))}${(e.about||'').length>170?'…':''}</td>
    </tr>`);
  }
  html.push('</tbody>');
  $('catalog').innerHTML = html.join('');
}

setInterval(refresh, 2000);
refresh();
loadCatalog();
setInterval(loadCatalog, 15000);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# HTTP 服务
# --------------------------------------------------------------------------- #
def make_handler(monitor: Monitor):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # 静音
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass

        def do_GET(self):
            path = urlparse(self.path).path
            try:
                if path in ("/", "/index.html"):
                    self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/api/state":
                    data = monitor.build_state()
                    self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                elif path == "/api/catalog":
                    data = monitor.build_catalog()
                    self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain; charset=utf-8")
            except Exception as ex:  # 出错时返回错误信息而不是断开
                msg = json.dumps({"error": f"{type(ex).__name__}: {ex}"}, ensure_ascii=False).encode("utf-8")
                self._send(500, msg, "application/json; charset=utf-8")

        def do_POST(self):
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            try:
                if path == "/api/restart":
                    payload = {}
                    if body:
                        try:
                            payload = json.loads(body.decode("utf-8") or "{}")
                        except Exception:
                            payload = {}
                    tier = payload.get("tier")
                    category = payload.get("category")
                    only = payload.get("only")
                    # only == ""（显式空串）表示清掉上一轮的 --only 范围、按整档继续；省略/None 才沿用日志里的范围
                    only_arg = "" if only == "" else (only or None)
                    res = restart_sync(monitor, tier=int(tier) if tier else None,
                                       category=category or None, only=only_arg, reason="手动点击")
                    self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"),
                               "application/json; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain; charset=utf-8")
            except Exception as ex:
                msg = json.dumps({"ok": False, "error": f"{type(ex).__name__}: {ex}"},
                                 ensure_ascii=False).encode("utf-8")
                self._send(500, msg, "application/json; charset=utf-8")

    return Handler


def serve(cat: dict, root: Path, port: int = 8765, open_browser: bool = True) -> int:
    monitor = Monitor(cat, root)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(monitor))
    except OSError as ex:
        print(f"端口 {port} 无法监听：{ex}")
        return 1
    url = f"http://127.0.0.1:{port}/"
    print(f"ModelArk 监控台已启动：{url}")
    print("按 Ctrl+C 停止。")
    threading.Thread(target=watchdog_loop, args=(monitor,), daemon=True).start()
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalog", default=str(HERE / "catalog.yaml"))
    ap.add_argument("--root", default=None)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true")
    a = ap.parse_args()
    c = ark.load_catalog(Path(a.catalog))
    r = Path(a.root) if a.root else Path(c.get("archive_root") or (HERE / "models"))
    raise SystemExit(serve(c, r, port=a.port, open_browser=not a.no_open))