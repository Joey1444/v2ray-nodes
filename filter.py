#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公共节点 → 去垃圾 → 存活检测 → (可选) 按国家过滤 → 输出可订阅列表

定位：**不自己爬源**。爬取复用 AutoMergePublicNodes 的产出（它自己每约 6 小时刷新一次），
本脚本只做上游没做的事——洗垃圾、验存活、验归属国。

国家判定用 **DB-IP Lite** 离线库（免费、无需 key、CC BY 4.0），按节点真实 IP 归属地判断，
**不看节点名**——名字可以随便写，骗不了 GeoIP。

输出（每个地区一份，客户端订阅哪个 URL 就是选了哪个地区）：
  sub-<地区>.txt         base64 订阅（v2rayN 直接订阅这个）
  sub-<地区>-plain.txt   明文版，方便肉眼检查
  sub.txt / sub-plain.txt  历史地址，等同美国那一份（老订阅不用改）

只用标准库，无第三方依赖。
数据来源署名：IP geolocation by DB-IP (https://db-ip.com)
"""

import asyncio
import base64
import bisect
import concurrent.futures
import datetime
import gzip
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

# 源清单放在数据文件里（不是代码里），便于脚本自己体检与停用。
# 每行一个 URL；`#` 开头为注释。连续失败达 DISABLE_AFTER 次会被自动注释掉（可随时手工恢复）。
SOURCES_FILE = Path(__file__).resolve().parent / "sources.txt"
STATUS_FILE = Path(__file__).resolve().parent / "sources-status.json"
DISABLE_AFTER = 5       # 连续失败多少轮就自动停用该源

# 地区分组：每组输出一份独立订阅，每份都只含该地区且验证过能真正代理的节点。
# codes 是 DB-IP 的 ISO 国家/地区码；verify 是穿该地区节点时要取的地址——
# 大陆节点走 google 必然失败（google 在大陆不通），得换成国内可达的 generate_204。
# 加一个地区 = 在这里加一行。
DEFAULT_VERIFY = ("https://www.google.com/generate_204", "204")
REGIONS = {
    "us":   {"label": "美国",      "codes": ["US"],       "verify": DEFAULT_VERIFY},
    "hktw": {"label": "香港/台湾", "codes": ["HK", "TW"], "verify": DEFAULT_VERIFY},
    # 大陆：google 在大陆不通，只能打国内站；而且必须走 HTTPS——
    # 公开代理池里大量代理只转发明文，用 HTTP 验它们会全部"通过"，实际不可用。
    "cn":   {"label": "中国大陆",  "codes": ["CN"], "strict": True,
             "verify": ("https://www.baidu.com", "200")},
}
LEGACY_ALIAS = "us"     # sub.txt 只装这个地区，让已订阅的老地址行为不变

# 标记 strict 的地区要复试：免费公开代理时通时不通，单次 200 不能证明可用。
# 首轮通过后再连测 STRICT_RETRIES 次，总共至少 STRICT_MIN_PASS 次通过才保留。
STRICT_RETRIES = 2
STRICT_MIN_PASS = 2

GEOIP_URL = "https://download.db-ip.com/free/dbip-country-lite-{ym}.csv.gz"
GEOIP_CACHE = Path(__file__).resolve().parent / "_cache"

# 已知 anycast CDN 段：这些 IP 的位置取决于你从哪解析/连接，GeoIP 判定对它们没有意义。
# 实测踩过：域名 host（如 *.fly.dev / *.v.3dns.vip）在 GitHub 机房解析得到美国边缘 IP，
# 但在用户所在国解析会得到另一个边缘——所以「域名 host」一律不采信。
# 这张表会过期；宁缺毋滥，且只影响候选池大小，不影响正确性。
CDN_RANGES = [
    "199.232.0.0/16", "140.248.0.0/16", "151.101.0.0/16", "146.75.0.0/16",  # Fastly
    "104.16.0.0/13", "172.64.0.0/13", "173.245.48.0/20", "103.21.244.0/22",  # Cloudflare
]
CDN_NETS = [ipaddress.ip_network(c) for c in CDN_RANGES]

CONCURRENCY = 200   # 并发探测数
TIMEOUT = 4.0       # 单节点 TCP 连接超时（秒）
# 只用来兜住极端增长，不做筛选。刻意不靠这个值做排名：探测点在机房，
# 按它的延迟砍数量会误杀对本地好的节点。
MAX_NODES = 400

# ---- 真实代理验证 ----
# TCP 通 ≠ 能当代理用：公共免费节点里绝大多数是「服务器还在、端口开着，但配置/凭据已失效」。
# 实测 68 个 TCP 存活的节点里只有约 8% 真能穿过它取到网页。所以必须真连一次。
# 用 v2rayN 同款核心（Xray），穿节点取 generate_204 —— 与 v2rayN 的「真连接延迟」同路数。
def _find_xray() -> str:
    """按优先级找 Xray：显式环境变量 → PATH → 本机 v2rayN 自带的 → 名称兜底。"""
    for p in (os.environ.get("XRAY_BIN"), shutil.which("xray"),
              r"D:\apps\v2rayN\bin\xray\xray.exe", "/tmp/xraybin/xray"):
        if p and (os.path.sep not in p or os.path.exists(p)):
            return p
    return "xray"


XRAY_BIN = _find_xray()
VERIFY_TIMEOUT = 10     # 单个节点穿代理取网页的超时（秒）
VERIFY_WORKERS = 12     # 并发验证数（每个节点起一个 xray 进程、独占一个本地端口）
VERIFY_BASE_PORT = 12000

ROOT = Path(__file__).resolve().parent

# Windows 默认按 GBK 读写，中文输出会乱码或抛错
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# ---------- 抓取 ----------

def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "node-filter/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", "ignore")


def fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "node-filter/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def decode_sub(raw: str) -> str:
    """订阅可能是「整体 base64」也可能是「明文多行」，两种都吃。"""
    raw = raw.strip()
    if not raw:
        return ""
    if "://" in raw[:200]:
        return raw
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")
        # 裸 ip:port 列表也会走到这里：解出来不含 :// 说明本来就不是 base64 订阅
        return decoded if "://" in decoded[:200] else raw
    except Exception:
        return raw


def b64d(s: str) -> str:
    s = s.strip()
    try:
        return base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "ignore")
    except Exception:
        return ""


# ---------- 源体检与自动清理 ----------

def src_name(url: str) -> str:
    p = url.split("/")
    return f"{p[3]}/{p[4]}" if len(p) > 5 and "githubusercontent" in url else url


def load_sources():
    """返回 [(url, scope, scheme)]。

    scope  = 地区 slug，该源只喂给这个地区；None = 不限定，按 IP 归属地自然分组。
    scheme = 源里是裸 `ip:port` 时的默认协议（自动补成 `socks5://ip:port`）；None = 源里自带协议头。
    写法：行首 `[cn]` 或 `[cn:socks5]`，例如 `[cn:socks5] https://.../socks5.txt`。"""
    if not SOURCES_FILE.exists():
        return []
    out = []
    for line in SOURCES_FILE.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        scope = scheme = None
        if s.startswith("[") and "]" in s:
            tag, _, rest = s.partition("]")
            parts = tag.strip("[").split(":")
            scope = (parts[0].strip().lower() or None)
            scheme = (parts[1].strip().lower() if len(parts) > 1 else None) or None
            s = rest.strip()
        out.append((s, scope, scheme))
    return out


def load_status() -> dict:
    if STATUS_FILE.exists():
        try:
            return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_status(st: dict) -> None:
    STATUS_FILE.write_text(
        json.dumps(st, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def disable_source(url: str) -> bool:
    """把该源那行注释掉——保留原文，随时可手工恢复（改动在 git diff 里可见）。"""
    lines = SOURCES_FILE.read_text(encoding="utf-8").splitlines()
    hit = False
    for i, line in enumerate(lines):
        if line.strip() == url or line.strip().endswith(url):
            lines[i] = f"# DISABLED auto {line.strip()}"
            hit = True
    if hit:
        SOURCES_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return hit


# ---------- 节点解析 ----------

# 只认这些「真的是代理节点」的协议。
# 上游列表里混着大量 http(s):// 链接——那些是别的订阅地址，不是节点，
# 而它们同样能连上端口，不加白名单就会被当成"存活节点"混进来。
NODE_SCHEMES = {
    "vmess", "vless", "trojan", "ss", "ssr",
    "hysteria", "hysteria2", "hy2", "tuic", "snell", "anytls",
    # 公开代理池里的裸 socks 代理（v2rayN 认 socks:// 链接，Xray 有 socks 出口）
    "socks", "socks5", "socks4",
}


def split_hostport(hp: str):
    """'1.2.3.4:80' / '[::1]:443' → (host, port)"""
    hp = hp.strip()
    if hp.startswith("["):
        host, _, port = hp[1:].partition("]:")
    else:
        host, _, port = hp.rpartition(":")
    host = host.strip().strip("[]")
    try:
        return host, int(port)
    except ValueError:
        return host, None


def parse_node(line: str):
    """返回 (host, port) 或 None。只做粗解析——端口和地址够用即可。"""
    line = line.strip()
    if "://" not in line:
        return None
    scheme, rest = line.split("://", 1)
    scheme = scheme.lower()
    if scheme not in NODE_SCHEMES:
        return None
    core = rest.split("#", 1)[0].split("?", 1)[0]

    if scheme == "vmess":
        obj = json.loads(b64d(core) or "{}")
        host, port = obj.get("add"), obj.get("port")
        try:
            return str(host).strip(), int(port)
        except (TypeError, ValueError):
            return None

    if scheme in ("ss", "ssr"):
        if "@" in core:
            _, hostport = core.rsplit("@", 1)
        else:
            hostport = b64d(core).rsplit("@", 1)[-1]
        return split_hostport(hostport.split("/", 1)[0])

    # vless / trojan / hysteria2 / tuic / anytls / snell …
    hostport = core.rsplit("@", 1)[-1] if "@" in core else core
    return split_hostport(hostport.split("/", 1)[0])


def usable_host(host: str) -> bool:
    """挡掉回环/内网/保留地址——公共列表里大量「广告占位节点」就靠这一条清掉。"""
    if not host:
        return False
    h = host.strip().strip("[]")
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return h.lower() not in ("localhost",) and not h.lower().endswith(".local")
    return not (ip.is_loopback or ip.is_private or ip.is_unspecified
                or ip.is_reserved or ip.is_multicast or ip.is_link_local)


# ---------- GeoIP（DB-IP Lite） ----------

def _month_candidates(n: int = 3):
    """当月 → 往前推 n 个月（当月库可能还没发布）。"""
    d = datetime.date.today().replace(day=1)
    out = []
    for _ in range(n):
        out.append(d.strftime("%Y-%m"))
        d = (d - datetime.timedelta(days=1)).replace(day=1)
    return out


def _load_geoip_raw() -> bytes:
    GEOIP_CACHE.mkdir(exist_ok=True)
    for ym in _month_candidates():
        cached = GEOIP_CACHE / f"dbip-country-lite-{ym}.csv.gz"
        if cached.exists() and cached.stat().st_size > 1_000_000:
            print(f"[geoip] 用本地缓存 {cached.name}")
            return cached.read_bytes()
        try:
            raw = fetch_bytes(GEOIP_URL.format(ym=ym))
            cached.write_bytes(raw)
            print(f"[geoip] 下载 {ym}（{len(raw) / 1e6:.1f} MB）")
            return raw
        except Exception as e:
            print(f"[geoip] {ym} 不可用：{e}", file=sys.stderr)
    raise RuntimeError("DB-IP 库全部拉取失败")


def build_region_indexes(codes):
    """一次解压建多个国家的索引：{code: (v4_starts, v4_ranges, v6_starts, v6_ranges)}。"""
    text = gzip.decompress(_load_geoip_raw()).decode("utf-8", "ignore")
    want = set(codes)
    acc = {c: ([], []) for c in want}
    for line in text.splitlines():
        p = line.split(",")
        if len(p) != 3 or p[2] not in want:
            continue
        try:
            s, e = ipaddress.ip_address(p[0]), ipaddress.ip_address(p[1])
        except ValueError:
            continue
        (acc[p[2]][0] if s.version == 4 else acc[p[2]][1]).append((int(s), int(e)))
    out = {}
    for c, (v4, v6) in acc.items():
        v4.sort()
        v6.sort()
        print(f"[geoip] {c} 段：IPv4 {len(v4)} · IPv6 {len(v6)}")
        out[c] = ([r[0] for r in v4], v4, [r[0] for r in v6], v6)
    return out


def _direct_ip(host: str):
    """只接受直连 IP。域名 host 一律返回 None——解析结果随位置变，判定不可靠。"""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_cdn(ip) -> bool:
    return any(ip in n for n in CDN_NETS)


def in_region(ip, idx) -> bool:
    starts4, r4, starts6, r6 = idx
    starts, ranges = (starts4, r4) if ip.version == 4 else (starts6, r6)
    if not ranges:
        return False
    v = int(ip)
    i = bisect.bisect_right(starts, v) - 1
    return i >= 0 and v <= ranges[i][1]


# ---------- 存活探测 ----------

async def probe(host: str, port: int, sem: asyncio.Semaphore):
    async with sem:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=TIMEOUT
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return (loop.time() - t0) * 1000
        except Exception:
            return None


# ---------- 真实代理验证（穿节点取网页） ----------

def _bare_host(x: str) -> str:
    return x.strip().strip("[]")


def build_outbound(uri: str):
    """节点 URI → (xray outbound, streamSettings, err)。"""
    scheme, rest = uri.split("://", 1)
    scheme = scheme.lower()
    frag = rest.split("#", 1)[0]
    q = dict(urllib.parse.parse_qsl(frag.split("?", 1)[1])) if "?" in frag else {}
    core = frag.split("?", 1)[0]

    # Xray 26.2.6+ 移除了 TLS 的 allowInsecure（改为证书 pin），带它内核起不来
    if q.get("allowInsecure") == "1" or q.get("insecure") == "1":
        return None, None, "allowInsecure"

    net = q.get("type", "tcp")
    # trojan 天生就是 TLS 协议，URI 里常省略 security 参数；Xray 26 起会直接拒绝
    # 「trojan + security:none」的配置（报 "trojan without TLS is prohibited"），
    # 不补默认值会把这类节点全部误判成不可用（实测 22 个启动失败里有 15 个是它）。
    sec = q.get("security") or ("tls" if scheme == "trojan" else "none")
    stream = {"network": net, "security": "none"}
    if net == "ws":
        # Xray 26 起 headers.Host 已废弃，改用独立的 host 字段
        stream["wsSettings"] = {"path": q.get("path", "/"), "host": q.get("host", "")}
    elif net == "grpc":
        stream["grpcSettings"] = {"serviceName": q.get("serviceName", "")}
    if sec == "tls":
        stream["security"] = "tls"
        stream["tlsSettings"] = {"serverName": q.get("sni") or q.get("host") or ""}
    elif sec == "reality":
        stream["security"] = "reality"
        stream["realitySettings"] = {
            "serverName": q.get("sni", ""), "publicKey": q.get("pbk", ""),
            "shortId": q.get("sid", ""), "fingerprint": q.get("fp", "chrome"),
        }

    if scheme == "ss":
        userinfo, hostport = core.rsplit("@", 1)
        dec = b64d(userinfo)
        if ":" not in dec:
            return None, None, "ss 解析失败"
        method, password = dec.split(":", 1)
        h, p = hostport.rsplit(":", 1)
        return {"protocol": "shadowsocks", "settings": {"servers": [
            {"address": _bare_host(h), "port": int(p), "method": method, "password": password}]}}, \
            {"network": "tcp", "security": "none"}, None

    if scheme == "vmess":
        try:
            o = json.loads(b64d(core))
            ob = {"protocol": "vmess", "settings": {"vnext": [{"address": o["add"], "port": int(o["port"]),
                  "users": [{"id": o["id"], "alterId": int(o.get("aid", 0)), "security": o.get("scy", "auto")}]}]}}
        except Exception:
            return None, None, "vmess 解析失败"
        st = {"network": o.get("net", "tcp"), "security": "none"}
        if st["network"] == "ws":
            st["wsSettings"] = {"path": o.get("path", "/"), "host": o.get("host", "")}
        if str(o.get("tls", "")).lower() == "tls":
            st["security"] = "tls"
            st["tlsSettings"] = {"serverName": o.get("host") or o.get("add")}
        return ob, st, None

    if scheme in ("socks", "socks5", "socks4"):
        if "@" in core:
            cred, hp = core.rsplit("@", 1)
            user, _, pwd = urllib.parse.unquote(cred).partition(":")
        else:
            user, pwd, hp = "", "", core
        h, p = hp.rsplit(":", 1)
        srv = {"address": _bare_host(h), "port": int(p)}
        if user:
            srv["users"] = [{"user": user, "pass": pwd}]
        return ({"protocol": "socks", "settings": {"servers": [srv]}},
                {"network": "tcp", "security": "none"}, None)

    if "@" not in core:
        return None, None, "缺少 userinfo"
    cred, hp = core.rsplit("@", 1)
    h, p = hp.rsplit(":", 1)
    if scheme == "vless":
        return {"protocol": "vless", "settings": {"vnext": [{"address": _bare_host(h), "port": int(p),
              "users": [{"id": cred, "encryption": "none", "flow": q.get("flow", "")}]}]}}, stream, None
    if scheme == "trojan":
        return {"protocol": "trojan", "settings": {"servers": [
            {"address": _bare_host(h), "port": int(p), "password": urllib.parse.unquote(cred)}]}}, stream, None
    return None, None, f"未支持 {scheme}"


def verify_node(args):
    """穿节点取 verify 地址，返回 (line, url, ms, err)。"""
    idx, line, url, expect = args
    ob, stream, err = build_outbound(line)
    if err:
        return line, url, None, err
    ob["tag"] = "proxy"
    ob["streamSettings"] = stream
    # 每个节点独占一个端口：早期版本按 worker 槽位复用端口，前一个 xray 还没释放就冲突，
    # 表现为「xray 启动失败」，会白白误杀可用节点。
    local = VERIFY_BASE_PORT + (idx % 400)
    cfg = {
        "log": {"loglevel": "error"},
        "inbounds": [{"tag": "s", "port": local, "listen": "127.0.0.1",
                      "protocol": "socks", "settings": {"udp": False}}],
        "outbounds": [ob, {"tag": "direct", "protocol": "freedom"}],
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(cfg, f)
        path = f.name
    proc = None
    try:
        proc = subprocess.Popen([XRAY_BIN, "run", "-c", path],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(25):
            try:
                socket.create_connection(("127.0.0.1", local), timeout=0.3).close()
                break
            except Exception:
                if proc.poll() is not None:
                    return line, url, None, "xray 启动失败"
                time.sleep(0.2)
        t0 = time.time()
        r = subprocess.run(["curl", "-s", "-o", os.devnull, "-w", "%{http_code}",
                            "--socks5-hostname", f"127.0.0.1:{local}",
                            "--max-time", str(VERIFY_TIMEOUT), url],
                           capture_output=True, text=True)
        code = (r.stdout or "").strip()
        ms = (time.time() - t0) * 1000
        return (line, url, ms, None) if code == expect else (line, url, None, f"HTTP {code or '超时'}")
    except Exception as e:
        return line, url, None, type(e).__name__
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        Path(path).unlink(missing_ok=True)


# ---------- 主流程 ----------

async def main() -> int:
    sources = load_sources()
    if not sources:
        print("[abort] sources.txt 里没有可用源", file=sys.stderr)
        return 1

    status = load_status()
    raw_lines = []
    print(f"[source] 共 {len(sources)} 个源，逐个体检")
    for url, scope, scheme in sources:
        st = status.setdefault(url, {"ok_streak": 0, "fail_streak": 0, "last_nodes": 0})
        got, valid, err = [], 0, None
        try:
            raw = fetch(url)
            text = raw if scheme else decode_sub(raw)
            got = [l.strip() for l in text.splitlines() if l.strip()]
            if scheme:
                got = [l if "://" in l else f"{scheme}://{l}" for l in got]
            valid = sum(1 for l in got if parse_node(l))
            if valid == 0:
                raise RuntimeError("拿不到有效节点行")
        except Exception as e:
            err = str(e)[:70]
        if err:
            st["fail_streak"] = st.get("fail_streak", 0) + 1
            st["ok_streak"] = 0
            st["last_error"] = err
            print(f"[source] ✗ {src_name(url):<32} 连续失败 {st['fail_streak']} · {err}")
        else:
            st["fail_streak"] = 0
            st["ok_streak"] = st.get("ok_streak", 0) + 1
            st["last_nodes"] = valid
            st.pop("last_error", None)
            print(f"[source] ✓ {src_name(url):<32} {len(got):>4} 行（有效 {valid}）")
            raw_lines.extend((l, scope) for l in got)

    # 连续失败达阈值 → 自动停用，避免每轮都为死源白等
    for url, st in list(status.items()):
        if st.get("fail_streak", 0) >= DISABLE_AFTER and disable_source(url):
            print(f"[source] ⚠ 自动停用（连续失败 {st['fail_streak']} 次）：{url}")
            st["disabled_at"] = datetime.datetime.now().strftime("%Y-%m-%d")
            st["fail_streak"] = 0
    save_status(status)

    if not raw_lines:
        print("[abort] 所有源都没拿到东西，保持原文件不动", file=sys.stderr)
        return 1

    seen = {}
    for line, scope in raw_lines:
        parsed = parse_node(line)
        if not parsed:
            continue
        host, port = parsed
        if not host or not port or not (0 < port < 65536) or not usable_host(host):
            continue
        key = (host, port)
        if key in seen:
            if seen[key][3] is not None and scope is None:
                seen[key] = (seen[key][0], host, port, None)
            continue
        seen[key] = (line, host, port, scope)
    cand = list(seen.values())
    print(f"[parse] 原始 {len(raw_lines)} 行 → 去重去垃圾后 {len(cand)} 个候选")

    # 地区归属：一个 IP 只属于一个国家/地区码，但一个分组可以包含多个地区码（如港台）
    indexes = build_region_indexes(sorted({c for r in REGIONS.values() for c in r["codes"]}))
    by_region = {slug: [] for slug in REGIONS}
    n_dom = n_cdn = n_other = 0
    for c in cand:
        ip = _direct_ip(c[1])
        if ip is None:
            n_dom += 1
            continue
        if _is_cdn(ip):
            n_cdn += 1
            continue
        scope = c[3]
        hit = False
        for slug, r in REGIONS.items():
            if scope and slug != scope:
                continue
            if any(in_region(ip, indexes[code]) for code in r["codes"]):
                by_region[slug].append(c)
                hit = True
        if not hit:
            n_other += 1
    print(f"[geoip] {len(cand)} 候选 → 域名(不可判) {n_dom} · CDN段 {n_cdn} · 其它国家 {n_other}")
    for slug, items in by_region.items():
        print(f"[geoip]   {REGIONS[slug]['label']}({slug})：{len(items)} 个候选")

    # 分组之间可能包含同一节点 → 探测与验证都先去重，别重复占端口
    uniq = {}
    for items in by_region.values():
        for item in items:
            uniq[(item[1], item[2])] = item
    cand = list(uniq.values())
    if not cand:
        print("[abort] 没有任何地区的候选节点，保持原文件不动", file=sys.stderr)
        return 1

    sem = asyncio.Semaphore(CONCURRENCY)
    results = await asyncio.gather(*(probe(h, p, sem) for _, h, p, _s in cand))
    alive = {(h, p): ms for (_, h, p, _s), ms in zip(cand, results) if ms is not None}
    print(f"[probe] TCP 存活 {len(alive)} 个（超时 {TIMEOUT}s，并发 {CONCURRENCY}）")
    if not alive:
        print("[abort] 没有一个 TCP 存活，保持原文件不动", file=sys.stderr)
        return 1

    # 真实代理验证：TCP 通 ≠ 能用（公共免费节点里绝大多数是端口开着但配置已失效）
    # 键里带验证地址：不同地区的大陆可达性不同，同一节点可能要按各自的目标各验一次
    jobs = {}
    for slug, items in by_region.items():
        url, expect = REGIONS[slug]["verify"]
        for line, h, p, _s in items:
            if (h, p) in alive:
                jobs[(line, url)] = expect
    print(f"[verify] 对 {len(jobs)} 个做真实代理验证（并发 {VERIFY_WORKERS}）")

    ok, reasons = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as ex:
        args = [(i, line, url, expect) for i, ((line, url), expect) in enumerate(jobs.items())]
        for line, url, ms, err in ex.map(verify_node, args):
            if ms is not None:
                ok[(line, url)] = ms
            else:
                reasons[err] = reasons.get(err, 0) + 1
    print(f"[verify] 真能当代理用：{len(ok)} / {len(jobs)}")
    if reasons:
        top = "，".join(f"{k}×{v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])[:5])
        print(f"[verify] 失败原因：{top}")
    if not ok:
        print("[abort] 没有一个能真正代理，保持原文件不动", file=sys.stderr)
        return 1

    # 严格地区复试：单次成功不代表稳定，连测 STRICT_RETRIES 次要有 STRICT_MIN_PASS 次通过
    strict_regions = {slug for slug, r in REGIONS.items() if r.get("strict")}
    if strict_regions:
        strict_lines = {ln: slug for slug in strict_regions
                        for ln, _h, _p, _s in by_region[slug]}
        expect_of = {k: e for k, e in jobs.items()}
        revisit = [k for k in ok if k[0] in strict_lines]
        if revisit:
            print(f"[verify] 严格复试：{len(revisit)} 个 × {STRICT_RETRIES} 次")
            extra = {k: [] for k in revisit}
            jobs2 = [(i, line, url, expect_of[(line, url)])
                     for i, (line, url) in enumerate(revisit)
                     for _ in range(STRICT_RETRIES)]
            with concurrent.futures.ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as ex:
                for line, url, ms, _err in ex.map(verify_node, jobs2):
                    if ms is not None and (line, url) in extra:
                        extra[(line, url)].append(ms)
            dropped = 0
            for key in revisit:
                if 1 + len(extra[key]) < STRICT_MIN_PASS:
                    ok.pop(key, None)
                    dropped += 1
            print(f"[verify] 复试淘汰 {dropped} 个（{STRICT_MIN_PASS}/{1 + STRICT_RETRIES} 未达标）")

    # ⚠️ 这个延迟是**探测点（机房）**的数字，对本地没有参考价值；排序只为输出稳定
    written = []
    for slug, r in REGIONS.items():
        url, _expect = r["verify"]
        got = [(line, ok[(line, url)]) for line, _h, _p, _s in by_region[slug]
               if (line, url) in ok]
        got.sort(key=lambda x: x[1])
        got = got[:MAX_NODES]
        if not got:
            print(f"[write] {r['label']}({slug})：0 个可用 → 不动旧文件")
            continue
        named = []
        for line, ms in got:
            # 客户端列表里要能一眼看出这是大陆节点、延迟多少（v2rayN 读 # 片段当备注）
            if r.get("strict") and "#" not in line:
                host = parse_node(line)[0]
                line = f"{line}#CN%20{host}%20{ms / 1000:.1f}s"
            named.append(line)
        plain = "\n".join(named) + "\n"
        (ROOT / f"sub-{slug}-plain.txt").write_text(plain, encoding="utf-8")
        (ROOT / f"sub-{slug}.txt").write_text(
            base64.b64encode(plain.encode("utf-8")).decode("ascii"), encoding="utf-8")
        written.append(slug)
        print(f"[write] {r['label']}({slug})：{len(got)} 个"
              f"（最快 {got[0][1]:.0f}ms / 最慢 {got[-1][1]:.0f}ms）")

    # 老订阅地址 sub.txt 只装 LEGACY_ALIAS 那个地区，已订阅的客户端行为不变
    if LEGACY_ALIAS in written:
        for name in (f"sub-{LEGACY_ALIAS}.txt", f"sub-{LEGACY_ALIAS}-plain.txt"):
            shutil.copyfile(ROOT / name, ROOT / name.replace(f"-{LEGACY_ALIAS}", "", 1))

    if not written:
        print("[abort] 所有地区都没有可用节点，保持原文件不动", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
