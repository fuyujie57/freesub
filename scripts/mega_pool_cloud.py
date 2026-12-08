# -*- coding: utf-8 -*-
"""云端节点池构建（GitHub Actions 版）
白名单抓取 -> 解析 -> 单源配额 -> 全局去重 -> 港/新/台标记 -> 输出 output/megapool.txt
不测速（测速由本地 SubsCheck GUI 负责，门槛 200KB/s）。

记账淘汰：每个源记录「连续合规节点<LOW_MIN 的天数」，按天去重计数；
连续 LOW_STREAK 天每天合规节点都 < LOW_MIN -> 弃用该源，之后不再抓取。
状态持久化在 output/source_ledger.json。

住宅节点（residential-pool / free-clash-nodes）单独输出 priority-residential.txt，
不混进主池 megapool.txt。

依赖：pyyaml（requirements.txt 已含）。token 从 GH_TOKEN/GITHUB_TOKEN 读。
"""
import os, re, sys, json, ssl, time, base64, urllib.request, urllib.parse, hashlib, datetime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
try:
    import yaml
except ImportError:
    yaml = None

# 仓库根目录 = 本文件(scripts/)的父目录；本地自测可用 POOL_BASE 覆盖
BASE = os.environ.get("POOL_BASE") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.environ.get("POOL_OUT_DIR") or os.path.join(BASE, "output")
os.makedirs(OUT_DIR, exist_ok=True)
OUT = os.path.join(OUT_DIR, "megapool.txt")

# ---- 可配置阈值 ----
QUOTA = int(os.environ.get("POOL_SOURCE_QUOTA", "3000"))       # 单源最多贡献条数
LOW_MIN = int(os.environ.get("POOL_LOW_MIN", "5"))             # 合规节点下限
LOW_STREAK = int(os.environ.get("POOL_LOW_STREAK", "3"))       # 连续多少天低于下限则弃用
TODAY = datetime.date.today().isoformat()
LEDGER = os.path.join(OUT_DIR, "source_ledger.json")

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
UA = {"User-Agent": "Mozilla/5.0"}
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
GHUA = {"User-Agent": "Mozilla/5.0", "Accept": "application/vnd.github+json"}
if TOKEN:
    GHUA["Authorization"] = "Bearer " + TOKEN
RAW = "https://raw.githubusercontent.com/"

URI_RE = re.compile(r'((?:vmess|vless|ss|ssr|trojan|hysteria2|hy2|tuic)://[^\s"\'<>]+)')
BAD_HOST = re.compile(r'^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|0\.0\.0\.0|localhost|::1)', re.I)
HK_TOKEN = re.compile(r'(\bHK\b|香港|hongkong|hong.kong|\.hk\b|HKG|CN2.HK|🇭🇰)', re.I)
SG_TOKEN = re.compile(r'(\bSG\b|新加坡|singapore|\.sg\b|SIN\b|狮城|🇸🇬)', re.I)
TW_TOKEN = re.compile(r'(\bTW\b|台湾|臺湾|taiwan|\.tw\b|TPE|台北|🇹🇼)', re.I)

stats = {"source": {}, "errors": [], "skipped": [], "retired_now": []}


# ---------- 基础工具 ----------
def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with OP.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def github_tree_files(repo):
    """列出仓库 blob 路径，先 main 后 master（白名单仓库内，非盲抓）。"""
    last = None
    for branch in ("main", "master"):
        try:
            req = urllib.request.Request(
                "https://api.github.com/repos/%s/git/trees/%s?recursive=1" % (repo, branch),
                headers=GHUA)
            tree = json.loads(OP.open(req, timeout=40).read().decode("utf-8", "replace"))
            return [x["path"] for x in tree.get("tree", []) if x.get("type") == "blob"]
        except Exception as e:
            last = e
    raise last


def region_of(text):
    tags = []
    if HK_TOKEN.search(text): tags.append("HK")
    if SG_TOKEN.search(text): tags.append("SG")
    if TW_TOKEN.search(text): tags.append("TW")
    return tags


def parse_uris(text):
    out = URI_RE.findall(text)
    if out:
        return out
    s = re.sub(r'\s+', '', text)
    if s and re.fullmatch(r'[A-Za-z0-9+/=_-]{40,}', s):
        try:
            s2 = s.replace('-', '+').replace('_', '/')
            dec = base64.b64decode(s2 + '===').decode("utf-8", "replace")
            out = URI_RE.findall(dec)
            if out:
                return out
        except Exception:
            pass
    return []


def proxy_to_uri(p):
    try:
        t = str(p.get("type", "")).lower()
        name = str(p.get("name", ""))
        host = str(p.get("server", ""))
        port = p.get("port", 443)
        if t == "vmess":
            obj = {"v": "2", "ps": name, "add": host, "port": str(port),
                   "id": str(p.get("uuid", "")), "aid": str(p.get("alterId", 0)),
                   "net": str(p.get("network", "tcp")), "type": "none",
                   "host": str(p.get("ws-opts", {}).get("headers", {}).get("Host", "")) if isinstance(p.get("ws-opts"), dict) else "",
                   "path": str(p.get("ws-opts", {}).get("path", "")) if isinstance(p.get("ws-opts"), dict) else "",
                   "tls": "tls" if p.get("tls") else ""}
            return "vmess://" + base64.b64encode(json.dumps(obj, ensure_ascii=False).encode()).decode()
        if t == "vless":
            q = {"encryption": "none"}
            if p.get("tls"): q["security"] = "tls"
            if p.get("flow"): q["flow"] = str(p["flow"])
            net = str(p.get("network", "tcp")); q["type"] = net
            if isinstance(p.get("ws-opts"), dict):
                if p["ws-opts"].get("path"): q["path"] = urllib.parse.quote(str(p["ws-opts"]["path"]))
                if p["ws-opts"].get("headers", {}).get("Host"): q["host"] = urllib.parse.quote(str(p["ws-opts"]["headers"]["Host"]))
            if isinstance(p.get("reality-opts"), dict):
                q["security"] = "reality"
                if p["reality-opts"].get("public-key"): q["pbk"] = str(p["reality-opts"]["public-key"])
                if p.get("client-fingerprint"): q["fp"] = str(p["client-fingerprint"])
            if p.get("servername"): q["sni"] = str(p["servername"])
            return "vless://%s@%s:%s?%s#%s" % (p.get("uuid", ""), host, port, urllib.parse.urlencode(q), urllib.parse.quote(name))
        if t == "trojan":
            q = {}
            if p.get("sni"): q["sni"] = p["sni"]
            if p.get("skip-cert-verify"): q["allowInsecure"] = "1"
            return "trojan://%s@%s:%s?%s#%s" % (urllib.parse.quote(str(p.get("password", ""))), host, port, urllib.parse.urlencode(q), urllib.parse.quote(name))
        if t in ("ss", "ssr"):
            method = p.get("cipher", "aes-256-gcm"); pw = str(p.get("password", ""))
            cred = base64.b64encode(("%s:%s" % (method, pw)).encode()).decode()
            return "ss://%s@%s:%s#%s" % (cred, host, port, urllib.parse.quote(name))
        if t in ("hysteria2", "hy2"):
            q = {}
            if p.get("sni"): q["sni"] = p["sni"]
            if p.get("skip-cert-verify"): q["insecure"] = "1"
            return "hysteria2://%s@%s:%s?%s#%s" % (urllib.parse.quote(str(p.get("password", ""))), host, port, urllib.parse.urlencode(q), urllib.parse.quote(name))
        if t == "tuic":
            q = {}
            if p.get("sni"): q["sni"] = p["sni"]
            return "tuic://%s:%s@%s:%s?%s#%s" % (p.get("uuid", ""), urllib.parse.quote(str(p.get("password", ""))), host, port, urllib.parse.urlencode(q), urllib.parse.quote(name))
    except Exception:
        pass
    return None


def parse_yaml_proxies(text):
    out = []
    if not yaml:
        return out
    try:
        d = yaml.safe_load(text)
    except Exception:
        return out
    if not isinstance(d, dict):
        return out
    for p in (d.get("proxies") or []):
        if isinstance(p, dict):
            u = proxy_to_uri(p)
            if u:
                out.append(u)
    return out


def uri_key(u):
    base = u.split("#", 1)[0].strip()
    if base.startswith("vmess://"):
        try:
            obj = json.loads(base64.b64decode(base.split("://", 1)[1] + "===").decode("utf-8", "replace"))
            obj.pop("ps", None)
            base = "vmess://" + base64.b64encode(json.dumps(obj, sort_keys=True).encode()).decode()
        except Exception:
            pass
    return ("cfg", hashlib.md5(base.encode()).hexdigest())


def is_complete(u):
    if u.startswith("vmess://"):
        try:
            obj = json.loads(base64.b64decode(u.split("://", 1)[1].split("#")[0] + "===").decode("utf-8", "replace"))
            return bool(obj.get("id") and obj.get("add"))
        except Exception:
            return False
    if u.startswith(("vless://", "trojan://", "tuic://", "hysteria2://", "hy2://")):
        return "@" in u.split("#")[0]
    if u.startswith("ss://") or u.startswith("ssr://"):
        return "@" in u.split("#")[0] or len(u.split("://", 1)[1]) > 20
    return False


def bad_host(u):
    m = re.search(r'@([^:/?#]+)', u)
    if m:
        h = urllib.parse.unquote(m.group(1))
        if BAD_HOST.match(h):
            return True
    return False


# ---------- 记账淘汰 ----------
def load_ledger():
    try:
        with open(LEDGER, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("sources"), dict):
            return d
    except Exception:
        pass
    return {"sources": {}}


def ledger_update(ledger, name, compliant):
    """按天累计「合规节点 < LOW_MIN」次数；连续 LOW_STREAK 天则弃用。"""
    s = ledger["sources"].setdefault(name, {})
    if s.get("disabled"):
        return False
    if compliant < LOW_MIN:
        if s.get("last_low_date") != TODAY:      # 同一天多次运行只记一次
            s["low_streak"] = int(s.get("low_streak", 0)) + 1
            s["last_low_date"] = TODAY
        if s.get("low_streak", 0) >= LOW_STREAK:
            s["disabled"] = True
            s["disabled_date"] = TODAY
            s["disabled_reason"] = "连续%d天合规节点<%d" % (LOW_STREAK, LOW_MIN)
            stats["retired_now"].append(name)
    else:
        s["low_streak"] = 0
        s["last_low_date"] = ""
        s["last_good_date"] = TODAY
    s["last_compliant"] = compliant
    s["last_run_date"] = TODAY
    return True


# ---------- 收集源（白名单，三元组: name, url, residential）----------
sources = []

# 1) 仓库自身 output（main_v2.py 已验证的池子 + 分国家文件）
for f in ("v2ray.txt", "verified.txt", "mypool.txt"):
    p = os.path.join(OUT_DIR, f)
    if os.path.exists(p):
        sources.append(("self/" + f, "file://" + p, False))
bycountry = os.path.join(OUT_DIR, "by-country")
if os.path.isdir(bycountry):
    for f in sorted(os.listdir(bycountry)):
        if f.lower().endswith((".txt", ".yaml", ".yml")):
            sources.append(("self/by-country/" + f, "file://" + os.path.join(bycountry, f), False))

# 2) Au1rxx 全量 by-country（API 列目录，固定仓库）
GH_BASE = "Au1rxx/free-vpn-subscriptions"
try:
    files = github_tree_files(GH_BASE)
    for p in files:
        if p.startswith("output/by-country/clash-") and p.endswith(".yaml"):
            sources.append(("au/" + p.split("/")[-1], RAW + GH_BASE + "/main/" + p, False))
        elif p.startswith("output/stable/clash-") and p.endswith(".yaml"):
            sources.append(("au/" + p.split("/")[-1], RAW + GH_BASE + "/main/" + p, False))
    sources.append(("au/clash.yaml", RAW + GH_BASE + "/main/output/clash.yaml", False))
    sources.append(("au/v2ray-base64.txt", RAW + GH_BASE + "/main/output/v2ray-base64.txt", False))
except Exception as e:
    stats["errors"].append("au tree: " + str(e)[:80])

# 3) 其他优质聚合源（云端直连 raw）
other = [
    ("chengaopan/nodes.yml", RAW + "chengaopan/AutoMergePublicNodes/master/snippets/nodes.yml"),
    ("chengaopan/nodes.meta.yml", RAW + "chengaopan/AutoMergePublicNodes/master/snippets/nodes.meta.yml"),
    ("cbusifabcap/URI.yml", RAW + "cbusifabcap/daily_free_vpn/main/sub/URI.yml"),
    ("shaoyouvip/base64.txt", RAW + "shaoyouvip/free/main/base64.txt"),
    ("snakem982/v2ray-2.txt", RAW + "snakem982/proxypool/main/source/v2ray-2.txt"),
    ("awesome-vpn/ledger.json", RAW + "awesome-vpn/awesome-vpn/master/config/node_ledger.json"),
    ("awesome-vpn/clash.yaml", RAW + "awesome-vpn/awesome-vpn/master/clash.yaml"),
    ("yy1588133/v2ray.txt", RAW + "yy1588133/proxy-pool/main/v2ray.txt"),
    ("yy1588133/clash.yaml", RAW + "yy1588133/proxy-pool/main/clash.yaml"),
    ("masitankitavim-ux/nodes.txt", RAW + "masitankitavim-ux/free-node-aggregator/main/output/nodes.txt"),
    ("masitankitavim-ux/clash.yaml", RAW + "masitankitavim-ux/free-node-aggregator/main/output/clash.yaml"),
    ("llcvds/gh-nodes/sub.txt", RAW + "llcvds/gh-nodes/main/output/sub.txt"),
    ("guxia66898/v2ray.txt", RAW + "guxia66898/sub-aggregator/main/output/v2ray.txt"),
    ("zejiahuang/clash-daily.yaml", RAW + "zejiahuang/clash-daily/main/dist/clash.yaml"),
    ("kooker/all.yaml", RAW + "kooker/FreeSubsCheck/main/all.yaml"),
    ("0xRadikal/all-clash.yaml", RAW + "0xRadikal/Free-v2ray-Configs/main/all/clash.yaml"),
    ("0xRadikal/all-configs.txt", RAW + "0xRadikal/Free-v2ray-Configs/main/all/configs.txt"),
    ("0xRadikal/heavy-clash.yaml", RAW + "0xRadikal/Free-v2ray-Configs/main/heavy/clash.yaml"),
    ("0xRadikal/light-clash.yaml", RAW + "0xRadikal/Free-v2ray-Configs/main/light/clash.yaml"),
    ("0xRadikal/fast-clash.yaml", RAW + "0xRadikal/Free-v2ray-Configs/main/fast/clash.yaml"),
    ("NiREvil/clash-meta.yml", RAW + "NiREvil/vless/main/sub/clash-meta.yml"),
    ("VPNTop/v2ray.config.txt", RAW + "VPN-Subcription-Links/ClashX-V2Ray-TopFreeProxy/main/combine/v2ray.config.txt"),
    ("ermaozi01/clash.yml", RAW + "ermaozi01/free_clash_vpn/main/subscribe/clash.yml"),
    ("ermaozi01/v2ray.txt", RAW + "ermaozi01/free_clash_vpn/main/subscribe/v2ray.txt"),
]
for name, url in other:
    sources.append((name, url, False))

# 4) 住宅节点两个白名单仓库（单独输出，不混主池）
RESIDENTIAL_REPOS = [
    ("su9566890-max/residential-pool", "res/su9566890"),
    ("lemonnova/free-clash-nodes", "res/lemonnova"),
]
for repo, prefix in RESIDENTIAL_REPOS:
    try:
        files = github_tree_files(repo)
        picked = [f for f in files
                  if f.lower().endswith((".yaml", ".yml", ".txt"))
                  and ("output" in f.lower() or "sub" in f.lower() or f.count("/") <= 1)]
        for f in picked[:40]:
            sources.append((prefix + "/" + f.split("/")[-1], RAW + repo + "/main/" + f, True))
    except Exception as e:
        stats["errors"].append("res tree %s: %s" % (repo, str(e)[:70]))

# ---------- 解析 + 去重 ----------
ledger = load_ledger()
seen = {}                       # 主池
res_seen = {}                   # 住宅池
region_count = {"HK": 0, "SG": 0, "TW": 0}
raw_total = 0

for name, url, residential in sources:
    rec = ledger["sources"].get(name, {})
    if rec.get("disabled"):
        stats["skipped"].append(name + "(已弃用)")
        continue
    try:
        if url.startswith("file://"):
            text = open(url[7:], encoding="utf-8", errors="replace").read()
        else:
            text = fetch(url)
        uris = parse_uris(text)
        if not uris and (".yaml" in url or ".yml" in url):
            uris = parse_yaml_proxies(text)
        # 合规数（记账依据）：通过硬过滤的数量
        compliant = sum(1 for u in uris if is_complete(u) and not bad_host(u))
        ledger_update(ledger, name, compliant)

        raw_total += len(uris)
        added = 0
        target = res_seen if residential else seen
        for u in uris:
            u = u.strip()
            if not u or bad_host(u) or not is_complete(u):
                continue
            key = uri_key(u)
            if key in target:
                tags = region_of(u)
                for t in tags:
                    target[key]["tags"].add(t)
                continue
            if added >= QUOTA:
                break
            target[key] = {"uri": u, "tags": set(region_of(u))}
            added += 1
        stats["source"][name] = {"raw": len(uris), "compliant": compliant,
                                 "added": added, "residential": residential}
    except Exception as e:
        ledger_update(ledger, name, 0)   # 抓取失败 = 0 合规
        stats["errors"].append(name + ": " + str(e)[:70])

with open(LEDGER, "w", encoding="utf-8") as f:
    json.dump(ledger, f, ensure_ascii=False, indent=2)

# ---------- 输出主池：港新台优先 ----------
def sort_key(item):
    return (0 if (item[1]["tags"] & {"HK", "SG", "TW"}) else 1,)


final_uris = []
for key, v in sorted(seen.items(), key=sort_key):
    tags, u = v["tags"], v["uri"]
    if tags and not re.search(r'\[(HK|SG|TW)\]', u):
        label = "[" + "+".join(sorted(tags)) + "]"
        if "#" in u:
            base, nm = u.rsplit("#", 1)
            u = base + "#" + urllib.parse.unquote(nm) + label
        else:
            u = u + "#" + label
    for t in tags:
        if t in region_count:
            region_count[t] += 1
    final_uris.append(u)

with open(OUT, "w", encoding="utf-8") as f:
    f.write("\n".join(final_uris))


def tagged(u, code):
    return ("[" + code + "]") in u or ("+" + code + "]") in u


for code, fname in (("HK", "priority-hk.txt"), ("SG", "priority-sg.txt"),
                    ("TW", "priority-tw.txt")):
    with open(os.path.join(OUT_DIR, fname), "w", encoding="utf-8") as f:
        f.write("\n".join(u for u in final_uris if tagged(u, code)))
with open(os.path.join(OUT_DIR, "priority-hksgtw.txt"), "w", encoding="utf-8") as f:
    f.write("\n".join(u for u in final_uris if any(tagged(u, c) for c in ("HK", "SG", "TW"))))

# 住宅池单独输出（不混主池）
res_uris = [v["uri"] for v in res_seen.values()]
with open(os.path.join(OUT_DIR, "priority-residential.txt"), "w", encoding="utf-8") as f:
    f.write("\n".join(res_uris))

# ---------- 摘要 ----------
print("=" * 60)
print("云端节点池构建完成")
print("=" * 60)
print("源文件数:", len(sources), " 成功:", len(stats["source"]),
      " 失败:", len(stats["errors"]), " 已弃用跳过:", len(stats["skipped"]))
print("原始节点合计:", raw_total)
print("主池去重后:", len(final_uris), " (砍掉重复:", raw_total - len(final_uris), ")")
print("住宅池(单独):", len(res_uris))
print("地区标记: HK=%d SG=%d TW=%d" % (region_count["HK"], region_count["SG"], region_count["TW"]))
print("输出:", OUT, " %.2f MB" % (os.path.getsize(OUT) / 1024 / 1024))
print("\n--- 各源贡献 top 12 ---")
for name, s in sorted(stats["source"].items(), key=lambda x: -x[1]["added"])[:12]:
    flag = "[住宅]" if s.get("residential") else ""
    print("  %-34s raw=%-6d 合规=%-6d +%d %s" % (name, s["raw"], s["compliant"], s["added"], flag))
if stats["retired_now"]:
    print("\n--- 本次新弃用的源 ---")
    for n in stats["retired_now"]:
        print("  ", n)
if stats["errors"]:
    print("\n--- 失败源 ---")
    for e in stats["errors"][:12]:
        print("  ", e)

json.dump({"total": len(final_uris), "residential": len(res_uris),
           "regions": region_count, "raw_total": raw_total,
           "quota": QUOTA, "low_min": LOW_MIN, "low_streak": LOW_STREAK,
           "retired_now": stats["retired_now"], "skipped": stats["skipped"],
           "sources": stats},
          open(os.path.join(OUT_DIR, "megapool_stats.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=2)
