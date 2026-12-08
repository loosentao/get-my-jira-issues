#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
列出 Jira 中当前登录用户名下的工单（需自行提供 Jira 地址与 Token，见 README / 使用说明）。

交互（双击或在终端里运行后）：
    回车            刷新（重跑当前查询）
    s 关键词         按标题摘要模糊搜索（不区分大小写）
    sa 名字          按经办人（assignee）搜索（自动按名字/显示名/邮箱匹配）
    sr 名字          按报告人（reporter）搜索（自动按名字/显示名/邮箱匹配）
    sb 名字          按经办人或报告人搜索（自动按名字/显示名/邮箱匹配）
    sc 名字          按创建人（creator）搜索（自动按名字/显示名/邮箱匹配）
    sk 关键词         同时按标题+描述搜索（不区分大小写）
    me / mine        回到“我的工单”默认视图
    d               下载当前列表全部附件
    d DCHN-14552    下载指定工单（也可直接输入工单号 DCHN-14552）
    q               退出
    Ctrl+点击 工单号   打开网页
    Ctrl+点击 FILE 数  下载该单全部附件 —— 下载进度直接显示在当前窗口，不弹新窗口

搜索默认覆盖所有状态（含已解决/已关闭），条数上限见 --max-results（默认 100）。

命令行：
    python get_my_jira_issues_token.py --install-protocol          # 一次性：注册 jira-dl:// 协议（当前用户，无需管理员）
    python get_my_jira_issues_token.py --uninstall-protocol
    python get_my_jira_issues_token.py -d                           # 列出后自动下载全部附件
    python get_my_jira_issues_token.py --download-key DCHN-14552   # 直接下载指定工单附件后退出
    python get_my_jira_issues_token.py -c my.csv --no-pause        # 导出 CSV，单次运行
    python get_my_jira_issues_token.py --raw                       # 原始 JSON

附件保存到系统「下载」目录（跟随重定向，如 D:\\Downloads）下的 <工单号>/ 子目录，同名同大小自动跳过。
注意：本文件含个人 Token，勿提交到仓库或外发。设置环境变量 JIRA_TOKEN 或传 --token 可覆盖内置值。
仅依赖 Python 3.9+ 标准库。
"""
import argparse
import base64
import concurrent.futures
import csv
import getpass
import glob
import gzip
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime
from urllib import error, request
from urllib.parse import quote, urlsplit

# Jira 地址不再硬编码：优先环境变量 JIRA_SERVER，否则用 -s/--server 传入，例如 https://jira.example.com
DEFAULT_SERVER = os.environ.get("JIRA_SERVER", "")
DEFAULT_JQL = "assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"
EMBEDDED_TOKEN = "你的token"
FIELDS = ["summary", "status", "priority", "issuetype", "project", "updated", "duedate", "attachment"]
PAGE_SIZE = 100
CSV_HEADER = ["工单", "项目", "类型", "状态", "优先级", "更新时间", "截止日期", "附件数", "摘要", "链接"]

# ---------- 终端颜色（非 tty / 无控制台时自动关闭） ----------
def _isatty():
    return bool(sys.stdout is not None and sys.stdout.isatty())


USE_COLOR = _isatty()
if USE_COLOR and os.name == "nt":
    os.system("")  # 让 Windows 旧控制台启用 ANSI 转义


def c(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def red(s): return c(s, 31)
def green(s): return c(s, 32)
def yellow(s): return c(s, 33)
def cyan(s): return c(s, 36)
def dim(s): return c(s, 2)


def supports_osc8():
    """已知支持 OSC 8 超链接的终端；其它终端只要是在 tty 里跑也照常输出链接
    （不认识的终端会静默忽略 OSC 8 序列，不会出乱码），所以这里只用于提示信息"""
    if os.environ.get("WT_SESSION") or os.environ.get("WT_PROFILE_ID"):
        return True
    tp = os.environ.get("TERM_PROGRAM", "").lower()
    return tp in ("vscode", "wezterm", "hyper", "iterm.app", "ghostty", "kitty", "alacritty")


def link(text, url):
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


# ---------- Jira 客户端 ----------
class JiraClient:
    def __init__(self, server, token=None, user=None, password=None, insecure=False):
        if not server:
            raise SystemExit(red("未指定 Jira 地址：请用 -s/--server 传入，或设置环境变量 JIRA_SERVER，"
                                 "例如 https://jira.example.com"))
        self.server = server.rstrip("/")
        self.headers = {"Accept": "application/json", "Content-Type": "application/json",
                        "Accept-Encoding": "gzip"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        elif user:
            pair = f"{user}:{password or ''}"
            self.headers["Authorization"] = "Basic " + base64.b64encode(pair.encode("utf-8")).decode("ascii")
        else:
            raise SystemExit(red("未提供凭据：请用 --token / --user，或设置环境变量 JIRA_TOKEN。"))
        self.ctx = None
        if insecure:
            self.ctx = ssl.create_default_context()
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE
        # 连接复用（keep-alive）：同一个进程里后续请求不再重复 TCP+TLS 握手（实测每次约省 0.2 s）。
        # 系统若配了 http/https 代理，http.client 不会走代理，就退回 urllib（每次新建连接）。
        u = urlsplit(self.server)
        proxies = request.getproxies()
        self._keepalive = not ((proxies.get("https") or proxies.get("http"))
                               and not request.proxy_bypass(u.hostname or ""))
        self._pool = []                    # 空闲连接（每条连接同一时刻只给一个线程用）
        self._pool_lock = threading.Lock()

    def _conn(self, timeout, fresh=False):
        """取一条连接：池里有就复用，没有（或要求新建）就建。"""
        if not fresh:
            with self._pool_lock:
                while self._pool:
                    conn = self._pool.pop()
                    if conn.sock is not None and conn.sock.fileno() != -1:
                        conn.sock.settimeout(timeout)
                        return conn
                    conn.close()
        u = urlsplit(self.server)
        if u.scheme == "http":
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        else:
            conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout, context=self.ctx)
        conn.connect()
        return conn

    def _release(self, conn):
        """响应已完整读完的连接还回池子；服务器要求关闭或已断开的直接关掉。"""
        if conn.sock is not None and conn.sock.fileno() != -1:
            with self._pool_lock:
                if len(self._pool) < 8:
                    self._pool.append(conn)
                    return
        conn.close()

    def _send(self, method, path, data, headers, timeout):
        """发请求，返回 (response, connection)。池里的连接若被服务器悄悄关掉（空闲超时），
        http.client 会抛 RemoteDisconnected 之类——这时换一条新连接重试一次。"""
        last = None
        for attempt in range(2):
            try:
                conn = self._conn(timeout, fresh=(attempt == 1))
            except OSError as e:            # TCP/TLS 握手失败
                last = e
                continue
            try:
                conn.request(method, path, body=data, headers=headers)
                return conn.getresponse(), conn
            except (http.client.HTTPException, OSError) as e:
                conn.close()
                last = e
        raise ConnectionError(f"{last.__class__.__name__}: {last}")

    def _request(self, path, body=None):
        if not self._keepalive:
            return self._request_urllib(path, body)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            resp, conn = self._send("POST" if data is not None else "GET", path, data, self.headers, 30)
        except ConnectionError as e:
            raise SystemExit(red(f"连接 {self.server}{path} 失败: {e}"))
        try:
            raw = resp.read()
        except (http.client.HTTPException, OSError) as e:
            conn.close()
            raise SystemExit(red(f"读取 {self.server}{path} 失败: {e}"))
        self._release(conn)
        if resp.getheader("Content-Encoding", "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
        if resp.status >= 400:
            hint = {
                400: "JQL 语法错误，请检查 --jql。",
                401: "认证失败：Token 无效/过期，或用户名密码错误。",
                403: "无权限执行该 JQL 或访问该资源。",
                404: "接口不存在，请检查 --server 地址。",
            }.get(resp.status, "")
            raise SystemExit(red(f"Jira 返回 HTTP {resp.status} {hint} ({path})\n"
                                f"{raw.decode('utf-8', 'replace')[:500]}"))
        return json.loads(raw.decode("utf-8"))

    def _request_urllib(self, path, body=None):
        url = self.server + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = request.Request(url, data=data, headers=self.headers,
                              method="POST" if data is not None else "GET")
        try:
            with request.urlopen(req, context=self.ctx, timeout=30) as resp:
                raw = resp.read()
                enc = resp.headers.get("Content-Encoding", "").lower()
        except error.HTTPError as e:
            hint = {
                400: "JQL 语法错误，请检查 --jql。",
                401: "认证失败：Token 无效/过期，或用户名密码错误。",
                403: "无权限执行该 JQL 或访问该资源。",
                404: "接口不存在，请检查 --server 地址。",
            }.get(e.code, "")
            try:
                detail = e.read().decode("utf-8", "replace")[:500]
            except Exception:
                detail = ""
            raise SystemExit(red(f"Jira 返回 HTTP {e.code} {hint} ({path})\n{detail}"))
        except error.URLError as e:
            raise SystemExit(red(f"连接 {url} 失败: {e.reason}"))
        if enc == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
        return json.loads(raw.decode("utf-8"))

    def get(self, path):
        return self._request(path)

    def post(self, path, body):
        return self._request(path, body)

    def download(self, url, dst, expected=0, progress_cb=None, chunk_size=1 << 20, cancel=None):
        """流式下载附件到 dst，每读一块调用 progress_cb(n, total)；cancel 事件被置位时抛 Cancelled；返回字节数"""
        if not self._keepalive:
            return self._download_urllib(url, dst, expected, progress_cb, chunk_size, cancel)
        if url.startswith("/"):
            url = self.server + url
        u = urlsplit(url)
        path = u.path + ("?" + u.query if u.query else "")
        headers = {"Authorization": self.headers["Authorization"]}  # 附件接口不需要 JSON 头
        try:
            resp, conn = self._send("GET", path, None, headers, 120)
        except ConnectionError as e:
            raise SystemExit(red(f"下载失败（网络）: {url} {e}"))
        ok = False
        try:
            if resp.status >= 400:
                raise SystemExit(red(f"下载失败 HTTP {resp.status}: {url}"))
            with open(dst, "wb") as fp:
                total = int(resp.headers.get("Content-Length") or 0) or expected
                n = 0
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    fp.write(chunk)
                    n += len(chunk)
                    if progress_cb:
                        progress_cb(n, total)
                ok = True
                return n
        except Cancelled:
            raise
        except (http.client.HTTPException, OSError) as e:
            raise SystemExit(red(f"下载失败（网络）: {url} {e}"))
        finally:
            if ok:
                self._release(conn)     # 整个响应读完，连接可给下一个附件复用
            else:
                conn.close()

    def _download_urllib(self, url, dst, expected=0, progress_cb=None, chunk_size=1 << 20, cancel=None):
        if url.startswith("/"):
            url = self.server + url
        headers = {"Authorization": self.headers["Authorization"]}  # 附件接口不需要 JSON 头
        req = request.Request(url, headers=headers)
        try:
            with request.urlopen(req, context=self.ctx, timeout=120) as resp, open(dst, "wb") as fp:
                total = int(resp.headers.get("Content-Length") or 0) or expected
                n = 0
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    fp.write(chunk)
                    n += len(chunk)
                    if progress_cb:
                        progress_cb(n, total)
                return n
        except error.HTTPError as e:
            raise SystemExit(red(f"下载失败 HTTP {e.code}: {url}"))
        except error.URLError as e:
            raise SystemExit(red(f"下载失败（网络）: {url} {e.reason}"))


class Cancelled(Exception):
    """用户 Ctrl+C 取消下载"""


def search(client, jql, max_results):
    """分页拉取，返回 (总数, issues 原始列表)"""
    issues, start = [], 0
    while True:
        size = min(PAGE_SIZE, max_results - start)
        resp = client.post("/rest/api/2/search",
                           {"jql": jql, "startAt": start, "maxResults": size, "fields": FIELDS})
        page = resp.get("issues", [])
        issues.extend(page)
        start += len(page)
        if not page or start >= int(resp.get("total", 0)) or start >= max_results:
            return int(resp.get("total", 0)), issues


def _name(obj):
    return obj.get("name", "-") if obj else "-"


def flatten(it, server):
    f = it.get("fields", {})
    updated = (f.get("updated") or "")[:16].replace("T", " ")  # Jira 服务器本地时间
    return {
        "key": it["key"],
        "project": (f.get("project") or {}).get("key", ""),
        "type": _name(f.get("issuetype")),
        "status": _name(f.get("status")),
        "priority": _name(f.get("priority")),
        "due": f.get("duedate") or "",
        "updated": updated,
        "summary": f.get("summary", ""),
        "url": f"{server}/browse/{it['key']}",
        "attachments": [
            {"filename": a.get("filename", "unnamed"), "size": int(a.get("size") or 0),
             "created": (a.get("created") or "")[:10], "content": a.get("content", "")}
            for a in (f.get("attachment") or [])
        ],
    }


# ---------- 表格绘制（中文按 2 列宽） ----------
def dwidth(s):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def pad(s, w):
    return s + " " * max(0, w - dwidth(s))


def trunc(s, w):
    if dwidth(s) <= w:
        return s
    out = ""
    for ch in s:
        if dwidth(out + ch) > w - 1:
            break
        out += ch
    return out + "…"


def prio_color(name):
    """优先级 -> ANSI 颜色：高=红 中=黄 低=灰 其它=青"""
    n = (name or "").lower()
    if "highest" in n or "high" in n or "最高" in n or "严重" in n or "紧急" in n:
        return "31"
    if "medium" in n or "中" in n:
        return "33"
    if "low" in n or "低" in n or "最低" in n:
        return "90"
    return "36"


def status_color(name):
    """状态 -> ANSI 颜色"""
    n = (name or "").lower()
    if any(k in n for k in ("待研发", "待处理", "open", "reopen", "待确认", "new")):
        return "1;33"
    if any(k in n for k in ("解决中", "in progress", "进行中", "处理中")):
        return "36"
    if any(k in n for k in ("验证", "resolved", "已解决", "待验证")):
        return "32"
    if any(k in n for k in ("done", "closed", "关闭", "完成")):
        return "90"
    return "0"


def render_table(rows, osc8=False):
    """列：KEY(点开网页) STATUS PRIORITY TYPE UPDATED DUE FILE(点击下载) SUMMARY(占满剩余)"""
    key_w = max(15, max((len(r["key"]) for r in rows), default=0) + 1)
    cols = [("key", "KEY", key_w, "l"), ("status", "STATUS", 10, "l"), ("priority", "PRIORITY", 8, "l"),
            ("type", "TYPE", 8, "l"), ("updated", "UPDATED", 16, "l"), ("due", "DUE", 10, "l"),
            ("att", "FILE", 4, "l")]
    term_w = shutil.get_terminal_size((120, 24)).columns
    used = sum(w for _, _, w, _ in cols) + 2 * len(cols)
    cols.append(("summary", "SUMMARY", max(10, term_w - 1 - used), "l"))
    total_w = sum(w for _, _, w, _ in cols) + 2 * (len(cols) - 1)

    def cell(r, key, w):
        if key == "att":
            val = str(len(r["attachments"])) if r.get("attachments") else ""
            text = pad(val, w)
            # FILE 列恒为下载链接（jira-dl://），点击后交给 Windows 侧协议下载
            return link(c(text, "4;36"), key_link_url(r)) if (osc8 and val) else text
        if key == "key":
            text = pad(trunc(str(r[key]), w), w)
            styled = c(text, f"4;{prio_color(r['priority'])}") if osc8 else c(text, prio_color(r["priority"]))
            return link(styled, r["url"]) if osc8 else styled           # 工单号 -> 网页
        if key == "priority":
            return c(pad(trunc(str(r[key]), w), w), prio_color(r["priority"]))
        if key == "status":
            return c(pad(trunc(str(r[key]), w), w), status_color(r["status"]))
        if key == "due":
            val = str(r[key])
            if val and val < datetime.now().strftime("%Y-%m-%d"):
                return c(pad(trunc(val, w), w), "1;31")   # 已逾期：红色加粗
        return pad(trunc(str(r[key]), w), w)

    def line(cells, bold=False):
        s = "  ".join(cells)
        return c(s, 1) if bold else s

    out = [line([pad(h, w) for _, h, w, _ in cols], bold=True)]
    out.append("-" * min(term_w - 1, total_w))
    for r in rows:
        out.append(line([cell(r, k, w) for k, _, w, _ in cols]))
    return "\n".join(out)


def write_csv(rows, path):
    with open(path, "w", newline="", encoding="utf-8-sig") as fp:  # utf-8-sig: Excel 直接打开不乱码
        w = csv.writer(fp)
        w.writerow(CSV_HEADER)
        for r in rows:
            w.writerow([r["key"], r["project"], r["type"], r["status"], r["priority"],
                        r["updated"], r["due"], len(r.get("attachments", [])), r["summary"], r["url"]])


# ---------- 结果缓存：启动时先把上次的结果秒开显示，再后台刷新 ----------
CACHE_FILE = os.path.join(tempfile.gettempdir(), "jira_board_cache.json")


def load_cache():
    """返回 (rows, 缓存时间文本) 或 (None, None)"""
    try:
        with open(CACHE_FILE, encoding="utf-8") as fp:
            data = json.load(fp)
        rows = data.get("rows")
        if isinstance(rows, list) and rows:
            return rows, data.get("time", "")
    except Exception:
        pass
    return None, None


def save_cache(rows):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as fp:
            json.dump({"time": f"{datetime.now():%m-%d %H:%M}", "rows": rows}, fp, ensure_ascii=False)
    except Exception:
        pass


# ---------- 附件下载（多线程 + 聚合进度） ----------
def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def safe_filename(name):
    bad = '\\/:*?"<>|\r\n\t'
    out = "".join("_" if ch in bad else ch for ch in name).strip(" .")
    return out or "unnamed"


class Progress:
    """聚合多个并行下载的进度，在当前行刷新显示：总进度 + 进行中的文件"""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}          # label -> [n, total, done]
        self.t0 = time.time()

    def update(self, label, n, total, done=False):
        with self.lock:
            self.items[label] = [n, total, done]

    def render(self):
        with self.lock:
            items = list(self.items.values())
            active = [(l, v) for l, v in self.items.items() if not v[2]][:3]
        done_b = sum(n for n, _, _ in items)
        total_b = sum(t for _, t, _ in items)
        el = max(time.time() - self.t0, 0.001)
        pct = (done_b * 100 // total_b) if total_b else 0
        act = "  ".join(f"{trunc(l.split(' ', 2)[-1], 16)} {n * 100 // t if t else 0}%" for l, (n, t, _) in active)
        total_s = human_size(total_b) if total_b else "?"
        return f"  {human_size(done_b):>10} / {total_s:<10} {pct:3d}%  {done_b / el / (1 << 20):6.1f} MB/s  {act}"

    @staticmethod
    def show(text):
        if not _isatty():
            return
        sys.stdout.write("\r" + pad(trunc(text, shutil.get_terminal_size((120, 24)).columns - 1),
                                   shutil.get_terminal_size((120, 24)).columns - 1))
        sys.stdout.flush()

    @staticmethod
    def clear():
        if _isatty():
            sys.stdout.write("\r" + " " * (shutil.get_terminal_size((120, 24)).columns - 1) + "\r")
            sys.stdout.flush()


def busy(label, fn):
    """在后台线程跑 fn()，期间在当前行刷新 "label … 已用 N s"（Jira 响应忽快忽慢时窗口不会一片空白）；
    fn 抛的异常（包括 SystemExit）会在主线程原样抛出。非 tty 时直接跑。"""
    if not _isatty():
        return fn()
    box = {}

    def run():
        try:
            box["r"] = fn()
        except BaseException as e:  # noqa: BLE001 - 要把 SystemExit 也带回主线程
            box["e"] = e

    th = threading.Thread(target=run, daemon=True)
    th.start()
    t0 = time.time()
    while th.is_alive():
        Progress.show(dim(f"⏳ {label} … 已等待 {time.time() - t0:3.0f} s"))
        th.join(0.5)
    Progress.clear()
    if "e" in box:
        raise box["e"]
    return box.get("r")


def download_attachments(client, rows, base_dir, workers=4):
    """把 rows 的附件下载到 base_dir/<工单号>/，多线程并行；返回 (成功数, 跳过数, 涉及的目录列表)"""
    jobs, dirs, skip = [], [], 0
    for r in rows:
        atts = r.get("attachments") or []
        if not atts:
            print(dim(f"{r['key']}: 无附件"), flush=True)
            continue
        d = os.path.join(base_dir, r["key"])
        os.makedirs(d, exist_ok=True)
        dirs.append(d)
        print(cyan(f"{r['key']}: {len(atts)} 个附件，共 {human_size(sum(a['size'] for a in atts))} -> {d}"), flush=True)
        for idx, a in enumerate(atts, 1):
            dst = os.path.join(d, safe_filename(a["filename"]))
            if os.path.exists(dst) and os.path.getsize(dst) == a["size"]:
                print(dim(f"    [{idx}/{len(atts)}] 已存在，跳过  {a['filename']}"), flush=True)
                skip += 1
                continue
            jobs.append((f"[{idx}/{len(atts)}] {r['key']} {safe_filename(a['filename'])}", a, dst))
    if not jobs:
        return 0, skip, dirs

    prog = Progress()
    cancel = threading.Event()

    def work(label, a, dst):
        prog.update(label, 0, a["size"])          # 先用 Jira 给的大小，总进度第一帧就能显示

        def cb(n, total):
            prog.update(label, n, total)
        try:
            n = client.download(a["content"], dst + ".part", expected=a["size"], progress_cb=cb, cancel=cancel)
            os.replace(dst + ".part", dst)
            prog.update(label, n, n, done=True)
            return label, True, n, None
        except Cancelled:
            prog.update(label, 0, a["size"], done=True)
            _remove_quietly(dst + ".part")
            return label, False, 0, "已取消"
        except SystemExit as e:
            prog.update(label, 0, a["size"], done=True)
            _remove_quietly(dst + ".part")
            return label, False, 0, (e.code if isinstance(e.code, str) else str(e))

    def _remove_quietly(path):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    ok = 0
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers))
    futs = [ex.submit(work, *j) for j in jobs]
    interrupted = False
    try:
        while True:
            pending = sum(1 for f in futs if not f.done())
            if pending == 0:
                break
            Progress.show(f"⏳ 并行 {pending} 个  " + prog.render())
            time.sleep(0.5)
    except KeyboardInterrupt:
        # Ctrl+C：立刻让所有下载线程停下来（每读一块前检查 cancel），不等它们自然跑完
        interrupted = True
        cancel.set()
        ex.shutdown(wait=False, cancel_futures=True)
        deadline = time.time() + 5            # 最多等 5 s（线程阻塞在一次网络读里时最长要等到读返回）
        while any(not f.done() for f in futs) and time.time() < deadline:
            time.sleep(0.1)
    finally:
        Progress.clear()
        ex.shutdown(wait=False, cancel_futures=True)

    for f, (label, a, dst) in zip(futs, jobs):
        if f.cancelled() or not f.done():
            _remove_quietly(dst + ".part")     # 还没停下的线程会在下一次 cancel 检查时自行退出
            print(red(f"    {label}  已取消"), flush=True)
            continue
        try:
            label, success, n, err = f.result()
        except concurrent.futures.CancelledError:
            print(red(f"    {label}  已取消"), flush=True)
            continue
        except Exception as e:               # 单个附件出任何异常都不拖垮整体
            print(red(f"    {label}  失败: {type(e).__name__}: {e}"), flush=True)
            continue
        if success:
            ok += 1
            print(green(f"    {label}  已下载 ({human_size(n)})"), flush=True)
        else:
            print(red(f"    {label}  {err}"), flush=True)
    if interrupted:
        print(yellow("下载已被 Ctrl+C 取消：已下完的保留，未下完的已清理；再点一次 FILE 会只下没下完的（已下完的自动跳过）"), flush=True)
    return ok, skip, dirs


def open_in_explorer(path):
    if os.name == "nt" and os.path.isdir(path):
        os.startfile(path)


# ---------- Ctrl+点击下载：自定义协议 jira-dl://<工单号> + 请求队列 ----------
PROTOCOL = "jira-dl"
PROTOCOL_REG = r"Software\Classes\jira-dl"
QUEUE_DIR = os.path.join(tempfile.gettempdir(), "jira_dl_queue")
ALIVE_FILE = os.path.join(QUEUE_DIR, ".alive")


def _is_wsl():
    """是否运行在 WSL (Windows Subsystem for Linux) 里"""
    try:
        with open("/proc/version", encoding="utf-8") as f:
            return "microsoft" in f.read().lower()
    except Exception:
        return False


def protocol_installed():
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROTOCOL_REG + r"\shell\open\command"):
                return True
        except OSError:
            return False
    # WSL：点击链接最终由 Windows 侧的 jira-dl 协议处理，用 reg.exe 查 Windows 注册表
    if _is_wsl():
        for exe in ("reg.exe", "/mnt/c/Windows/System32/reg.exe"):
            try:
                r = subprocess.run([exe, "query", r"HKCU\Software\Classes\jira-dl\shell\open\command"],
                                   capture_output=True, text=True, timeout=15)
                if r.returncode == 0:
                    return True
            except Exception:
                continue
    return False


PROTOCOL_INSTALLED = protocol_installed()


def key_link_url(r):
    """FILE 列背后的链接：恒为 jira-dl://（点击后由 Windows 侧协议处理下载）"""
    return f"{PROTOCOL}://{r['key']}"


def windowed_launcher():
    """返回一个'无窗口'启动命令前缀：优先 pyw.exe，其次 pythonw.exe"""
    home = os.path.expanduser("~")
    pyw = os.path.join(home, r"AppData\Local\Programs\Python\Launcher\pyw.exe")
    if os.path.exists(pyw):
        return f'"{pyw}" -3'
    py = os.path.join(home, r"AppData\Local\Programs\Python\Launcher\py.exe")
    try:
        out = subprocess.run([py, "-3", "-c", "import sys;print(sys.executable)"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        cand = os.path.join(os.path.dirname(out), "pythonw.exe")
        if out and os.path.exists(cand):
            return f'"{cand}"'
    except Exception:
        pass
    return f'"{sys.executable.replace("python.exe", "pythonw.exe")}"'


def install_protocol():
    """把 jira-dl:// 协议注册到当前用户（HKCU，不需要管理员），处理器为无窗口 pythonw"""
    import winreg
    script = os.path.abspath(__file__)
    cmd = f'{windowed_launcher()} "{script}" --download-key "%1"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, PROTOCOL_REG) as k:
        winreg.SetValue(k, "", winreg.REG_SZ, "URL:Jira 附件下载协议")
        winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, PROTOCOL_REG + r"\shell\open\command") as k:
        winreg.SetValue(k, "", winreg.REG_SZ, cmd)
    print(green(f"已注册协议 {PROTOCOL}:// (当前用户，无窗口处理器)"))
    print(dim(f"  命令: {cmd}"))
    print(dim(f"  卸载: python {os.path.basename(script)} --uninstall-protocol"))


def uninstall_protocol():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROTOCOL_REG) as k:
            winreg.DeleteTree(k, "shell")
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, PROTOCOL_REG)
        print(green(f"已卸载协议 {PROTOCOL}://"))
    except FileNotFoundError:
        print(yellow(f"协议 {PROTOCOL}:// 本来就没注册"))


def parse_protocol_url(u):
    """'jira-dl://DCHN-14552' / 'jira-dl:DCHN-14552' / 'DCHN-14552' -> 'DCHN-14552'"""
    s = u.strip()
    if s.lower().startswith(PROTOCOL + ":"):
        s = s[len(PROTOCOL) + 1:]
    return s.strip("/").upper() or s.upper()


def queue_touch_alive():
    os.makedirs(QUEUE_DIR, exist_ok=True)
    with open(ALIVE_FILE, "w") as fp:
        fp.write(str(time.time()))


def queue_dashboard_alive():
    try:
        return time.time() - os.path.getmtime(ALIVE_FILE) < 4
    except OSError:
        return False


def queue_put(keys):
    os.makedirs(QUEUE_DIR, exist_ok=True)
    name = f"{time.time():.6f}-{os.getpid()}.req"
    with open(os.path.join(QUEUE_DIR, name), "w") as fp:
        json.dump({"keys": keys, "ts": time.time()}, fp)


def queue_pop():
    """取出最早的一个请求（dict 或 None），顺便清理 10 分钟前的过期请求"""
    files = sorted(glob.glob(os.path.join(QUEUE_DIR, "*.req")))
    for f in files:
        try:
            if time.time() - os.path.getmtime(f) > 600:
                os.remove(f)
                continue
            with open(f, encoding="utf-8") as fp:
                req = json.load(fp)
            os.remove(f)
            return req
        except Exception:
            continue
    return None


def run_handler(args):
    """被 jira-dl:// 协议调起（或命令行 --download-key）"""
    keys = [parse_protocol_url(k) for k in args.download_key]
    windowed = sys.stdout is None          # pythonw 启动：没有控制台
    if windowed:
        if queue_dashboard_alive():
            queue_put(keys)                # 看板在跑：丢个请求，由看板在当前窗口下载
            return
        # 看板没在跑：拉起一个控制台版去下载，让用户能看到进度
        home = os.path.expanduser("~")
        py = os.path.join(home, r"AppData\Local\Programs\Python\Launcher\py.exe")
        if os.path.exists(py):
            cmd = [py, "-3", os.path.abspath(__file__), "--download-key"] + keys + ["--pause"]
        else:
            cmd = [sys.executable.replace("pythonw.exe", "python.exe"), os.path.abspath(__file__), "--download-key"] + keys + ["--pause"]
        subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        return

    # 有控制台：直接下载
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    client = JiraClient(args.server, args.token, args.user, args.password, args.insecure)
    dirs = []
    for key in keys:
        print(cyan(f"== {key} =="), flush=True)
        try:
            _, issues = search(client, f'key = "{key}"', 5)
        except SystemExit as e:
            print(red(str(e.code if isinstance(e.code, str) else e)))
            continue
        rows = [flatten(it, client.server) for it in issues]
        if not rows:
            print(yellow(f"{key}: 未找到该工单（或无权限）"))
            continue
        print(f"{rows[0]['status']}  {rows[0]['summary']}")
        _, _, d = download_attachments(client, rows, args.download_dir, args.workers)
        dirs.extend(d)
    if dirs:
        open_in_explorer(dirs[0] if len(dirs) == 1 else args.download_dir)
    if args.pause and _isatty():
        try:
            input(dim("\n按回车关闭窗口..."))
        except EOFError:
            pass


# ---------- 交互等待：Windows 用 msvcrt 轮询，可同时响应 Ctrl+点击的下载请求 ----------
KEY_RE = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")

# 查询命令（命令本身不区分大小写）：命令 -> JQL 字段
SEARCH_CMDS = {
    "s": "summary",
    "sa": "assignee",
    "sr": "reporter",
    "sb": "both",
    "sc": "creator",
    "sk": "summary_or_description",
}
SEARCH_LABELS = {
    "summary": "标题摘要",
    "assignee": "经办人",
    "reporter": "报告人",
    "both": "经办人或报告人",
    "creator": "创建人",
    "summary_or_description": "标题或描述",
}


def build_search_jql(field, name):
    """文本字段搜索：~ 为不区分大小写的包含匹配，覆盖所有状态。"""
    q = name.replace("\\", "\\\\").replace('"', '\\"')
    cond = {
        "summary": f'summary ~ "{q}"',
        "summary_or_description": f'(summary ~ "{q}" OR description ~ "{q}")',
    }[field]
    return f"{cond} ORDER BY updated DESC"


# 用户字段不能用 ~（Jira 报 “operator '~' not supported”），需先按名字解析成确切用户名再 in 匹配
USER_FIELDS = ("assignee", "reporter", "creator", "both")
# 永远返回空结果的合法 JQL：resolution 不可能既等于又不等于 Unresolved
EMPTY_JQL = '(resolution = Unresolved AND resolution != Unresolved) ORDER BY updated DESC'


def _jql_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


_USER_CACHE = {}


def resolve_users(client, name):
    """按名字（用户名/显示名/邮箱，不区分大小写、包含匹配）查找用户，返回用户名列表。
    接口不可用返回 None，无匹配返回 []。结果按名字缓存，重复查询不再发请求。"""
    key = name.casefold()
    if key in _USER_CACHE:
        return _USER_CACHE[key]
    try:
        users = client.get(f"/rest/api/2/user/search?username={quote(name)}&maxResults=50")
    except SystemExit:
        return None
    if not isinstance(users, list):
        return None
    needle = name.casefold()
    out = []
    for u in users:
        if not isinstance(u, dict):
            continue
        hay = " ".join(str(u.get(k) or "") for k in ("name", "displayName", "emailAddress", "key")).casefold()
        if needle in hay:
            uname = u.get("name") or u.get("key")
            if uname and uname not in out:
                out.append(uname)
    _USER_CACHE[key] = out
    return out


def build_user_jql(field, users):
    """用户字段：先解析成确切用户名，再用 in 精确匹配。"""
    names = ", ".join(_jql_quote(u) for u in users)
    cond = f'(assignee in ({names}) OR reporter in ({names}))' if field == "both" else f'{field} in ({names})'
    return f"{cond} ORDER BY updated DESC"


def build_user_exact_jql(field, name):
    """用户搜索接口不可用时的兜底：= 精确匹配（可能区分大小写）。"""
    q = name.replace("\\", "\\\\").replace('"', '\\"')
    cond = f'(assignee = "{q}" OR reporter = "{q}")' if field == "both" else f'{field} = "{q}"'
    return f"{cond} ORDER BY updated DESC"


def parse_command(buf):
    """返回 (命令, 参数)；命令为 refresh/quit/download/reset/search"""
    parts = buf.strip().split()
    if not parts:
        return "refresh", None
    head = parts[0].lower()
    if head in ("q", "quit", "exit", "e"):
        return "quit", None
    if head in ("d", "download"):
        return "download", [p.upper() for p in parts[1:]]
    if head in ("me", "mine"):
        return "reset", None
    if head in SEARCH_CMDS:
        name = " ".join(parts[1:]).strip()
        if name:
            return "search", (SEARCH_CMDS[head], name)
        return None, None
    if all(KEY_RE.match(p.upper()) for p in parts):
        return "download", [p.upper() for p in parts]
    return None, None


def wait_command(prompt):
    """阻塞等待用户输入或队列请求；返回 (命令, 参数)，见 parse_command"""
    if os.name != "nt" or not _isatty():
        try:
            return parse_command(input(prompt))
        except (EOFError, KeyboardInterrupt):
            return "quit", None
    import msvcrt
    # 清掉上一次回车可能残留的 \r/\n，防止下一次 wait 立刻被误触发成一次“刷新”
    while msvcrt.kbhit():
        ch = msvcrt.getwch()
        if ch not in ("\r", "\n"):
            msvcrt.ungetwch(ch)
            break
    queue_touch_alive()
    sys.stdout.write(prompt)
    sys.stdout.flush()
    buf = ""
    last_alive = time.time()
    while True:
        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("\r", "\n"):
                sys.stdout.write("\n")
                sys.stdout.flush()
                return parse_command(buf)
            if ch in ("\x00", "\xe0"):       # 功能键/方向键：吃掉第二个字节
                msvcrt.getwch()
                continue
            if ch == "\x03":
                sys.stdout.write("\n")
                raise KeyboardInterrupt
            if ch == "\x08":                # 退格
                if buf:
                    buf = buf[:-1]
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            buf += ch
            sys.stdout.write(ch)
            sys.stdout.flush()
        if time.time() - last_alive > 1:    # 心跳：告诉协议处理器"看板在跑"
            queue_touch_alive()
            last_alive = time.time()
        req = queue_pop()
        if req:
            sys.stdout.write("\n")
            sys.stdout.flush()
            return "download", [k.upper() for k in req.get("keys", [])]
        time.sleep(0.2)


def default_download_dir():
    """系统真实的「下载」目录（可能被重定向到 D 盘）。依次：Shell API -> 注册表 -> ~/Downloads"""
    if os.name == "nt":
        try:
            import ctypes
            import uuid

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                            ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

            g = GUID.from_buffer_copy(uuid.UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le)  # FOLDERID_Downloads
            p = ctypes.c_wchar_p()
            ctypes.oledll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(p))
            path = p.value
            ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(p, ctypes.c_void_p))
            if path and os.path.isdir(path):
                return path
        except Exception:
            pass
        try:
            import winreg
            key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                val, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
                val = os.path.expandvars(val)
                if val and os.path.isdir(val):
                    return val
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def parse_args():
    p = argparse.ArgumentParser(
        description="列出 Jira 中当前登录用户名下的工单",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n  %(prog)s\n  %(prog)s --install-protocol\n  %(prog)s -q 'reporter = currentUser() AND created >= -30d'\n  %(prog)s -c my.csv --no-pause")
    p.add_argument("-s", "--server", default=DEFAULT_SERVER,
                   help="Jira 地址，必填，例如 https://jira.example.com；也可设环境变量 JIRA_SERVER")
    p.add_argument("-t", "--token", default=os.environ.get("JIRA_TOKEN") or EMBEDDED_TOKEN,
                   help="Personal Access Token（默认：环境变量 JIRA_TOKEN > 脚本内置 Token）")
    p.add_argument("-u", "--user", help="用户名（Basic 认证），密码用 -p 或交互输入")
    p.add_argument("-p", "--password", help="密码（不推荐写在命令行，省略则交互输入）")
    p.add_argument("-q", "--jql", default=DEFAULT_JQL, help="JQL 查询语句")
    p.add_argument("-n", "--max-results", type=int, default=100, help="最多拉取条数（默认 100）")
    p.add_argument("-c", "--csv", metavar="FILE", help="同时导出 CSV 文件")
    p.add_argument("--raw", action="store_true", help="输出 Jira 返回的原始 JSON")
    p.add_argument("-k", "--insecure", action="store_true", help="跳过 TLS 证书校验")
    p.add_argument("-d", "--download", action="store_true",
                   help="列出后自动把当前列表里所有工单的附件下载到 --download-dir/<工单号>/")
    p.add_argument("--download-dir", default=default_download_dir(),
                   help="附件保存的根目录（默认系统的「下载」目录，会跟随重定向到 D 盘；每个工单一个子目录）")
    p.add_argument("-w", "--workers", type=int, default=4, help="同时下载的附件数（默认 4）")
    p.add_argument("--download-key", nargs="+", metavar="工单号",
                   help="直接下载指定工单的附件后退出（jira-dl:// 协议调起时用的就是这个）")
    p.add_argument("--pause", action="store_true", help="--download-key 下载完后等待回车（协议调起的控制台回退用）")
    p.add_argument("--no-pause", action="store_true", help="只跑一次就退出，不进入交互循环（脚本或管道里用）")
    p.add_argument("--links", choices=["auto", "osc8", "plain"], default="auto",
                   help="auto 自动检测终端（默认）；osc8 强制超链接；plain 不输出任何链接转义")
    p.add_argument("--install-protocol", action="store_true",
                   help="注册 jira-dl:// 协议（仅当前用户），之后终端里 Ctrl+点击 FILE 列即可下载附件")
    p.add_argument("--uninstall-protocol", action="store_true", help="卸载 jira-dl:// 协议")
    return p.parse_args()


def main():
    args = parse_args()

    if args.install_protocol:
        install_protocol()
        return
    if args.uninstall_protocol:
        uninstall_protocol()
        return
    if args.download_key:              # 被 jira-dl:// 协议调起，或命令行直接指定工单号
        run_handler(args)
        return

    if args.max_results < 1:
        raise SystemExit(red("--max-results 必须 >= 1"))
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    password = args.password
    if args.user and password is None:
        password = getpass.getpass(f"Jira 密码 ({args.user}): ")

    client = JiraClient(args.server, args.token, args.user, password, args.insecure)
    # 链接策略：plain 关闭；其它情况只要是交互终端就输出 OSC 8 超链接（不依赖终端环境变量检测，
    # 之前靠 WT_SESSION 判定，在非 Windows Terminal 的终端里会把链接整个关掉）
    osc8 = args.links != "plain" and _isatty()
    interactive = _isatty() and not args.no_pause and not args.raw
    if interactive:
        os.makedirs(QUEUE_DIR, exist_ok=True)
        queue_touch_alive()

    shown_once = False
    me_cache = {}

    def show(jql=None, label=None):
        nonlocal shown_once
        query = jql or args.jql
        # 只在启动后第一次显示时秒开缓存；之后每次刷新/搜索都直接查，避免旧列表“闪一下再消失”
        cached, cached_time = load_cache() if (interactive and not shown_once) else (None, None)
        shown_once = True
        if cached:
            print(dim(f"⏳ 先显示上次的结果（缓存于 {cached_time}），正在刷新 Jira …"), flush=True)
            print(render_table(cached, osc8), flush=True)
        # /myself 只查一次并缓存；之后每次刷新只等 search 一个请求
        def get_me():
            if "me" not in me_cache:
                me_cache["me"] = client.get("/rest/api/2/myself")
            return me_cache["me"]

        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            f_me = ex.submit(get_me)
            f_rows = ex.submit(search, client, query, args.max_results)
            me, (total, issues) = busy("正在查询 Jira", lambda: (f_me.result(), f_rows.result()))
        if cached:
            os.system("cls" if os.name == "nt" else "clear")
        print(cyan(f"当前用户: {me.get('displayName')} ({me.get('name')})    服务器: {client.server}"
                   f"    刷新时间: {datetime.now():%Y-%m-%d %H:%M:%S}"))
        print(dim(f"JQL: {query}"))
        if label:
            print(cyan(label))
        print(green(f"共 {total} 条，已拉取 {len(issues)} 条"))
        if not issues:
            print(yellow("没有匹配的工单。"))
            return []
        rows = [flatten(it, client.server) for it in issues]
        print(render_table(rows, osc8))
        save_cache(rows)
        print(dim("查询：s=搜标题  sa=经办人  sr=报告人  sb=经办或报告  sc=创建人  sk=标题+描述  me=我的工单"))
        if osc8:
            hint = "提示：Ctrl+点击 工单号 = 打开网页"
            hint += "    Ctrl+点击 FILE 列数 = 下载该单全部附件"
            if not PROTOCOL_INSTALLED:
                hint += "\n      " + red("⚠ 未检测到 jira-dl 下载协议：点击 FILE 可能无法下载，请先在 Windows 侧运行 --install-protocol")
            term = "Windows Terminal" if os.environ.get("WT_SESSION") else (os.environ.get("TERM_PROGRAM") or "未识别的终端")
            hint += f"\n      终端: {term}  （Ctrl+点击无效时，请换到 Windows Terminal 里运行）"
            print(dim(hint))
        if args.csv:
            write_csv(rows, args.csv)
            print(green(f"已导出 CSV: {os.path.abspath(args.csv)}"))
        return rows

    def do_download(rows, keys=None):
        if keys:
            want = {k.upper() for k in keys}
            missing = want - {r["key"].upper() for r in rows}
            rows = [r for r in rows if r["key"].upper() in want]
            if missing:
                print(yellow("当前列表里没有: " + ", ".join(sorted(missing)) + "，改为按工单号单独查询"))
                for k in sorted(missing):
                    try:
                        _, issues = busy(f"正在查询 {k}", lambda k=k: search(client, f'key = "{k}"', 5))
                        rows += [flatten(it, client.server) for it in issues]
                    except SystemExit as e:
                        print(red(str(e.code if isinstance(e.code, str) else e)))
            if not rows:
                return
        print(cyan(f"开始下载 {len(rows)} 个工单的附件（{args.workers} 线程）-> {args.download_dir}\\<工单号>\\ ..."), flush=True)
        ok, skip, dirs = download_attachments(client, rows, args.download_dir, args.workers)
        print(green(f"完成：新下载 {ok} 个，跳过 {skip} 个") + (dim(f"    {len(dirs)} 个目录") if dirs else ""), flush=True)
        if ok and dirs:
            open_in_explorer(dirs[0] if len(dirs) == 1 else args.download_dir)

    current_jql = args.jql
    current_label = None

    def refresh_view():
        return show(jql=current_jql, label=current_label)

    rows = []
    while True:
        try:
            rows = refresh_view()
            if args.download:
                do_download(rows)
        except SystemExit as e:          # JiraClient 用 SystemExit 报 HTTP 错误；交互模式下不让它把窗口关掉
            print(red(str(e.code if isinstance(e.code, str) else e)))
            if not interactive:
                raise
        except Exception as e:
            print(red(f"出错: {e}"))
            if not interactive:
                raise

        if not interactive:
            break

        while True:
            try:
                cmd, payload = wait_command(dim("\n回车=刷新  s=搜标题  sa=经办人  sr=报告人  sb=经办/报告  sc=创建人  sk=标题+描述  me=我的  d=下载  q=退出 > "))
            except KeyboardInterrupt:
                print()
                return
            if cmd == "quit":
                return
            if cmd == "reset":
                current_jql = args.jql
                current_label = None
                break
            if cmd == "search":
                field, name = payload
                if field in USER_FIELDS:
                    try:
                        users = busy(f"正在查找用户 “{name}”", lambda: resolve_users(client, name))
                    except Exception as e:
                        print(red(f"查找用户失败: {type(e).__name__}: {e}"))
                        continue
                    if users is None:
                        current_jql = build_user_exact_jql(field, name)
                        current_label = f"搜索：{SEARCH_LABELS[field]} “{name}”（精确匹配）"
                    elif not users:
                        current_jql = EMPTY_JQL
                        current_label = f"搜索：{SEARCH_LABELS[field]} “{name}”（未找到匹配用户）"
                    else:
                        current_jql = build_user_jql(field, users)
                        current_label = f"搜索：{SEARCH_LABELS[field]} “{name}”（匹配 {len(users)} 个用户）"
                else:
                    current_jql = build_search_jql(field, name)
                    current_label = f"搜索：{SEARCH_LABELS[field]} 包含 “{name}”（不区分大小写）"
                break
            if cmd == "download" and payload is not None:
                try:
                    do_download(rows, payload)
                except KeyboardInterrupt:          # Ctrl+C：取消下载，留在看板，不退出
                    print(yellow("\n下载已取消"), flush=True)
                except Exception as e:             # 下载过程出任何意外都不退出看板
                    print(red(f"\n出错: {type(e).__name__}: {e}"), flush=True)
                continue                          # 下载完/取消后继续等待，不清屏
            break                     # refresh / 无法识别的输入 -> 清屏刷新

        os.system("cls" if os.name == "nt" else "clear")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        print()
    except Exception as e:  # 双击运行时也能看到错误，不会闪退
        print(red(f"出错: {type(e).__name__}: {e}"))
        if _isatty():
            try:
                input(dim("\n按回车键退出..."))
            except EOFError:
                pass
        sys.exit(1)
