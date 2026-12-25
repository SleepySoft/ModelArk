#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ModelArk（模型方舟）— 个人 AI 模型档案馆工具

设计思想：
  * catalog.yaml 是唯一的"真相来源"：既是详细索引（这是什么、为什么收、从哪下），
    也是下载规则（下哪些文件、怎么过滤）。以后要加模型、换版本，只改清单。
  * 本脚本只负责：识别清单里的每一项"已下载 / 未下载 / 不完整"，并据此执行下载、校验、记账。

常用命令（在项目目录下执行；Windows 也可用 ark.cmd 包装）：
  python archive.py status
  python archive.py plan  --tier 2
  python archive.py sync  --tier 2
  python archive.py sync  --only qwen3.8-27b
  python archive.py verify --hash
  python archive.py index
  python archive.py scan
"""
from __future__ import annotations

import argparse
import csv
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("缺少 pyyaml，请先执行: .venv\\Scripts\\python.exe -m pip install -r requirements.txt")

SCRIPT_DIR = Path(__file__).resolve().parent
STATE_NAME = "_archive.json"
GB = 1024 ** 3
CST = timezone(timedelta(hours=8))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def now_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def fmt_gb(n: float) -> str:
    return f"{n / GB:,.2f}G"


def load_catalog(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cat = yaml.safe_load(f)
    if not isinstance(cat, dict) or not isinstance(cat.get("models"), list):
        raise SystemExit(f"清单格式不正确或缺少 models 列表: {path}")
    apply_env(cat)
    return cat


def apply_env(cat: dict) -> None:
    cfg = cat.get("settings") or {}
    proxy = cfg.get("proxy")
    if proxy:
        for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            os.environ.setdefault(k, proxy)
    ep = cfg.get("hf_endpoint")
    if ep:
        os.environ["HF_ENDPOINT"] = str(ep)


def archive_root(cat: dict, args) -> Path:
    override = getattr(args, "root", None)
    return Path(override or cat.get("archive_root") or (SCRIPT_DIR / "models"))


def reports_dir(cat: dict) -> Path:
    p = Path(cat.get("reports_dir") or (SCRIPT_DIR / "reports"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def parse_only(v):
    if not v:
        return None
    return {x.strip() for x in str(v).split(",") if x.strip()}


def source_allowed(only, e, s) -> bool:
    """--only 裸 key（或 name）= 整条条目全收；"key/source"（如 glm-5.3-flash/original）= 只挑该来源。"""
    if not only:
        return True
    key, sid = str(e.get("key")), str(s.get("id"))
    for t in only:
        if t in (key, e.get("name")):
            return True
        if "/" in t and t == f"{key}/{sid}":
            return True
    return False


def filter_entries(cat: dict, tier=None, category=None, only=None):
    # only 允许 "key" 或 "key/source"：按 '/' 前段匹配条目；来源级筛选由 source_allowed 做
    keys = {str(t).split("/", 1)[0] for t in only} if only else None
    out = []
    for e in cat["models"]:
        if tier and int(e.get("tier", 99)) > int(tier):
            continue
        if category and e.get("category") != category:
            continue
        if keys and e.get("key") not in keys and e.get("name") not in keys:
            continue
        out.append(e)
    return out


def source_path(root: Path, entry: dict, source: dict) -> Path:
    sid = str(source.get("id") or source.get("repo", "src").replace("/", "__"))
    return root / str(entry["category"]) / str(entry["key"]) / sid


# --------------------------------------------------------------------------- #
# 文件筛选
# --------------------------------------------------------------------------- #
def select_files(paths, source: dict, presets: dict):
    """按 source 的 presets(内置通配) + include(自定义通配) + match(正则) 取并集。"""
    globs = []
    for pname in source.get("presets") or []:
        if pname not in presets:
            raise KeyError(f"未知 preset: {pname}")
        globs += list(presets[pname])
    globs += list(source.get("include") or [])
    rx = source.get("match")
    rx = re.compile(rx) if rx else None
    chosen = set()
    for p in paths:
        if globs and any(fnmatch.fnmatch(p, g) for g in globs):
            chosen.add(p)
        elif rx and rx.search(p):
            chosen.add(p)
    return [p for p in paths if p in chosen]


# --------------------------------------------------------------------------- #
# 本地状态识别
# --------------------------------------------------------------------------- #
def marker_path(d: Path) -> Path:
    return d / STATE_NAME


def dir_bytes(d: Path) -> int:
    total = 0
    if d.exists():
        for p in d.rglob("*"):
            try:
                if p.is_file() and p.name != STATE_NAME:
                    total += p.stat().st_size
            except OSError:
                pass
    return total


def local_state(d: Path):
    """返回 (state, marker, missing, actual_bytes)
    state: ABSENT / UNMARKED / INCOMPLETE / COMPLETE
    """
    mp = marker_path(d)
    marker = None
    if mp.exists():
        try:
            marker = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            marker = None
    if not d.exists() or not any(d.iterdir()):
        return "ABSENT", None, [], 0
    if marker is None:
        return "UNMARKED", None, [], dir_bytes(d)
    missing = []
    actual = 0
    for f in marker.get("files", []):
        fp = d / f["path"]
        if not fp.exists():
            missing.append(f["path"])
            continue
        # 残留的 aria2 控制文件 = 该文件当初未下完（可能已被预分配为完整大小）
        if (d / (f["path"] + ".aria2")).exists():
            missing.append(f["path"])
            continue
        sz = fp.stat().st_size
        if f.get("size") is not None and sz != int(f["size"]):
            missing.append(f["path"])
        else:
            actual += sz
    if missing or marker.get("status") != "complete":
        return "INCOMPLETE", marker, missing, actual
    return "COMPLETE", marker, [], actual


def write_marker(d: Path, payload: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    mp = marker_path(d)
    tmp = mp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, mp)


def free_bytes(p: Path) -> int:
    q = p
    while not q.exists() and q.parent != q:
        q = q.parent
    return shutil.disk_usage(str(q)).free


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# HuggingFace 辅助
# --------------------------------------------------------------------------- #
_HF = None


def hf_modules():
    global _HF
    if _HF is None:
        from huggingface_hub import HfApi, snapshot_download
        _HF = (HfApi(), snapshot_download)
    return _HF


def classify_hf_error(e: Exception) -> str:
    name = type(e).__name__
    if "Gated" in name or "401" in str(e):
        return "gated"
    if "NotFound" in name or "RevisionNot" in name or "EntryNot" in name:
        return "notfound"
    return "transient"


def _call_with_timeout(fn, timeout: float, *args, **kwargs):
    """在守护线程里跑 fn，超过 timeout 秒不返回就抛 TimeoutError。
    huggingface_hub 的 HTTP 连接在经过卡死的代理节点时可能长时间无响应（既不成功也不报错），
    不能让整个 sync 一直停在"准备中…"；超时后由上层重试或记为失败并继续下一个来源。"""
    box: dict = {}

    def _run():
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - 原样回传给调用方
            box["error"] = exc

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"等待 {fn.__name__} 超时（{int(timeout)}s 无响应，可能是代理节点卡死或上游不可达）")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def hf_resolve(repo: str, revision, source: dict, presets: dict, timeout: float = 45.0) -> dict:
    api, _ = hf_modules()
    info = _call_with_timeout(api.model_info, timeout, repo, revision=revision, files_metadata=True)
    files = []
    for s in info.siblings:
        lfs = getattr(s, "lfs", None)
        sha = None
        if lfs is not None:
            sha = lfs.get("sha256") if isinstance(lfs, dict) else getattr(lfs, "sha256", None)
        files.append({"path": s.rfilename, "size": int(getattr(s, "size", 0) or 0), "sha256": sha})
    chosen = select_files([f["path"] for f in files], source, presets)
    lookup = {f["path"]: f for f in files}
    return {
        "sha": info.sha,
        "files": [lookup[p] for p in chosen],
        "gated": bool(getattr(info, "gated", False)),
    }


# --------------------------------------------------------------------------- #
# ModelScope（魔搭）辅助：国内直连、不走代理（省代理流量）
# --------------------------------------------------------------------------- #
MS_ENDPOINT = "https://modelscope.cn"


def ms_endpoint(cfg: dict) -> str:
    return str((cfg or {}).get("modelscope_endpoint") or MS_ENDPOINT).rstrip("/")


def ms_api_files(repo: str, revision: str = "master", timeout: float = 30.0) -> list:
    """直连魔搭 API 拉取仓库文件清单（递归）。返回 [{path,size,sha256}]，只含 blob 文件。
    魔搭返回的 Sha256 经实测就是文件内容 SHA256（LFS 大文件与普通小文件都一致）。"""
    url = (f"{MS_ENDPOINT}/api/v1/models/{quote(repo, safe='/')}/repo/files"
           f"?Revision={quote(str(revision))}&Root=&Recursive=true")
    req = urllib.request.Request(url, headers={"User-Agent": "ModelArk/1.0"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 明确不走代理
    with opener.open(req, timeout=timeout) as resp:
        j = json.loads(resp.read().decode("utf-8"))
    if j.get("Code") not in (None, 200):
        raise RuntimeError(f"魔搭 API 返回 Code={j.get('Code')}: {j.get('Message')}")
    out = []
    for f in (j.get("Data") or {}).get("Files") or []:
        if f.get("Type") != "blob":
            continue
        out.append({"path": f["Path"], "size": int(f.get("Size") or 0), "sha256": f.get("Sha256") or None})
    return out


def ms_resolve(repo: str, revision, source: dict, presets: dict, timeout: float = 45.0) -> dict:
    """魔搭版 hf_resolve：拉全仓文件表 → 按 presets/include/match 过滤 → 返回选中文件与大小/SHA256。
    没写任何过滤规则 = 整仓下载（与旧版魔搭 CLI 分支的语义一致）。"""
    rev = revision or "master"
    files = _call_with_timeout(ms_api_files, timeout, repo, rev, timeout)
    if not (source.get("presets") or source.get("include") or source.get("match")):
        return {"sha": rev, "files": files}
    chosen = select_files([f["path"] for f in files], source, presets)
    lookup = {f["path"]: f for f in files}
    return {"sha": rev, "files": [lookup[p] for p in chosen]}


# --------------------------------------------------------------------------- #
# 单实例锁：防止两个 sync 同时写同一个来源目录
# --------------------------------------------------------------------------- #
LOCK_NAME = ".sync.lock"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock(path: Path):
    """返回 (ok, holder_pid)。陈旧锁（持有进程已退出）会被自动清理。"""
    if path.exists():
        holder = 0
        try:
            holder = int(json.loads(path.read_text(encoding="utf-8")).get("pid", 0))
        except Exception:
            holder = 0
        if holder and holder != os.getpid() and pid_alive(holder):
            return False, holder
        try:
            path.unlink()
        except OSError:
            pass
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False, -1
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "started": now_str()}, f)
    return True, os.getpid()


def release_lock(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 磁带状态台账（tape_ledger.yaml）：记录"哪些来源已切到哪卷磁带"
# --------------------------------------------------------------------------- #
LEDGER_NAME = "tape_ledger.yaml"


def ledger_path() -> Path:
    override = os.environ.get("MODELARK_LEDGER")
    return Path(override) if override else (SCRIPT_DIR / LEDGER_NAME)


def load_ledger() -> dict:
    p = ledger_path()
    led = {}
    if p.exists():
        try:
            led = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception:
            led = {}
    if not isinstance(led, dict):
        led = {}
    led.setdefault("schema", 1)
    if not isinstance(led.get("cuts"), dict):
        led["cuts"] = {}
    if not isinstance(led.get("sources"), dict):
        led["sources"] = {}
    if not isinstance(led.get("stash"), dict):
        led["stash"] = {}
    return led


def save_ledger(led: dict) -> None:
    p = ledger_path()
    tmp = p.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(led, allow_unicode=True, sort_keys=False), encoding="utf-8")
    os.replace(tmp, p)


def src_ident(entry: dict, source: dict) -> str:
    return str(source.get("id") or source.get("repo", "src"))


def src_key(entry: dict, source: dict) -> str:
    return f"{entry['key']}/{src_ident(entry, source)}"


def tape_mark(ledger: dict, entry: dict, source: dict):
    return (ledger.get("sources") or {}).get(src_key(entry, source))


def stash_mark(ledger: dict, entry: dict, source: dict):
    """已 stash（移出下载盘、尚未归入任何卷）的来源记录；无则 None。"""
    return (ledger.get("stash") or {}).get(src_key(entry, source))


def lock_path() -> Path:
    """单实例锁路径（测试可用环境变量 MODELARK_LOCK 覆盖）。"""
    override = os.environ.get("MODELARK_LOCK")
    return Path(override) if override else (SCRIPT_DIR / LOCK_NAME)


def parse_size(text: str) -> int:
    """把 '2.5T' / '1.5T' / '1355G' / '2400Gi' 解析为字节数（T/G 按十进制，Ti/Gi 按二进制）。"""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]i?)?b?\s*", str(text), re.I)
    if not m:
        raise ValueError(f"无法理解的容量: {text!r}（示例: 2.5T / 1.5T / 2400G / 2200Gi）")
    num = float(m.group(1))
    u = (m.group(2) or "").upper()
    mult = {"": 1, "K": 10 ** 3, "KI": 1024, "M": 10 ** 6, "MI": 1024 ** 2,
            "G": 10 ** 9, "GI": 1024 ** 3, "T": 10 ** 12, "TI": 1024 ** 4}[u]
    return int(num * mult)


def has_aria2_ctl(d: Path) -> bool:
    try:
        return any(d.rglob("*.aria2"))
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# aria2c 多连接下载（比 huggingface_hub 单连接快数十倍，实测 ~180MB/s）
# --------------------------------------------------------------------------- #
def find_aria2(cfg: dict):
    p = cfg.get("aria2_path") or os.environ.get("ARIA2C") or shutil.which("aria2c")
    if p and Path(p).exists():
        return str(p)
    return None


def _win_hidden():
    """Windows 下不给子进程新建控制台窗口（否则 detached 的 sync 拉起的 aria2c 会弹黑框）。
    注意：带 CREATE_NO_WINDOW 时，子进程只靠"隐式继承"父进程标准输出会失效（实测输出写入丢失：
    日志里看不到 aria2 进度摘要、监控台速度为 0、看门狗还会误判"日志 240 秒无更新"而反复重启），
    所以这里把 stdout/stderr/stdin 显式传下去；日志照旧进 sync 日志、监控台照旧解析。"""
    if os.name == "nt":
        return {
            "creationflags": subprocess.CREATE_NO_WINDOW,
            "stdout": sys.stdout if sys.stdout is not None else subprocess.DEVNULL,
            "stderr": sys.stderr if sys.stderr is not None else subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
    return {}


def hf_missing(files, d: Path):
    out = []
    for f in files:
        fp = d / f["path"]
        # 有 .aria2 控制文件说明上次多连接下载尚未完成（文件可能已按最终大小预分配/续写），
        # 不能只看 st_size，否则会把半成品误判为完成。
        if not fp.exists() or fp.stat().st_size != int(f["size"]) or (d / (f["path"] + ".aria2")).exists():
            out.append(f)
    return out


def partial_first(rem, d: Path):
    """断点优先：已下了一半（有 .aria2 控制文件）的分片排前面，控制文件越旧越靠前。
    aria2 -j 只开 4 个并发位；重启后如果按清单原顺序取前 4 个，会把 4 个槽全给从 0% 开始的新分片，
    把已经 90% 的分片晾在队尾。按控制文件 mtime 升序后，先续完那些早就下了一半的。"""
    def key(f):
        try:
            return (0, (d / (f["path"] + ".aria2")).stat().st_mtime)
        except OSError:
            return (1, 0.0)
    return sorted(rem, key=key)


def _aria2_download(items, d: Path, cfg: dict, use_proxy: bool = True, jobs: int | None = None):
    """items: [(url, 相对路径)]。用 aria2c 多连接下载（只给 HuggingFace 来源用；魔搭走
    ms_chunk_download 的分块短连接方案）。返回 aria2 路径（None 表示不可用）。
    jobs 不为 None 时覆盖 settings.aria2_jobs（同时下载的文件数）。"""
    aria = find_aria2(cfg)
    if not aria:
        return None
    conn = int(cfg.get("aria2_connections", 16))
    split = int(cfg.get("aria2_split", conn))
    if jobs is None:
        jobs = int(cfg.get("aria2_jobs", 4))
    lines = []
    for url, rel in items:
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        lines += [url, f"  out={rel}", f"  dir={d}"]
    cache = d / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    inp = cache / "aria2_input.txt"
    inp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cmd = [
        aria, "--input-file", str(inp),
        "-x", str(conn), "-s", str(split), "-k", "4M", "-j", str(jobs),
        "--continue=true", "--auto-file-renaming=false", "--allow-overwrite=false",
        "--file-allocation=none",
        "--max-tries=10", "--retry-wait=3",
        "--connect-timeout=15", "--timeout=30",
        # 连接卡死降到极低速度时主动掐断重连（HF 偶发个别连接 0B/s 挂死）
        "--lowest-speed-limit=10K",
        # 每 5 秒打一次进度摘要，监控台（ui.py 解析 [##...] 行）才能在下载途中实时显示进度/速度
        "--summary-interval=5", "--console-log-level=error", "--download-result=hide",
        # 每 10 秒保存一次 .aria2 控制文件（默认 60 秒）：进程被杀/重启时最多只回退 ~10 秒的进度
        "--auto-save-interval=10",
        "--show-console-readout=false",
    ]
    proxy = cfg.get("proxy") if use_proxy else None
    if proxy:
        cmd += ["--all-proxy", str(proxy)]
    if os.name == "nt":
        # 父进程（python）退出/被杀时，aria2 随之停止，避免遗留孤儿进程与新任务抢写同一文件
        cmd.append(f"--stop-with-process={os.getpid()}")
    try:
        subprocess.run(cmd, check=False, **_win_hidden())
    except KeyboardInterrupt:
        # Ctrl+C：子进程已收到同一控制台信号；这里正常向上抛，由 cmd_sync 统一收尾
        raise
    return aria


def aria2_download_hf(repo: str, sha: str, files, d: Path, cfg: dict):
    """用 aria2c 多连接从 HuggingFace 下载指定文件。返回 aria2 路径（None 表示不可用）。"""
    ep = str(cfg.get("hf_endpoint") or "https://huggingface.co").rstrip("/")
    items = [(f"{ep}/{repo}/resolve/{sha}/{quote(f['path'])}", f["path"]) for f in files]
    return _aria2_download(items, d, cfg, use_proxy=True)


# ---------- 魔搭分块并发下载（绕开 CDN 的单连接限速） ----------
# 实测魔搭 CDN：一条连接前 ~几百 MB 能给 30~40MB/s，之后会被限到几 KB/s；aria2 的多连接是"长连接"，
# 跑到额度就整体卡死（开 --lowest-speed-limit 掐断还会把 aria2 挂住成僵尸）。这里改成把文件切成
# 256MiB 的段，每段用一条全新的短连接（curl Range 请求）拉，6 段并行：每条连接都在额度内，稳定满速。
MS_CHUNK_BYTES = 256 * 1024 * 1024
# 实测（2026-12-25，64MiB 短连接测速）：本地宽带平台 ~60MB/s；6 并发总吞吐 ~40MB/s，12 并发 ~60MB/s，
# 20 并发仍 ~54MB/s 不再涨 → 取 12。
MS_CHUNK_CONNS = 12


def _curl_path():
    if os.name == "nt":
        p = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
        if p.exists():
            return str(p)
    return shutil.which("curl")


def _ms_stream_chunk(curl: str, url: str, start: int, end: int, work: Path, offset: int,
                     counter: list, lock, tries: int = 4) -> bool:
    """把 [start, end] 这一段流式写进 work 文件的 offset 位置（不落临时段文件，下载完即就位）。
    低速（<300KB/s 持续 15 秒，多半是这条连接被 CDN 限速了）或出错就断开换新连接重来。"""
    want = end - start + 1
    for attempt in range(1, tries + 1):
        got = 0
        rc = -1
        p = None
        cmd = [curl, "-sS", "-L", "--fail", "-r", f"{start}-{end}",
               "--connect-timeout", "20", "--speed-limit", "300000", "--speed-time", "15", url]
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with open(work, "r+b") as out:
                out.seek(offset)
                while True:
                    buf = p.stdout.read(4 * 1024 * 1024)
                    if not buf:
                        break
                    out.write(buf)
                    got += len(buf)
                    with lock:
                        counter[0] += len(buf)
                out.flush()
                os.fsync(out.fileno())  # 数据真正落盘后才算这一段完成（防断电/蓝屏后误认已完成）
            rc = p.wait(timeout=120)
        except Exception:
            rc = -1
        try:
            if p and p.stdout:
                p.stdout.close()
        except Exception:
            pass
        if rc == 0 and got == want:
            return True
        # 失败/被限速掐断：回滚字节计数，下一轮从 offset 整段重写（覆盖半截数据）
        with lock:
            counter[0] -= got
        if p and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass
        time.sleep(min(2 * attempt, 6))
    return False


def _bin_h(n: float) -> str:
    """aria2 风格的二进制大小写法（6.5GiB / 234MiB / 0B），供监控台正则解析。"""
    if n < 1024:
        return f"{int(n)}B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        n /= 1024.0
        if n < 1024 or unit == "TiB":
            return f"{n:.1f}{unit}"
    return f"{n:.1f}TiB"


def _ms_emit_progress(jid: str, final: Path, done: float, total: int, nconn: int, dl: float, t0: float):
    """按 ui.py 认识的 aria2 摘要格式打印，监控台的"当前任务/速度"照常显示。"""
    pct = int(done * 100 / total) if total else 0
    left = max(total - done, 0)
    if dl > 0:
        eta_s = int(left / dl)
        eta = f"{eta_s // 3600:02d}h{eta_s % 3600 // 60:02d}m{eta_s % 60:02d}s"
    else:
        eta = "unknown"
    sp = f"{dl / 1048576:.1f}MiB" if dl > 0 else "0B"
    print(f"\n *** Download Progress Summary as of {time.strftime('%a %b %d %H:%M:%S %Y')} *** ")
    print("=" * 79)
    print(f"[#{jid} {_bin_h(done)}/{_bin_h(total)}({pct}%) CN:{nconn} DL:{sp} ETA:{eta}]")
    print(f"FILE: {str(final).replace(os.sep, '/')}")
    print("-" * 79, flush=True)


def ms_chunk_download(repo: str, revision: str, files, d: Path, cfg: dict | None = None,
                      chunk: int = MS_CHUNK_BYTES, conns: int = MS_CHUNK_CONNS):
    """把 files 逐个下载到 d/<path>。返回 curl 路径（None 表示没有 curl，调用方改用魔搭 CLI）。
    每个文件切成 256MiB 段、6 段并发，每段一条全新短连接（curl Range），收到的数据直接写进
    <name>.msasm 的对应偏移（不再先落段文件、事后拼装）。已完成的段号记在
    .chunks/<tag>.state 里做断点续传；段全齐后原子改名成正式文件。"""
    curl = _curl_path()
    if not curl:
        return None
    from concurrent.futures import ThreadPoolExecutor

    ep = ms_endpoint(cfg or {})
    rev = quote(str(revision or "master"), safe="")
    cdir = d / ".chunks"
    cdir.mkdir(parents=True, exist_ok=True)
    for f in files:
        rel, size = f["path"], int(f["size"])
        final = d / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        tag = hashlib.md5(rel.encode("utf-8")).hexdigest()[:10]
        asm = final.with_name(final.name + ".msasm")
        state = cdir / f"{tag}.state"

        # 残留的正式文件、旧方案的段文件（*.part）、aria2 控制文件：都不可信，清掉
        for old in [final] + list(cdir.glob(f"{tag}.*.part")) + list(cdir.glob(f"{tag}.*.state")) \
                + [final.with_name(final.name + ".aria2")]:
            if old.exists():
                try:
                    old.unlink()
                except OSError:
                    if old == final:
                        print(f"[跳过] {rel} 被残留进程锁着删不掉，先下后面的文件", flush=True)
                    continue

        n = (size + chunk - 1) // chunk if size else 1
        want_of = lambda i: min(chunk, size - i * chunk)
        header = f"{tag} {rel} {size}"

        # 断点续传：只有 state 头对得上、且 asm 还在，才认已完成段；否则推倒重来
        done = set()
        try:
            if state.exists() and asm.exists():
                lines = state.read_text(encoding="utf-8").splitlines()
                if lines and lines[0] == header:
                    done = {int(x) for x in lines[1:] if x.strip().isdigit() and int(x) < n}
        except Exception:
            done = set()
        if not done:
            for stale in (asm, state):
                try:
                    stale.unlink()
                except OSError:
                    pass
            try:
                open(asm, "wb").close()  # 不预分配：NTFS 上 truncate 扩大文件是逐字节写零，几十 GB 要白等十几分钟
            except OSError as e:
                print(f"[跳过] {rel} 建临时文件失败（{e}），先下后面的文件", flush=True)
                continue
            state.write_text(header + "\n", encoding="utf-8")

        todo = [i for i in range(n) if i not in done]
        url = f"{ep}/models/{repo}/resolve/{rev}/{quote(rel)}"
        print(f"  · {rel}: {_bin_h(size)}，{n} 段 × {_bin_h(chunk)}，已完成 {len(done)} 段，待下 {len(todo)} 段，{conns} 并发",
              flush=True)
        jid = tag[:6]

        lock = threading.Lock()
        counter = [sum(want_of(i) for i in done)]

        def seg(i: int) -> bool:
            ok = _ms_stream_chunk(curl, url, i * chunk, i * chunk + want_of(i) - 1, asm, i * chunk, counter, lock)
            if ok:
                with lock:
                    with open(state, "a", encoding="utf-8") as sf:
                        sf.write(f"{i}\n")
                        sf.flush()
                        os.fsync(sf.fileno())
            return ok

        ok = True
        if todo:
            with ThreadPoolExecutor(max_workers=max(1, conns)) as ex:
                futs = [ex.submit(seg, i) for i in todo]
                t0, last_t, last_b = time.time(), time.time(), counter[0]
                while any(not fu.done() for fu in futs):
                    time.sleep(5)
                    with lock:
                        b = counter[0]
                    now = time.time()
                    dl = max(b - last_b, 0) / max(now - last_t, 1e-6)
                    _ms_emit_progress(jid, final, b, size, conns, dl, t0)
                    last_t, last_b = now, b
                res = [fu.result() for fu in futs]
                ok = all(res)
                if not ok:
                    bad = sum(1 for r in res if not r)
                    print(f"  ! {rel}: {bad} 段失败（已下好的段保留，重试会接着下）", flush=True)
        if not ok:
            continue

        # 全部段已就位 → 原子改名成正式文件，删状态文件
        try:
            os.replace(asm, final)
        except OSError as e:
            print(f"  ! {rel}: 改名失败: {e}", flush=True)
            continue
        sha = (f.get("sha256") or "").strip().lower()
        if sha:
            got = sha256_file(final)
            if got != sha:
                print(f"  ! {rel}: SHA256 不符（远端 {sha[:16]}… 本地 {got[:16]}…），删掉重下", flush=True)
                try:
                    final.unlink()
                except OSError:
                    pass
                continue
        try:
            state.unlink()
        except OSError:
            pass
        print(f"  ✔ {rel} 下载完成（{_bin_h(final.stat().st_size)}）", flush=True)

    try:
        cdir.rmdir()
    except OSError:
        pass
    return curl


# --------------------------------------------------------------------------- #
# 单项同步
# --------------------------------------------------------------------------- #
def sync_source(entry: dict, source: dict, root: Path, presets: dict, cat: dict, args) -> tuple:
    """返回 (action, bytes, message)
    action: done / would / downloaded / outdated / skipped / no_space / failed
    """
    cfg = cat.get("settings") or {}
    min_free = int(float(cfg.get("min_free_gb", 300)) * GB)
    workers = int(cfg.get("max_workers", 8))
    retries = int(cfg.get("retries", 3))
    site = source.get("site", "hf")
    d = source_path(root, entry, source)
    tm = tape_mark(load_ledger(), entry, source)
    if tm and not getattr(args, "ignore_tape", False):
        return "tape", int(tm.get("bytes") or 0), (
            f"已上磁带（卷 {tm.get('cut')}，{tm.get('offloaded_at', '')}），不再下载"
        )
    sm = stash_mark(load_ledger(), entry, source)
    if sm and not getattr(args, "ignore_tape", False):
        return "stash", int(sm.get("bytes") or 0), (
            f"已暂存移出（{sm.get('at', '')}，{sm.get('stashed_at', '')}），不再下载"
        )
    state, marker, missing, actual = local_state(d)

    if source.get("optional") and not getattr(args, "include_optional", False):
        if state != "COMPLETE":
            return "skipped", actual, "选配来源（加 --include-optional 才会下载）"
        return "done", actual, "已完整，跳过"

    if state == "COMPLETE":
        if not getattr(args, "update", False):
            if getattr(args, "check_update", False) and site == "hf":
                try:
                    r = hf_resolve(source["repo"], None, source, presets)
                    if r["sha"] != marker.get("revision"):
                        return "outdated", actual, (
                            f"已完整，但上游有更新 {str(marker.get('revision'))[:10]} -> {r['sha'][:10]}"
                            "（sync --update --only " + entry["key"] + " 可更新）"
                        )
                except Exception as e:  # 网络问题不改变本地结论
                    return "done", actual, f"已完整（检查更新失败: {type(e).__name__}）"
            return "done", actual, "已完整，跳过"

    # ---------------- HuggingFace ----------------
    if site == "hf":
        rev = None
        if marker and marker.get("revision") and not getattr(args, "update", False):
            rev = marker["revision"]  # 锁定到已归档的提交
        elif source.get("revision"):
            rev = source["revision"]

        res = None
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                res = hf_resolve(source["repo"], rev, source, presets)
                break
            except Exception as e:
                last_err = e
                kind = classify_hf_error(e)
                if kind == "gated":
                    return "failed", 0, f"仓库受限（需登录并同意协议）: {type(e).__name__}"
                if kind == "notfound":
                    return "failed", 0, f"仓库或修订不存在: {type(e).__name__}"
                if attempt < retries:
                    time.sleep(3 * attempt)
        if res is None:
            return "failed", 0, f"解析失败: {type(last_err).__name__}: {last_err}"

        files = res["files"]
        if not files:
            return "failed", 0, "筛选规则未匹配到任何文件（检查 presets / include / match）"
        expected = sum(int(f["size"]) for f in files)
        need = max(expected - actual, 0) if state == "INCOMPLETE" else expected
        free = free_bytes(d if d.exists() else d.parent)
        if free < need + min_free:
            return "no_space", 0, (
                f"磁盘空间不足：需要约 {fmt_gb(expected)} + 余量 {min_free / GB:.0f}G，"
                f"当前剩余 {free / GB:.1f}G"
            )

        if getattr(args, "dry_run", False):
            return "would", expected, f"将下载 {len(files)} 文件 约 {fmt_gb(expected)}（rev {res['sha'][:10]}）"

        d.mkdir(parents=True, exist_ok=True)
        last_err = None
        rem = partial_first(hf_missing(files, d), d)
        mode = str(cfg.get("downloader", "auto") or "auto").lower()
        aria_used = None
        if rem and mode in ("auto", "aria2"):
            for attempt in range(1, retries + 1):
                aria_used = aria2_download_hf(source["repo"], res["sha"], rem, d, cfg)
                if aria_used is None:
                    break  # 没装 aria2 → 走 huggingface_hub
                rem = hf_missing(files, d)
                if not rem:
                    break
                if attempt < retries:
                    time.sleep(5 * attempt)
        if rem:
            # huggingface_hub 兜底（未装 aria2 或 aria2 未能补齐剩余文件时）
            _, snapshot_download = hf_modules()
            for attempt in range(1, retries + 1):
                try:
                    snapshot_download(
                        repo_id=source["repo"],
                        revision=res["sha"],
                        local_dir=str(d),
                        allow_patterns=[f["path"] for f in rem],
                        max_workers=workers,
                    )
                    break
                except Exception as e:
                    last_err = e
                    kind = classify_hf_error(e)
                    if kind in ("gated", "notfound"):
                        return "failed", 0, f"{type(e).__name__}: {e}"
                    if attempt < retries:
                        time.sleep(5 * attempt)
            rem = hf_missing(files, d)
        missing_after = [f["path"] for f in rem]
        if missing_after and last_err is not None and not aria_used:
            return "failed", 0, f"下载失败: {type(last_err).__name__}: {last_err}"
        history = list(marker.get("history") or []) if marker else []
        if marker and marker.get("revision") and marker.get("revision") != res["sha"]:
            history.append({k: marker.get(k) for k in ("revision", "downloaded_at", "total_bytes")})
        payload = {
            "schema": 1,
            "key": entry["key"],
            "name": entry.get("name"),
            "category": entry.get("category"),
            "tier": entry.get("tier"),
            "source_id": source.get("id"),
            "site": "hf",
            "repo": source["repo"],
            "role": source.get("role"),
            "homepage": entry.get("homepage") or f"https://huggingface.co/{source['repo']}",
            "revision": res["sha"],
            "status": "complete" if not missing_after else "incomplete",
            "downloaded_at": now_str(),
            "total_bytes": expected,
            "files": files,
            "history": history,
        }
        write_marker(d, payload)
        if missing_after:
            return "failed", expected, f"下载后校验发现 {len(missing_after)} 个文件缺失或大小不符"
        return "downloaded", expected, f"完成 {len(files)} 文件 {fmt_gb(expected)}（rev {res['sha'][:10]}）"

    # ---------------- ModelScope（魔搭，国内直连、不耗代理流量） ----------------
    if site == "modelscope":
        rev = source.get("revision") or "master"
        res = None
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                res = ms_resolve(source["repo"], rev, source, presets)
                break
            except Exception as e:
                last_err = e
                if attempt < retries:
                    time.sleep(3 * attempt)
        if res is None:
            return "failed", 0, f"魔搭解析失败: {type(last_err).__name__}: {last_err}"

        files = res["files"]
        if not files:
            return "failed", 0, "筛选规则未匹配到任何文件（检查 presets / include / match）"
        expected = sum(int(f["size"]) for f in files)
        need = expected if state == "ABSENT" else max(expected - actual, 0)
        free = free_bytes(d if d.exists() else d.parent)
        if free < need + min_free:
            return "no_space", 0, (
                f"磁盘空间不足：需要约 {fmt_gb(expected)} + 余量 {min_free / GB:.0f}G，"
                f"当前剩余 {free / GB:.1f}G"
            )

        if getattr(args, "dry_run", False):
            return "would", expected, f"将经魔搭下载 {len(files)} 文件 约 {fmt_gb(expected)}（rev {res['sha']}）"

        d.mkdir(parents=True, exist_ok=True)
        last_err = None
        rem = partial_first(hf_missing(files, d), d)
        used = None
        if rem:
            for attempt in range(1, retries + 1):
                used = ms_chunk_download(source["repo"], res["sha"], rem, d, cfg)
                if used is None:
                    break  # 没有 curl → 用魔搭官方 CLI 兜底
                rem = hf_missing(files, d)
                if not rem:
                    break
                if attempt < retries:
                    time.sleep(5 * attempt)
        if rem and used is None:
            # 没有 curl（分块下载不可用）时用魔搭官方 CLI 兜底：按精确文件名下载
            exe = Path(sys.executable).parent / ("modelscope.exe" if os.name == "nt" else "modelscope")
            base = [str(exe)] if exe.exists() else [sys.executable, "-m", "modelscope.cli.cli"]
            for attempt in range(1, retries + 1):
                try:
                    r = subprocess.run(
                        base + ["download", source["repo"], "--local_dir", str(d),
                                "--max-workers", str(workers)] + [f["path"] for f in rem],
                        **_win_hidden(),
                    )
                    if r.returncode == 0:
                        break
                    last_err = f"退出码 {r.returncode}"
                except Exception as e:
                    last_err = e
                if attempt < retries:
                    time.sleep(3 * attempt)
            rem = hf_missing(files, d)

        missing_after = [f["path"] for f in rem]
        if missing_after and last_err is not None and not used:
            return "failed", 0, f"魔搭下载失败: {last_err}"
        payload = {
            "schema": 1,
            "key": entry["key"],
            "name": entry.get("name"),
            "category": entry.get("category"),
            "tier": entry.get("tier"),
            "source_id": source.get("id"),
            "site": "modelscope",
            "repo": source["repo"],
            "role": source.get("role"),
            "homepage": entry.get("homepage") or f"https://www.modelscope.cn/models/{source['repo']}",
            "revision": res["sha"],
            "status": "complete" if not missing_after else "incomplete",
            "downloaded_at": now_str(),
            "total_bytes": expected,
            "files": files,
            "history": [],
        }
        write_marker(d, payload)
        if missing_after:
            return "failed", expected, f"下载后校验发现 {len(missing_after)} 个文件缺失或大小不符"
        return "downloaded", expected, f"完成 {len(files)} 文件 {fmt_gb(expected)}（魔搭 rev {res['sha']}）"

    return "failed", 0, f"未知来源类型: {site}"


# --------------------------------------------------------------------------- #
# 清单 / 索引输出
# --------------------------------------------------------------------------- #
STATUS_CN = {
    "COMPLETE": "已归档",
    "TAPE": "已上磁带",
    "ABSENT": "未下载",
    "INCOMPLETE": "文件不完整",
    "UNMARKED": "未登记（目录有文件但无归档记录）",
    "STASH": "已移出暂存",
}

CATEGORY_CN = {
    "llm-current": "当前主力 LLM",
    "llm-classic": "历史经典 LLM",
    "image": "图像生成",
    "video": "视频生成",
    "audio": "语音与音乐",
    "embedding": "向量与重排",
    "vision": "视觉、OCR 与多模态",
    "uncensored": "破甲 / 无审查（特殊用途）",
}


def write_manifest(cat: dict, root: Path) -> Path:
    out = SCRIPT_DIR / "manifest.csv"
    led = load_ledger()
    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["编号key", "名称", "分类", "档位", "来源ID", "站点", "仓库", "来源说明", "状态",
                    "实际体积GB", "本地目录", "revision", "下载时间", "主页"])
        for e in cat["models"]:
            for s in e.get("sources", []):
                d = source_path(root, e, s)
                st, m, _, actual = local_state(d)
                tm = tape_mark(led, e, s)
                if tm and st != "COMPLETE":
                    st = "TAPE"
                    actual = int(tm.get("bytes") or 0)
                elif not tm:
                    sm = stash_mark(led, e, s)
                    if sm and st != "COMPLETE":
                        st = "STASH"
                        actual = int(sm.get("bytes") or 0)
                home = e.get("homepage") or f"https://huggingface.co/{s.get('repo','')}"
                w.writerow([
                    e.get("key"), e.get("name"), CATEGORY_CN.get(e.get("category"), e.get("category")),
                    e.get("tier"), s.get("id"), s.get("site", "hf"), s.get("repo"), s.get("role"),
                    STATUS_CN.get(st, st), round(actual / GB, 2), str(d),
                    (m or {}).get("revision", ""), (m or {}).get("downloaded_at", ""), home,
                ])
    return out


def cmd_status(cat: dict, args) -> int:
    root = archive_root(cat, args)
    entries = filter_entries(cat, args.tier, args.category, parse_only(args.only))
    total_sources = done = n_tape = n_stash = total_bytes = local_bytes = 0
    led = load_ledger()
    print(f"存档根目录: {root}")
    print("-" * 100)
    for e in entries:
        parts = []
        for s in e.get("sources", []):
            d = source_path(root, e, s)
            st, m, _, actual = local_state(d)
            tm = tape_mark(led, e, s)
            if tm and st != "COMPLETE":
                st = "TAPE"
                actual = int(tm.get("bytes") or 0)
            sm = None if tm else stash_mark(led, e, s)
            if sm and st != "COMPLETE":
                st = "STASH"
                actual = int(sm.get("bytes") or 0)
            icon = {"COMPLETE": "OK", "TAPE": "TP", "STASH": "ST", "ABSENT": "--",
                    "INCOMPLETE": "!!", "UNMARKED": "??"}[st]
            opt = "~" if s.get("optional") else ""
            site_cn = "魔搭" if s.get("site", "hf") == "modelscope" else "HF"
            parts.append(f"{s.get('id')}{opt}[{icon} {actual / GB:.1f}G {site_cn}]")
            total_sources += 1
            if st == "COMPLETE":
                done += 1
                local_bytes += actual
            elif st == "TAPE":
                n_tape += 1
            elif st == "STASH":
                n_stash += 1
            else:
                local_bytes += actual
            total_bytes += actual
        print(f"[档位{e.get('tier')}] {e['key']:<26} " + "  ".join(parts))
    print("-" * 100)
    print(f"条目 {len(entries)} 个 / 来源 {total_sources} 个：已归档（在盘）{done}，已上磁带 {n_tape}，已暂存移出 {n_stash}，"
          f"未完成 {total_sources - done - n_tape - n_stash}；本地已占 {fmt_gb(local_bytes)}（含磁带共 {fmt_gb(total_bytes)}）")
    print("图例: OK=已归档在盘  TP=已上磁带（sync 跳过）  ST=已暂存移出（cut 仍可用）  --=未下载  !! =文件不完整  ??=未登记；后缀 ~ 表示选配来源（需 --include-optional）；方括号内末尾为来源站点：魔搭=ModelScope 国内直连，HF=Hugging Face（走代理）")
    return 0


def cmd_verify(cat: dict, args) -> int:
    root = archive_root(cat, args)
    entries = filter_entries(cat, args.tier, args.category, parse_only(args.only))
    led = load_ledger()
    bad = 0
    for e in entries:
        for s in e.get("sources", []):
            d = source_path(root, e, s)
            st, m, missing, actual = local_state(d)
            tag = f"{e['key']}/{s.get('id')}"
            tm = tape_mark(led, e, s)
            if tm and st != "COMPLETE":
                print(f"[磁带] {tag}: 已上磁带（卷 {tm.get('cut')}，{tm.get('offloaded_at', '')}），跳过本地校验")
                continue
            sm = None if tm else stash_mark(led, e, s)
            if sm and st != "COMPLETE":
                print(f"[暂存] {tag}: 已移出暂存（{sm.get('at', '')}，{sm.get('stashed_at', '')}），跳过本地校验")
                continue
            if st != "COMPLETE":
                if st != "ABSENT":
                    print(f"[!!] {tag}: 状态 {st}，缺失/不符 {len(missing)} 个文件")
                    bad += 1
                continue
            if not getattr(args, "hash", False):
                print(f"[OK] {tag}: {len(m.get('files', []))} 文件 {fmt_gb(actual)}")
                continue
            mism = 0
            for f in m.get("files", []):
                if not f.get("sha256"):
                    continue
                fp = d / f["path"]
                if sha256_file(fp) != f["sha256"]:
                    print(f"     [哈希不符] {f['path']}")
                    mism += 1
            if mism:
                bad += 1
                print(f"[!!] {tag}: {mism} 个文件 SHA256 不符")
            else:
                print(f"[OK] {tag}: 全部文件大小与 SHA256 校验通过 ({fmt_gb(actual)})")
    print("校验完成：" + ("全部通过" if bad == 0 else f"{bad} 个来源存在问题"))
    return 0 if bad == 0 else 1


def cmd_index(cat: dict, args) -> int:
    root = archive_root(cat, args)
    entries = filter_entries(cat, args.tier, args.category, parse_only(args.only))
    led = load_ledger()
    lines = []
    lines.append("# ModelArk 模型方舟 · 馆藏索引")
    lines.append("")
    lines.append(f"> 本文件由 `catalog.yaml` 自动生成（{now_str()}），请勿手改；要增删模型请编辑清单后重跑 `archive.py index`。")
    lines.append("")
    n_src = sum(len(e.get("sources", [])) for e in entries)
    lines.append(f"- 条目 {len(entries)} 个，来源仓库 {n_src} 个")
    lines.append(f"- 存档根目录：`{root}`")
    lines.append("- 档位：1=精简档  2=推荐档  3=全量档  4=破甲档（`sync --tier N` 表示收 N 及以下；破甲档是特殊用途分类，只要它请用 `sync --tier 4 --category uncensored`）")
    lines.append("")

    cats_order = []
    for e in entries:
        if e["category"] not in cats_order:
            cats_order.append(e["category"])

    for c in cats_order:
        lines.append(f"## {CATEGORY_CN.get(c, c)}（`{c}`）")
        lines.append("")
        for e in [x for x in entries if x["category"] == c]:
            lines.append(f"### {e.get('name', e['key'])} · `{e['key']}` · 档位 {e.get('tier')}")
            lines.append("")
            lines.append(f"- **是什么**：{' '.join(str(e.get('about', '')).split())}")
            meta = []
            if e.get("license"):
                meta.append(f"许可 {e['license']}")
            if e.get("tags"):
                meta.append("标签 " + " / ".join(str(t) for t in e["tags"]))
            if meta:
                lines.append("- **档案信息**：" + "；".join(meta))
            lines.append("")
            lines.append("| 来源 | 站点与仓库 | 内容 | 预估 | 归档状态 | 本地位置 |")
            lines.append("|---|---|---|---|---|---|")
            for s in e.get("sources", []):
                d = source_path(root, e, s)
                st, m, _, actual = local_state(d)
                tm = tape_mark(led, e, s)
                sm = None if tm else stash_mark(led, e, s)
                if tm and st != "COMPLETE":
                    status = f"📦 已上磁带（卷 {tm.get('cut')}）"
                    actual = int(tm.get("bytes") or 0)
                elif sm and st != "COMPLETE":
                    actual = int(sm.get("bytes") or 0)
                    status = f"📤 已暂存移出（{sm.get('stashed_at', '')}）"
                elif st == "COMPLETE":
                    status = f"✅ 已归档 {actual / GB:.1f}G"
                    if m.get("revision"):
                        status += f"（rev {str(m.get('revision'))[:8]}）"
                elif st == "INCOMPLETE":
                    status = "⚠️ 文件不完整，重跑 sync 可修复"
                elif st == "UNMARKED":
                    status = "⚠️ 有文件但无归档记录"
                else:
                    status = "⬜ 未下载"
                opt = "（选配）" if s.get("optional") else ""
                site = "HF" if s.get("site", "hf") == "hf" else "ModelScope"
                link = (f"https://huggingface.co/{s['repo']}" if s.get("site", "hf") == "hf"
                        else f"https://www.modelscope.cn/models/{s['repo']}")
                approx = s.get("approx_gb")
                approx_s = f"约 {approx}G" if approx else "-"
                lines.append(
                    f"| `{s.get('id')}`{opt} | {site} [{s['repo']}]({link}) | {s.get('role', '')} | "
                    f"{approx_s} | {status} | `{d}` |"
                )
            lines.append("")
    out = SCRIPT_DIR / "INDEX.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"已生成索引: {out}（{len(entries)} 条目）")
    write_manifest(cat, root)
    return 0


# --------------------------------------------------------------------------- #
# sync / plan
# --------------------------------------------------------------------------- #
def cmd_sync(cat: dict, args) -> int:
    root = archive_root(cat, args)
    presets = cat.get("presets") or {}
    entries = filter_entries(cat, args.tier, args.category, parse_only(args.only))
    if not entries:
        print("没有匹配的条目（检查 --tier / --category / --only）")
        return 1
    dry = getattr(args, "dry_run", False)
    lock_file = lock_path()
    locked = False
    if not dry:
        ok, holder = acquire_lock(lock_file)
        if not ok:
            print(f"已有同步进程在运行（PID {holder}），为避免同一文件被并发写入，本次退出。"
                  f"如确认没有其他同步在跑，可删除锁文件: {lock_file}")
            return 2
        locked = True
    try:
        return _run_sync(cat, args, root, presets, entries, dry)
    finally:
        if locked:
            release_lock(lock_file)


def _run_sync(cat: dict, args, root: Path, presets: dict, entries: list, dry: bool) -> int:
    scope = []
    if getattr(args, "tier", None):
        scope.append(f"档位≤{args.tier}")
    if getattr(args, "category", None):
        scope.append(f"分类={args.category}")
    if getattr(args, "only", None):
        scope.append(f"仅={args.only}")
    scope_s = ("；筛选: " + ", ".join(scope)) if scope else ""
    print(f"{'[演练 plan]' if dry else '[执行 sync]'} 存档根目录: {root}；条目 {len(entries)} 个{scope_s}；时间 {now_str()}")
    stats = {}
    failed = []
    interrupted = False
    only = parse_only(getattr(args, "only", None))
    for e in entries:
        for s in e.get("sources", []):
            if not source_allowed(only, e, s):
                continue
            label = f"{e['key']}/{s.get('id')}"
            t0 = time.time()
            print(f"[开始] {label:<40} {s.get('repo', ''):<44} 准备中…")
            sys.stdout.flush()
            try:
                action, nbytes, msg = sync_source(e, s, root, presets, cat, args)
            except KeyboardInterrupt:
                print("\n用户中断。未完成的来源不会写完成标记，已下载的分片/文件保留，下次运行同一条 sync 命令会自动续传剩余部分。")
                interrupted = True
                break
            except Exception as ex:  # 单项异常不拖垮整批
                action, nbytes, msg = "failed", 0, f"未预期异常: {type(ex).__name__}: {ex}"
            stats[action] = stats.get(action, 0) + 1
            if action == "failed":
                failed.append(label)
            tag = {"done": "跳过", "would": "待下", "downloaded": "完成", "outdated": "更新",
                   "skipped": "选配", "no_space": "空间", "failed": "失败", "tape": "磁带",
                   "stash": "暂存"}.get(action, action)
            print(f"[{tag}] {label:<40} {s.get('repo', ''):<44} {msg}  ({time.time() - t0:.1f}s)")
            sys.stdout.flush()
        if interrupted:
            break
    print("-" * 100)
    print("汇总: " + "，".join(f"{k}={v}" for k, v in sorted(stats.items())))
    if failed:
        print("失败项: " + ", ".join(failed))
    if not dry:
        write_manifest(cat, root)
        print(f"已刷新 manifest.csv；可运行 index 重新生成 INDEX.md")
    return 130 if interrupted else 0


# --------------------------------------------------------------------------- #
# scan：发现新模型候选
# --------------------------------------------------------------------------- #
def cmd_scan(cat: dict, args) -> int:
    try:
        from huggingface_hub import HfApi
    except Exception as e:
        print(f"缺少 huggingface_hub: {e}")
        return 1
    cfg = cat.get("scan") or {}
    orgs = cfg.get("orgs") or []
    days = args.days or int(cfg.get("days", 30))
    min_likes = args.min_likes if args.min_likes is not None else int(cfg.get("min_likes", 800))
    min_dl = int(cfg.get("min_downloads", 100000))
    excl = re.compile(cfg.get("exclude") or r"(?i)(gguf|awq|gptq|abliterated|heretic|uncensored)")
    known = {str(s.get("repo", "")).lower() for e in cat["models"] for s in e.get("sources", [])}
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    api = HfApi()
    cands = []
    for org in orgs:
        try:
            for m in api.list_models(author=org, sort="createdAt", direction=-1, limit=40):
                created = getattr(m, "createdAt", None)
                if isinstance(created, str):
                    try:
                        created = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    except Exception:
                        created = None
                if created is not None and created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if created is None or created < cutoff:
                    continue
                mid = m.id
                if excl.search(mid) or mid.lower() in known:
                    continue
                likes = int(getattr(m, "likes", 0) or 0)
                dl = int(getattr(m, "downloads", 0) or 0)
                if likes >= min_likes or dl >= min_dl:
                    cands.append({
                        "id": mid, "org": org, "created": created.strftime("%Y-%m-%d"),
                        "likes": likes, "downloads": dl,
                        "pipeline": getattr(m, "pipeline_tag", "") or "",
                        "gated": str(getattr(m, "gated", False)),
                    })
        except Exception as e:
            print(f"[{org}] 查询失败: {type(e).__name__}: {e}")
    cands.sort(key=lambda x: (-x["likes"], -x["downloads"]))
    stamp = datetime.now(CST).strftime("%Y%m%d")
    out = reports_dir(cat) / f"candidates_{stamp}.md"
    lines = [
        f"# 新模型候选报告 {now_str()}",
        "",
        f"范围：近 {days} 天内发布；规则：likes ≥ {min_likes} 或 downloads ≥ {min_dl}；"
        f"已在清单中的仓库与量化/微调衍生物已排除。",
        "",
        "| 仓库 | 机构 | 发布 | Likes | 下载 | 类型 | 受限 | 链接 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in cands:
        lines.append(
            f"| `{c['id']}` | {c['org']} | {c['created']} | {c['likes']:,} | {c['downloads']:,} | "
            f"{c['pipeline']} | {c['gated']} | https://huggingface.co/{c['id']} |"
        )
    if not cands:
        lines.append("| （无新候选） | | | | | | | |")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"发现 {len(cands)} 个新候选，报告已写入: {out}")
    for c in cands[:25]:
        print(f"  {c['id']:<52} likes={c['likes']:<6} dl={c['downloads']:<9} {c['created']} {c['pipeline']}")
    if len(cands) > 25:
        print(f"  ... 其余 {len(cands) - 25} 条见报告")
    print("确认要收录的模型：手动加入 catalog.yaml 的 models 列表后，运行 sync --only <key> 即可下载。")
    return 0


# --------------------------------------------------------------------------- #
# 磁带切卷（cut）与磁带状态管理（state）
# --------------------------------------------------------------------------- #
def render_cut_readme(rec: dict, items: list) -> str:
    name = rec["name"]
    lines = [
        f"# ModelArk 磁带卷 {name}",
        "",
        f"- 切出时间：{rec['created_at']}",
        f"- 标称容量：{rec['capacity']}；预算 {rec['budget_bytes'] / GB:,.1f} GiB",
        f"- 本卷内容：{len(items)} 个模型来源，共 {rec['used_bytes'] / GB:.2f} GiB（{rec['used_bytes'] / 10 ** 12:.3f} TB），"
        f"占预算 {rec['fill_ratio'] * 100:.1f}%",
        f"- 选材策略：{'按分类连续装入（同一分类不跳选）' if rec.get('policy') == 'category' else '按清单顺序装入'}",
        "",
        "## 怎么用这卷磁带",
        "",
        "1. 把本目录全部内容（`models/`、`index.yaml`、`README.md`、`SHA256SUMS`）整体拷到磁带（LTFS 挂载后直接复制，保持目录结构）。",
        "2. 在磁带副本上校验：进入该目录执行 `sha256sum -c SHA256SUMS`（Windows 可用 Git Bash / 7-Zip；"
        "早期用魔搭 CLI 下载的来源未带 SHA256，只校验文件大小；之后经 `archive.py` 从魔搭下载的已补上 SHA256）。",
        "3. 确认磁带可读后，可删除本目录以释放本地磁盘空间。",
        "4. 本卷来源已被标记为“已上磁带”，`archive.py sync` 不会再次下载它们。",
        "",
        "## 怎么恢复 / 重新放回本地 models 目录",
        "",
        f"- 把磁带上的 `models\\` 整个拷回 `{SCRIPT_DIR / 'models'}\\`（合并同名目录），然后执行 "
        f"`{SCRIPT_DIR / 'ark.cmd'} state disk --cut {name}`，再 `{SCRIPT_DIR / 'ark.cmd'} verify --hash`。",
        f"- 如果只想重新下载：直接执行 `{SCRIPT_DIR / 'ark.cmd'} state disk --cut {name}`，下次 `sync` 会补回缺失的来源。",
        "",
        "## 文件索引（详细机读版见同目录 index.yaml）",
        "",
    ]
    for i, it in enumerate(items, 1):
        lines.append(f"### {i}. {it['name'] or it['key']} · `{it['key']}` / {it['source_id']}")
        lines.append("")
        lines.append(f"- 分类：{it['category_cn']}（`{it['category']}`）；档位：{it['tier']}；许可：{it.get('license') or '未注明'}")
        if it.get("about"):
            lines.append(f"- 是什么：{it['about']}")
        lines.append(f"- 来源：{it['site']} [{it['repo']}]({it['url']})；角色：{it.get('role') or '-'}；"
                     f"修订：`{it.get('revision') or '-'}`")
        lines.append(f"- 下载时间：{it.get('downloaded_at') or '-'}；体积：{it['gb']:.2f} GB（{it['bytes']} 字节，"
                     f"{len(it['files'])} 个文件）")
        lines.append(f"- 还原到：`{it['restore_to']}`；主页：{it['homepage']}")
        lines.append("")
        lines.append("| 文件 | 大小 (GB) | SHA256（前 16 位） |")
        lines.append("|---|---:|---|")
        for f in it["files"]:
            sha = (f.get("sha256") or "")[:16] or "（无，仅校验大小）"
            lines.append(f"| `{f['path']}` | {f['size'] / GB:.3f} | {sha} |")
        lines.append("")
    return "\n".join(lines) + "\n"


def _resolve_targets(cat: dict, targets):
    out, seen, missing = [], set(), []
    for t in targets:
        t = str(t).strip()
        hit = False
        for e in cat["models"]:
            for s in e.get("sources", []):
                if t == src_key(e, s) or t == e["key"]:
                    hit = True
                    k = src_key(e, s)
                    if k not in seen:
                        seen.add(k)
                        out.append((e, s))
        if not hit:
            missing.append(t)
    return out, missing


def cmd_cut(cat: dict, args) -> int:
    root = archive_root(cat, args)
    name = str(args.name).strip()
    if not re.fullmatch(r"[A-Za-z0-9._\-]+", name):
        print("卷名只能包含字母、数字和 . _ -（例如 T2026-01）")
        return 1
    led = load_ledger()
    if name in (led.get("cuts") or {}):
        print(f"卷名已存在：{name}。要重切请换卷名，或先 ark state disk --cut {name}")
        return 1
    cut_dir = Path(args.dest) if args.dest else (SCRIPT_DIR / "cuts" / name)
    if cut_dir.exists() and any(cut_dir.iterdir()):
        print(f"输出目录已存在且非空：{cut_dir}")
        return 1
    try:
        cap = parse_size(args.size)
    except ValueError as ex:
        print(str(ex))
        return 1
    margin = float(getattr(args, "margin", 0.97))
    if not (0.5 <= margin <= 1.0):
        print("--margin 应在 0.5 ~ 1.0 之间（例如 0.97 表示只用 97% 容量）")
        return 1
    budget = int(cap * margin)
    policy = getattr(args, "policy", "category") or "category"

    lock_file = lock_path()
    locked = False
    if not args.dry_run:
        ok, holder = acquire_lock(lock_file)
        if not ok:
            print(f"同步进程正在运行（PID {holder}）。请先停止 sync 再切卷，避免切走正在读写的文件。")
            return 2
        locked = True
    try:
        entries = filter_entries(cat, args.tier, args.category, parse_only(args.only))
        include_opt = bool(getattr(args, "include_optional", False))
        cats_order, groups = [], {}
        only = parse_only(getattr(args, "only", None))
        for e in entries:
            for s in e.get("sources", []):
                if not source_allowed(only, e, s):
                    continue
                if s.get("optional") and not include_opt:
                    continue
                if tape_mark(led, e, s):
                    continue
                d = source_path(root, e, s)
                sm = stash_mark(led, e, s)
                if sm:  # 已 stash 移出：不要求文件在盘，用 stash 记录里的 marker 参与选卷
                    m = sm.get("marker") or {}
                    size = int(sm.get("bytes") or sum(int(f.get("size") or 0) for f in (m.get("files") or [])))
                    if e["category"] not in groups:
                        groups[e["category"]] = []
                        cats_order.append(e["category"])
                    groups[e["category"]].append({"entry": e, "source": s, "dir": d, "marker": m,
                                                  "size": size, "stash": True, "stash_at": sm.get("at", "")})
                    continue
                st, m, missing, actual = local_state(d)
                if st != "COMPLETE" or has_aria2_ctl(d):
                    continue
                size = sum(int(f.get("size") or 0) for f in (m or {}).get("files", [])) or actual
                if e["category"] not in groups:
                    groups[e["category"]] = []
                    cats_order.append(e["category"])
                groups[e["category"]].append({"entry": e, "source": s, "dir": d, "marker": m, "size": size})
        if not any(groups.values()):
            print("没有可切的来源：需要有已完整归档、无 .aria2 残留、且未被标记磁带的来源。")
            return 1

        chosen, used = [], 0
        pick_raw = getattr(args, "pick", None)
        policy_txt = {"category": "按分类连续装入", "greedy": "按清单顺序贪心装入"}.get(policy, policy)
        if pick_raw:
            # --pick 精确点名（优先于自动选材）：按给出的顺序原样装入，不再自动补选；仍校验可切状态与预算
            toks = [x.strip() for x in str(pick_raw).split(",") if x.strip()]
            all_items = [it for c in cats_order for it in groups[c]]
            lacks = []
            for tok in toks:
                hit = False
                for it in all_items:
                    e_, s_ = it["entry"], it["source"]
                    if tok in (e_.get("key"), e_.get("name"), f"{e_.get('key')}/{s_.get('id')}"):
                        hit = True
                        if it not in chosen:
                            chosen.append(it)
                            used += it["size"]
                if not hit:
                    lacks.append(tok)
            if lacks:
                print("--pick 点名但不可切的来源（未完成 / 已上磁带 / 不存在 / 被其他筛选排除）：")
                for tok in lacks:
                    print(f"  {tok}")
                return 1
            if used > budget:
                print(f"--pick 合计 {fmt_gb(used)}，超出预算 {fmt_gb(used - budget)}"
                      f"（预算 {fmt_gb(budget)} = --size {args.size} × {margin:.0%}）；请去掉几个来源，或调大 --margin/--size。")
                return 1
            policy_txt = "按 --pick 点名装入"
        else:
            for c in cats_order:
                for it in groups[c]:
                    if used + it["size"] <= budget:
                        chosen.append(it)
                        used += it["size"]
                    elif policy == "category":
                        break  # 同一分类遇到第一个装不下的条目就停止本分类，不跳着挑后面的小件
            if not chosen:
                print(f"预算 {budget / GB:,.1f} GiB（--size {args.size} × {margin:.0%}）放不下任何单个来源；"
                      f"可调大 --size / --margin，或用 --only / --pick 指定小一点的条目。")
                return 1

        print(f"[切卷 {name}] 容量 {args.size} → 预算 {budget / GB:,.1f} GiB（留 {(1 - margin) * 100:.0f}% 余量）；"
              f"策略：{policy_txt}")
        print("-" * 100)
        cum = 0
        for it in chosen:
            cum += it["size"]
            e, s = it["entry"], it["source"]
            print(f"  {CATEGORY_CN.get(e['category'], e['category']):<12} {src_key(e, s):<42} "
                  f"{it['size'] / GB:8.2f}G  累计 {cum / GB:8.1f}G" + ("   [stash]" if it.get("stash") else ""))
        print("-" * 100)
        print(f"选中 {len(chosen)} 个来源，合计 {fmt_gb(used)}；占预算 {used / budget * 100:.1f}%（余 {fmt_gb(budget - used)}）")
        if args.dry_run:
            print("[演练] 未移动任何文件；确认无误后去掉 --dry-run 再执行。")
            return 0

        now = now_str()
        cut_rec = {
            "name": name, "created_at": now, "capacity": str(args.size),
            "budget_bytes": budget, "used_bytes": used,
            "fill_ratio": round(used / budget, 4) if budget else 0.0,
            "policy": ("pick" if pick_raw else policy), "dir": str(cut_dir),
            "sources": [src_key(it["entry"], it["source"]) for it in chosen],
        }
        # 1) 先登记磁带状态：sync 一看到标记就跳过，不会因为目录被移走而重新下载
        led["cuts"][name] = cut_rec
        for it in chosen:
            rec_s = {"cut": name, "offloaded_at": now, "bytes": it["size"]}
            if it.get("stash"):
                rec_s["stash_at"] = it.get("stash_at") or ""
            led["sources"][src_key(it["entry"], it["source"])] = rec_s
        save_ledger(led)

        # 2) 建目录，写详细索引 / README / SHA256SUMS
        models_dir = cut_dir / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        items, sums = [], []
        for it in chosen:
            e, s, d = it["entry"], it["source"], it["dir"]
            rel = d.relative_to(root).as_posix()
            site = s.get("site", "hf")
            url = (f"https://huggingface.co/{s['repo']}" if site == "hf"
                   else f"https://www.modelscope.cn/models/{s['repo']}")
            files = []
            for f in (it["marker"].get("files") or []):
                sha = f.get("sha256")
                files.append({"path": f["path"], "size": int(f.get("size") or 0), "sha256": sha})
                if sha:
                    sums.append(f"{sha}  models/{rel}/{f['path']}")
            item = {
                "key": e["key"], "name": e.get("name"), "category": e.get("category"),
                "category_cn": CATEGORY_CN.get(e.get("category"), e.get("category")),
                "tier": e.get("tier"), "tags": list(e.get("tags") or []), "license": e.get("license"),
                "about": " ".join(str(e.get("about", "")).split()),
                "homepage": e.get("homepage") or url,
                "source_id": src_ident(e, s), "site": site, "repo": s.get("repo"),
                "role": s.get("role"), "url": url,
                "revision": (it["marker"] or {}).get("revision"),
                "downloaded_at": (it["marker"] or {}).get("downloaded_at"),
                "bytes": it["size"], "gb": round(it["size"] / GB, 3),
                "restore_to": f"models/{rel}", "files": files,
            }
            if it.get("stash"):
                item["stash_at"] = it.get("stash_at") or ""   # 文件暂存在别处的实际目录
            items.append(item)
        index = {
            "schema": 1,
            "cut": {k: v for k, v in cut_rec.items() if k != "sources"},
            "total_bytes": used, "total_gb": round(used / GB, 3),
            "sources": items,
        }
        (cut_dir / "index.yaml").write_text(
            yaml.safe_dump(index, allow_unicode=True, sort_keys=False), encoding="utf-8")
        (cut_dir / "SHA256SUMS").write_text("\n".join(sums) + ("\n" if sums else ""), encoding="utf-8")
        (cut_dir / "README.md").write_text(render_cut_readme(cut_rec, items), encoding="utf-8")

        # 3) 移动文件（同盘 rename，秒完成）；单个失败则撤销该来源的磁带标记
        #    stash 来源的文件留在原处不动，只并入索引与台账
        moved, kept_stash, errors = 0, 0, []
        for it in chosen:
            k = src_key(it["entry"], it["source"])
            dst = models_dir / it["dir"].relative_to(root)
            if it.get("stash"):
                led["stash"].pop(k, None)
                kept_stash += 1
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(it["dir"]), str(dst))
                moved += 1
            except Exception as ex:
                errors.append(f"{k}: {ex}")
                led["sources"].pop(k, None)
                if k in cut_rec["sources"]:
                    cut_rec["sources"].remove(k)
        cut_rec["moved"] = moved
        cut_rec["used_bytes"] = sum(int((led["sources"].get(k) or {}).get("bytes") or 0) for k in cut_rec["sources"])
        save_ledger(led)
        write_manifest(cat, root)

        print(f"已移入切出目录：{moved}/{len(chosen)} 个来源 → {cut_dir}")
        if kept_stash:
            print(f"其中 {kept_stash} 个来自 stash 暂存：文件未搬动，留在原处（见 index.yaml 的 stash_at；"
                  f"校验时到 stash 根目录执行 sha256sum -c，路径同样是 models/...）")
        print(f"  索引文件：index.yaml（机读明细）、README.md（人读说明）、SHA256SUMS（{len(sums)} 个文件）")
        if errors:
            print("以下来源移动失败、已撤销磁带标记：")
            for x in errors:
                print("  " + x)
        print(f"下一步：把 {cut_dir} 整体拷到磁带并校验（sha256sum -c SHA256SUMS），"
              f"确认后删除该目录即可释放约 {fmt_gb(used)}。")
        print(f"之后：该卷来源被 sync 视为已归档、不再下载；恢复或重新下载：ark state disk --cut {name}")
        return 0
    finally:
        if locked:
            release_lock(lock_file)


def cmd_stash(cat: dict, args) -> int:
    """stash：把已完整归档的来源移出下载盘（记台账 stash，未归卷），之后 cut 仍可把它们选进卷。
    --undo: 只解除 stash 标记，不动文件。"""
    root = archive_root(cat, args)
    led = load_ledger()

    undo = getattr(args, "undo", None)
    if undo:
        items, missing = _resolve_targets(cat, undo)
        for t in missing:
            print(f"[警告] 未找到来源: {t}")
        removed = 0
        for e, s in items:
            k = src_key(e, s)
            rec = led["stash"].pop(k, None)
            if rec is not None:
                print(f"  [解除 stash] {k}  （文件仍在 {rec.get('at', '')}）")
                removed += 1
        save_ledger(led)
        print(f"已解除 stash 标记 {removed} 个；它们恢复为普通来源（文件不在原目录则下次 sync 会重新下载）。")
        return 0

    to_raw = str(getattr(args, "to", "") or "").strip()
    if not to_raw:
        print("用法: archive.py stash --to <目标根目录> [--pick key[,key/source...]]  或  archive.py stash --undo <key|key/source>...")
        return 1
    to_root = Path(to_raw)
    if not to_root.is_absolute():
        to_root = (SCRIPT_DIR / to_root).resolve()

    locked = False
    if not args.dry_run:
        ok, holder = acquire_lock(lock_path())
        if not ok:
            print(f"同步进程正在运行（PID {holder}）。请先停止 sync 再 stash，避免移走正在读写的文件。")
            return 2
        locked = True
    try:
        entries = filter_entries(cat, args.tier, args.category, parse_only(args.only))
        only = parse_only(getattr(args, "only", None))
        include_opt = bool(getattr(args, "include_optional", False))
        cands = []
        for e in entries:
            for s in e.get("sources", []):
                if not source_allowed(only, e, s):
                    continue
                if s.get("optional") and not include_opt:
                    continue
                if tape_mark(led, e, s) or stash_mark(led, e, s):
                    continue
                d = source_path(root, e, s)
                st, m, missing, actual = local_state(d)
                if st != "COMPLETE" or has_aria2_ctl(d):
                    continue
                size = sum(int(f.get("size") or 0) for f in (m or {}).get("files", [])) or actual
                cands.append({"entry": e, "source": s, "dir": d, "marker": m, "size": size})

        pick_raw = getattr(args, "pick", None)
        if pick_raw:
            toks = [x.strip() for x in str(pick_raw).split(",") if x.strip()]
            chosen, lacks = [], []
            for tok in toks:
                hit = False
                for it in cands:
                    e_, s_ = it["entry"], it["source"]
                    if tok in (e_.get("key"), e_.get("name"), f"{e_.get('key')}/{s_.get('id')}"):
                        hit = True
                        if it not in chosen:
                            chosen.append(it)
                if not hit:
                    lacks.append(tok)
            if lacks:
                print("--pick 点名但不可 stash 的来源（未完成 / 已上磁带 / 已在 stash / 不存在）：")
                for tok in lacks:
                    print(f"  {tok}")
                return 1
        else:
            chosen = cands
        if not chosen:
            print("没有可 stash 的来源（需要已完整归档、未被磁带或 stash 标记、无 .aria2 残留）。")
            return 1

        total = sum(it["size"] for it in chosen)
        print(f"[stash → {to_root}] 选中 {len(chosen)} 个来源，合计 {fmt_gb(total)}")
        for it in chosen:
            e, s = it["entry"], it["source"]
            rel = it["dir"].relative_to(root)
            print(f"  {CATEGORY_CN.get(e['category'], e['category']):<12} {src_key(e, s):<42} "
                  f"{it['size'] / GB:8.2f}G  →  {to_root / 'models' / rel}")
        if args.dry_run:
            print("[演练] 未移动任何文件；去掉 --dry-run 再执行。")
            return 0

        now = now_str()
        moved, errors = 0, []
        for it in chosen:
            e, s = it["entry"], it["source"]
            k = src_key(e, s)
            rel = it["dir"].relative_to(root)
            dst = to_root / "models" / rel
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(it["dir"]), str(dst))
            except Exception as ex:
                errors.append(f"{k}: {ex}")
                continue
            led["stash"][k] = {"at": str(dst), "stashed_at": now, "bytes": it["size"],
                               "marker": it["marker"]}
            moved += 1
        save_ledger(led)
        write_manifest(cat, root)
        print(f"已 stash 移出 {moved}/{len(chosen)} 个来源 → {to_root / 'models'}")
        if errors:
            print("以下来源移动失败（未记 stash）：")
            for x in errors:
                print("  " + x)
        print("之后 cut --pick ... 会把 stash 的来源一起算进卷（文件留在原处不搬）；"
              "解除 stash：archive.py stash --undo <key|key/source>...")
        return 0 if not errors else 1
    finally:
        if locked:
            release_lock(lock_path())


def cmd_state(cat: dict, args) -> int:
    root = archive_root(cat, args)
    led = load_ledger()
    act = args.action
    cuts = led["cuts"]
    srcs = led["sources"]

    if act == "list":
        if not cuts and not srcs and not (led.get("stash") or {}):
            print("尚无磁带标记（tape_ledger.yaml 为空）。")
            return 0
        for name, rec in cuts.items():
            print(f"[卷 {name}] 切于 {rec.get('created_at', '?')}  容量 {rec.get('capacity', '?')}  "
                  f"{len(rec.get('sources') or [])} 来源  {int(rec.get('used_bytes') or 0) / GB:,.1f}G  "
                  f"策略 {rec.get('policy', '?')}  dir={rec.get('dir', '')}")
            for k in rec.get("sources") or []:
                m = srcs.get(k) or {}
                print(f"    {k:<42} {int(m.get('bytes') or 0) / GB:8.2f}G  {m.get('offloaded_at', '')}")
        tracked = {k for rec in cuts.values() for k in (rec.get("sources") or [])}
        for k, m in srcs.items():
            if k not in tracked:
                print(f"[未归类] {k}  {int(m.get('bytes') or 0) / GB:.2f}G  {m.get('offloaded_at', '')}")
        for k, m in (led.get("stash") or {}).items():
            print(f"[暂存 stash] {k}  {int(m.get('bytes') or 0) / GB:.2f}G  在 {m.get('at', '')}（{m.get('stashed_at', '')}）")
        return 0

    if act == "disk":
        removed = []
        if args.cut:
            name = args.cut
            rec = cuts.get(name)
            if not rec:
                print(f"没有名为 {name} 的卷")
                return 1
            # 若切出目录还在本地，自动把其中的 models 移回（仅当本地对应位置为空）
            cdir = Path(rec.get("dir") or (SCRIPT_DIR / "cuts" / name)) / "models"
            lookup = {src_key(e, s): (e, s) for e in cat["models"] for s in e.get("sources", [])}
            if cdir.exists():
                for k in list(rec.get("sources") or []):
                    hit = lookup.get(k)
                    if not hit:
                        continue
                    e, s = hit
                    src_d = source_path(root, e, s)
                    cut_d = cdir / e["category"] / e["key"] / src_ident(e, s)
                    if cut_d.exists() and not src_d.exists():
                        src_d.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(cut_d), str(src_d))
                        print(f"  [移回] {k} → {src_d}")
            for k in list(rec.get("sources") or []):
                if srcs.pop(k, None) is not None:
                    removed.append(k)
            cuts.pop(name, None)
        else:
            if not args.target:
                print("用法: ark state disk <key|key/source>...  或  ark state disk --cut <卷名>")
                return 1
            items, missing = _resolve_targets(cat, args.target)
            for t in missing:
                print(f"[警告] 未找到来源: {t}")
            for e, s in items:
                k = src_key(e, s)
                if srcs.pop(k, None) is not None:
                    removed.append(k)
                    for rec in cuts.values():
                        if k in (rec.get("sources") or []):
                            rec["sources"].remove(k)
        save_ledger(led)
        if removed:
            print(f"已解除磁带标记 {len(removed)} 个：")
            for k in removed:
                print("  " + k)
            print("它们已恢复为普通来源：文件在盘则直接复用，不在盘则下次 sync 会重新下载。")
        else:
            print("没有需要解除的磁带标记。")
        return 0

    if act == "tape":
        if not args.target:
            print("用法: ark state tape <key|key/source>... [--cut 卷名]（只改状态，不移动文件）")
            return 1
        name = args.cut or "manual"
        items, missing = _resolve_targets(cat, args.target)
        for t in missing:
            print(f"[警告] 未找到来源: {t}")
        rec = cuts.get(name)
        if rec is None:
            rec = {"name": name, "created_at": now_str(), "capacity": "manual", "budget_bytes": 0,
                   "used_bytes": 0, "fill_ratio": 0.0, "policy": "manual", "dir": "", "sources": []}
            cuts[name] = rec
        added = 0
        for e, s in items:
            k = src_key(e, s)
            if k in srcs:
                continue
            d = source_path(root, e, s)
            st, m, _, actual = local_state(d)
            size = sum(int(f.get("size") or 0) for f in (m or {}).get("files", [])) if m else actual
            srcs[k] = {"cut": name, "offloaded_at": now_str(), "bytes": size}
            if k not in rec["sources"]:
                rec["sources"].append(k)
            added += 1
        rec["used_bytes"] = sum(int((srcs.get(k) or {}).get("bytes") or 0) for k in rec["sources"])
        save_ledger(led)
        print(f"已标记 {added} 个来源为磁带状态（卷 {name}）。注意：只改状态、不移动文件；"
              f"之后 sync 会跳过它们，直到用 ark state disk 解除。")
        return 0
    return 1


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(prog="archive.py", description="ModelArk：catalog.yaml 驱动的模型归档工具")
    p.add_argument("--catalog", default=str(SCRIPT_DIR / "catalog.yaml"), help="清单文件路径")
    p.add_argument("--root", default=None, help="覆盖清单中的 archive_root")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_filters(sp):
        sp.add_argument("--tier", type=int, help="只处理档位 <= N 的条目 (1=精简 2=推荐 3=全量 4=破甲)")
        sp.add_argument("--category", help="只处理某个分类，如 llm-current")
        sp.add_argument("--only", help="只处理指定 key（逗号分隔）；也可写 key/source 只挑某个来源，如 glm-5.3-flash/original")

    sp = sub.add_parser("status", help="本地查看每个来源的归档状态")
    add_filters(sp)

    sp = sub.add_parser("plan", help="演练：查询远端，说明会下载什么（不下载）")
    add_filters(sp)
    sp.add_argument("--include-optional", action="store_true")
    sp.add_argument("--check-update", action="store_true")

    sp = sub.add_parser("sync", help="执行下载/补全")
    add_filters(sp)
    sp.add_argument("--dry-run", action="store_true", help="同 plan：只看不下")
    sp.add_argument("--include-optional", action="store_true", help="同时处理 optional: true 的选配来源")
    sp.add_argument("--update", action="store_true", help="对已完整来源检查上游并更新到最新修订")
    sp.add_argument("--check-update", action="store_true", help="顺便报告哪些已归档来源上游有更新")

    sp = sub.add_parser("verify", help="校验本地文件完整性与 SHA256")
    add_filters(sp)
    sp.add_argument("--hash", action="store_true", help="逐文件计算 SHA256（大模型耗时较长）")

    sp = sub.add_parser("index", help="由清单生成 INDEX.md 与 manifest.csv")
    add_filters(sp)

    sp = sub.add_parser("scan", help="扫描 HF 新发布模型，生成候选报告")
    sp.add_argument("--days", type=int)
    sp.add_argument("--min-likes", type=int)

    sp = sub.add_parser("cut", help="按指定容量切出一卷待上磁带的目录（移动文件 + 写索引 + 标记状态）")
    add_filters(sp)
    sp.add_argument("--size", required=True, help="卷标称容量，如 2.5T / 1.5T（十进制 TB；也可 2200Gi）")
    sp.add_argument("--name", required=True, help="卷名，也是切出目录名，如 T2026-01")
    sp.add_argument("--dest", default=None, help="切出目录（默认 <项目>\\cuts\\<卷名>）")
    sp.add_argument("--margin", type=float, default=0.97, help="容量预算系数（默认 0.97，即只用 97%%）")
    sp.add_argument("--policy", choices=["category", "greedy"], default="category",
                    help="选材策略：category=按分类连续装入（默认，不跳选）；greedy=按清单顺序尽量填满")
    sp.add_argument("--pick", default=None,
                    help="精确点名本卷内容（优先于自动选材），逗号分隔：key 或 name = 整条条目的全部来源；"
                         "key/source = 只点这一个来源。按写的顺序装入，仍校验可切状态与容量预算")
    sp.add_argument("--include-optional", action="store_true")
    sp.add_argument("--dry-run", action="store_true", help="只预览会选中哪些来源，不移动文件")

    sp = sub.add_parser("stash", help="把已归档来源移出下载盘并记为 stash（之后 cut 仍可把它们选进卷）")
    add_filters(sp)
    sp.add_argument("--to", default=None, help="stash 根目录（其下生成 models\\<category>\\<key>\\<source>）")
    sp.add_argument("--pick", default=None,
                    help="精确点名，逗号分隔：key / name / key/source；不写则按筛选条件选全部可 stash 来源")
    sp.add_argument("--undo", nargs="+", default=None, metavar="KEY", help="解除 stash 标记（不移动文件）")
    sp.add_argument("--include-optional", action="store_true")
    sp.add_argument("--dry-run", action="store_true", help="只预览，不移动文件")

    sp = sub.add_parser("state", help="查看/修改磁带状态（list / disk / tape）")
    sp.add_argument("action", choices=["list", "disk", "tape"])
    sp.add_argument("target", nargs="*", help="来源：条目key 或 条目key/来源id（可多个）")
    sp.add_argument("--cut", default=None,
                    help="卷名：disk 时表示整卷解除；tape 时为归属卷名（默认 manual）")

    sp = sub.add_parser("ui", help="启动本地 Web 监控台（浏览器实时查看进度/速度/队列）")
    sp.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    sp.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    return p


def main():
    args = build_parser().parse_args()
    cat = load_catalog(Path(args.catalog))
    if args.cmd == "status":
        sys.exit(cmd_status(cat, args))
    if args.cmd == "verify":
        sys.exit(cmd_verify(cat, args))
    if args.cmd == "index":
        sys.exit(cmd_index(cat, args))
    if args.cmd in ("sync", "plan"):
        if args.cmd == "plan":
            args.dry_run = True
            if not hasattr(args, "update"):
                args.update = False
        sys.exit(cmd_sync(cat, args))
    if args.cmd == "scan":
        sys.exit(cmd_scan(cat, args))
    if args.cmd == "cut":
        sys.exit(cmd_cut(cat, args))
    if args.cmd == "stash":
        sys.exit(cmd_stash(cat, args))
    if args.cmd == "state":
        sys.exit(cmd_state(cat, args))
    if args.cmd == "ui":
        from ui import serve as ui_serve
        root = archive_root(cat, args)
        sys.exit(ui_serve(cat, root, port=args.port, open_browser=not getattr(args, "no_open", False)))
    sys.exit(2)


if __name__ == "__main__":
    main()