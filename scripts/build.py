#!/usr/bin/env python3
"""把 v2fly 官方工具导出的明文列表转换成 mihomo/Stash 可用的 .mrs。

输入：--plain-dir 下的 <name>.txt（v2fly `--exportlists` 的输出，每行 `type:value[:@attr,@attr]`）
输出：--out-dir/geosite/<name>.mrs 和 <name>.list；regex.list 里的列表另出 <name>.classical.list

三份配置：
  geosite.list  直接转换的 geosite 名单（支持 name@attr）
  merge.list    多来源合并去重，见文件头注释
  regex.list    保留 regexp/keyword 的列表（格式同 geosite.list），输出 classical 文本
  geoip.toml    官方 IP 段（可扣除子集），输出 geoip/<name>.mrs（ipcidr）
"""
import argparse
import gzip
import http.client
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


def read_lines(path: Path) -> list[str]:
    out = []
    for line in path.read_text().splitlines():
        line = line.split("#")[0].strip()
        if line:
            out.append(line)
    return out


def read_merges(path: Path) -> dict[str, list[str]]:
    merges = {}
    for line in read_lines(path):
        target, _, sources = line.partition("=")
        merges[target.strip()] = [s.strip() for s in sources.split("+") if s.strip()]
    return merges


def parse_plain(path: Path):
    """yield (type, value, attrs)"""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        typ, _, rest = line.partition(":")
        value, _, attr_part = rest.partition(":@")
        attrs = {a.strip().lstrip("@") for a in attr_part.split(",")} if attr_part else set()
        yield typ, value, attrs


def export_names(names_file: Path, merge_file: Path) -> list[str]:
    """需要让 v2fly 工具导出的列表名（去掉 @attr，包含 merge.list 里的 geosite: 来源）。"""
    names = {spec.partition("@")[0] for spec in read_lines(names_file)}
    if merge_file.exists():
        for sources in read_merges(merge_file).values():
            names.update(s.removeprefix("geosite:") for s in sources if s.startswith("geosite:"))
    return sorted(names)


def plain_to_sets(path: Path, want_attr: str = ""):
    """返回 (suffixes, fulls, classical)，classical 是无法放进 domain 类型 mrs 的 DOMAIN-REGEX/DOMAIN-KEYWORD 行。"""
    suffixes, fulls, classical = set(), set(), set()
    for typ, value, attrs in parse_plain(path):
        if want_attr and want_attr not in attrs:
            continue
        if typ == "domain":
            suffixes.add(value)
        elif typ == "full":
            fulls.add(value)
        elif typ == "regexp":
            classical.add(f"DOMAIN-REGEX,{value}")
        elif typ == "keyword":
            classical.add(f"DOMAIN-KEYWORD,{value}")
    return suffixes, fulls, classical


def url_to_sets(url: str):
    text = fetch(url)
    suffixes, fulls = set(), set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        (suffixes.add(line[1:]) if line.startswith(".") else fulls.add(line))
    return suffixes, fulls


def prune(suffixes: set[str], fulls: set[str]):
    """删除被父级后缀覆盖的条目。"""
    def covered(domain: str, allow_self: bool) -> bool:
        parts = domain.split(".")
        start = 0 if allow_self else 1
        return any(".".join(parts[i:]) in suffixes for i in range(start, len(parts)))

    return (
        {d for d in suffixes if not covered(d, allow_self=False)},
        {d for d in fulls if not covered(d, allow_self=True)},
    )


def emit(out: Path, name: str, suffixes: set[str], fulls: set[str], mihomo: str, note: str = "") -> bool:
    lines = sorted([f"+.{d}" for d in suffixes] + list(fulls))
    if not lines:
        print(f"[ERROR] {name}: 结果为空", file=sys.stderr)
        return False
    (out / f"{name}.list").write_text("\n".join(lines) + "\n")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tmp:
        tmp.write("\n".join(lines) + "\n")
    subprocess.run([mihomo, "convert-ruleset", "domain", "text", tmp.name, str(out / f"{name}.mrs")], check=True)
    print(f"{name}: {len(lines)} 条{note}")
    return True


def read_geoips(path: Path) -> dict[str, tuple[list[dict], list[dict]]]:
    """TOML：`[目标名]` 下 `include = [来源...]`、可选 `exclude = [...]` → {目标名: (来源, 扣除的来源)}，来源格式见 geoip.toml 文件头"""
    with path.open("rb") as f:
        data = tomllib.load(f)
    return {target: (spec["include"], spec.get("exclude", [])) for target, spec in data.items()}


def as_list(value) -> list:
    return value if isinstance(value, list) else [value]


RAW_GITHUB = re.compile(r"https://raw\.githubusercontent\.com/([^/]+/[^/]+)/([^/]+)/(.+)")


def fetch_bytes(url: str, retries: int = 4) -> bytes:
    """失败后按 5s、10s、20s… 退避重试；最终失败的异常信息里带上 URL"""
    headers = {"User-Agent": "stash-rules-build"}
    # Actions runner 共用出口 IP，匿名请求 GitHub 常被限流。有 token 时 raw 链接改走 contents 接口带 token 取原文，
    # 和 api.github.com 一样按 token 计额度；token 只发给 api.github.com，不发给其他站点
    token = os.environ.get("GH_TOKEN")
    req_url = url
    if token and (m := RAW_GITHUB.fullmatch(url)):
        repo, ref, path = m.groups()
        req_url = f"https://api.github.com/repos/{repo}/contents/{path}?ref={ref}"
        headers["Accept"] = "application/vnd.github.raw"
    if token and urllib.parse.urlsplit(req_url).hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(req_url, headers=headers)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            # 4xx 重试也没用，限流（403/429）除外
            if e.code < 500 and e.code not in (403, 429) or attempt == retries - 1:
                raise OSError(f"{url}: {e}") from e
        except (OSError, http.client.HTTPException) as e:
            if attempt == retries - 1:
                raise OSError(f"{url}: {e}") from e
        delay = 5 * 2 ** attempt
        print(f"  {url}: 第 {attempt + 1} 次失败，{delay}s 后重试", file=sys.stderr)
        time.sleep(delay)
    raise AssertionError("unreachable")


def fetch(url: str, retries: int = 4) -> str:
    return fetch_bytes(url, retries).decode()


CAIDA = "https://publicdata.caida.org/datasets/routing"
APNIC_DELEGATED = "https://ftp.apnic.net/stats/apnic/delegated-apnic-latest"


def apnic_asns(cc: str) -> set[int]:
    """APNIC 统计文件里登记在该国家/地区（含 CNNIC 等 NIR 分配）的 AS 号"""
    asns = set()
    for line in fetch(APNIC_DELEGATED).splitlines():
        p = line.split("|")
        if len(p) > 4 and p[1] == cc and p[2] == "asn":
            start = int(p[3])
            asns.update(range(start, start + int(p[4])))
    if not asns:
        raise ValueError(f"APNIC 统计文件里没有 {cc} 的 AS 号")
    return asns


def global_routes():
    """CAIDA RouteViews prefix2as 最新一份（IPv4 rv2 + IPv6 rv6）→ [(网段, {origin AS})]。
    多起源写成 `a_b`，AS set 写成 `a,b`，都拆成集合。"""
    routes = []
    for kind in ("routeviews-prefix2as", "routeviews6-prefix2as"):
        log = fetch(f"{CAIDA}/{kind}/pfx2as-creation.log")
        path = [line.split()[-1] for line in log.splitlines() if line.strip() and not line.startswith("#")][-1]
        text = gzip.decompress(fetch_bytes(f"{CAIDA}/{kind}/{path}")).decode()
        for line in text.splitlines():
            net, length, origin = line.split()
            asns = {int(a) for a in origin.replace("_", ",").split(",") if a.isdigit()}
            routes.append((ipaddress.ip_network(f"{net}/{length}"), asns))
        print(f"  RouteViews {path}")
    return routes


def source_networks(src: dict) -> list:
    """一个来源 → 网段列表。`type`：
    cidr  `cidr`：CIDR 字面量或列表
    asn   `asn`：AS 号或列表（RIPEstat 查询该 AS 当前宣告的前缀；响应偶尔被截断，所以重试）
    m365  Microsoft 365 IP 与 URL web 服务的 endpoints 接口；`areas` 按 serviceArea 过滤（Common/Exchange/SharePoint/Skype，缺省全取），
          `instance` 默认 worldwide
    url   `url`：每行一个 CIDR 的文本，或 Google 风格 JSON；加 `keys` 则按顶层是 {键: [CIDR...]} 的 JSON 取这几个键（如 api.github.com/meta）
    bgp   `origin_cc_not`：全球路由表里起源 AS 不登记在该国家/地区的前缀（多起源时有一个不是就算）。
          路由表用 CAIDA RouteViews prefix2as，AS 归属只查 APNIC，所以只适用于亚太的国家/地区
    derpmap  Tailscale 官方 DERP map 里所有中继节点的 IPv4/IPv6（tailscaled 按这里的 IP 直接连，不一定经过 DNS）
    任何来源都可以带 `exclude = [来源...]`，只从这一个来源里扣除"""
    nets = _source_networks(src)
    if "exclude" in src:
        nets = subtract(nets, [n for s in src["exclude"] for n in source_networks(s)])
    return nets


def _source_networks(src: dict) -> list:
    kind = src["type"]
    if kind == "derpmap":
        # 链接不写进 geoip.toml：没有 Last-Modified，写进去会让工作流每天都判定有变化
        regions = json.loads(fetch("https://login.tailscale.com/derpmap/default"))["Regions"]
        ips = [n.get(k) for r in regions.values() for n in r["Nodes"] for k in ("IPv4", "IPv6")]
        return [ipaddress.ip_network(i) for i in ips if i and i != "none"]  # "none" 表示该节点不用这一族地址
    if kind == "bgp":
        local = apnic_asns(src["origin_cc_not"])
        return [net for net, asns in global_routes() if asns and not asns <= local]
    if kind == "cidr":
        return [ipaddress.ip_network(c, strict=False) for c in as_list(src["cidr"])]
    if kind == "asn":
        nets = []
        for asn in as_list(src["asn"]):
            text = fetch(f"https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS{asn}")
            nets += [ipaddress.ip_network(p["prefix"]) for p in json.loads(text)["data"]["prefixes"]]
        return nets
    if kind == "m365":
        # 接口要求每次请求带一个随机 GUID 作为 clientrequestid
        text = fetch(f"https://endpoints.office.com/endpoints/{src.get('instance', 'worldwide')}?clientrequestid={uuid.uuid4()}")
        areas = src.get("areas")
        return [ipaddress.ip_network(i, strict=False) for e in json.loads(text) if areas is None or e["serviceArea"] in areas for i in e.get("ips", [])]
    if kind == "url":
        text = fetch(src["url"])
        if "keys" in src:
            data = json.loads(text)
            items = [i for k in src["keys"] for i in data[k]]
        elif text.lstrip().startswith("{"):
            items = [p.get("ipv4Prefix") or p.get("ipv6Prefix") for p in json.loads(text)["prefixes"]]
        else:
            items = [line.split("#")[0].strip() for line in text.splitlines()]
        return [ipaddress.ip_network(i, strict=False) for i in items if i]
    raise ValueError(f"未知的来源类型 {kind!r}")


def _intervals(nets: list) -> list[list[int]]:
    """网段 → 合并后的 [起, 止) 整数区间"""
    out = []
    for s, e in sorted((int(n.network_address), int(n.broadcast_address) + 1) for n in nets):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def subtract(nets: list, holes: list) -> list:
    """按区间扫描做差集（扣除的可能是整张全球路由表，逐段 address_exclude 太慢）"""
    result = []
    for version, cls in ((4, ipaddress.IPv4Address), (6, ipaddress.IPv6Address)):
        a = _intervals([n for n in nets if n.version == version])
        b = _intervals([n for n in holes if n.version == version])
        j = 0
        for s, e in a:
            while j < len(b) and b[j][1] <= s:
                j += 1
            k, cur = j, s
            while k < len(b) and b[k][0] < e:
                if b[k][0] > cur:
                    result += ipaddress.summarize_address_range(cls(cur), cls(b[k][0] - 1))
                cur = max(cur, b[k][1])
                k += 1
            if cur < e:
                result += ipaddress.summarize_address_range(cls(cur), cls(e - 1))
    return result


def emit_ip(out: Path, name: str, nets: list, mihomo: str, note: str = "") -> bool:
    v4 = list(ipaddress.collapse_addresses(n for n in nets if n.version == 4))
    v6 = list(ipaddress.collapse_addresses(n for n in nets if n.version == 6))
    lines = [str(n) for n in v4 + v6]
    if not lines:
        print(f"[ERROR] {name}: 结果为空", file=sys.stderr)
        return False
    (out / f"{name}.list").write_text("\n".join(lines) + "\n")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tmp:
        tmp.write("\n".join(lines) + "\n")
    subprocess.run([mihomo, "convert-ruleset", "ipcidr", "text", tmp.name, str(out / f"{name}.mrs")], check=True)
    print(f"{name}: {len(v4)} 条 IPv4 + {len(v6)} 条 IPv6{note}")
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--names", type=Path, default=Path("geosite.list"))
    ap.add_argument("--merges", type=Path, default=Path("merge.list"))
    ap.add_argument("--regex", type=Path, default=Path("regex.list"))
    ap.add_argument("--geoip", type=Path, default=Path("geoip.toml"))
    ap.add_argument("--plain-dir", type=Path)
    ap.add_argument("--out-dir", type=Path)
    ap.add_argument("--mihomo", default="mihomo")
    ap.add_argument("--print-export-names", action="store_true", help="打印需要 v2fly 工具导出的列表名（逗号分隔）并退出")
    args = ap.parse_args()

    if args.print_export_names:
        print(",".join(export_names(args.names, args.merges)))
        return 0
    if not (args.plain_dir and args.out_dir):
        ap.error("--plain-dir 和 --out-dir 必填")

    out = args.out_dir / "geosite"
    out.mkdir(parents=True, exist_ok=True)
    ok = True
    regex_specs = set(read_lines(args.regex)) if args.regex.exists() else set()

    for spec in read_lines(args.names):
        base, _, want_attr = spec.partition("@")
        src = args.plain_dir / f"{base}.txt"
        if not src.exists():
            print(f"[ERROR] {spec}: {src.name} 不存在（上游没有这个列表或为空）", file=sys.stderr)
            ok = False
            continue
        suffixes, fulls, classical = plain_to_sets(src, want_attr)
        note = ""
        if classical and spec in regex_specs:
            lines = sorted(classical)
            (out / f"{spec}.classical.list").write_text("\n".join(lines) + "\n")
            note = f"（另输出 {len(lines)} 条 regexp/keyword 到 .classical.list）"
        elif classical:
            note = f"（丢弃 {len(classical)} 条 regexp/keyword）"
        ok &= emit(out, spec, suffixes, fulls, args.mihomo, note)

    if args.merges.exists():
        for target, sources in read_merges(args.merges).items():
            suffixes, fulls = set(), set()
            try:
                for source in sources:
                    if source.startswith("geosite:"):
                        s, f, _ = plain_to_sets(args.plain_dir / f"{source.removeprefix('geosite:')}.txt")
                    else:
                        s, f = url_to_sets(source)
                    print(f"  {target} ← {source.rsplit('/', 1)[-1]}: {len(s)} 后缀 + {len(f)} 精确")
                    suffixes |= s
                    fulls |= f
            except (OSError, ValueError) as e:
                print(f"[ERROR] {target}: {e}", file=sys.stderr)
                ok = False
                continue
            before = len(suffixes) + len(fulls)
            suffixes, fulls = prune(suffixes, fulls)
            ok &= emit(out, target, suffixes, fulls, args.mihomo, f"（合并后 {before} → 去重 {len(suffixes) + len(fulls)}）")

    if args.geoip.exists():
        ip_out = args.out_dir / "geoip"
        ip_out.mkdir(parents=True, exist_ok=True)
        for target, (add, sub) in read_geoips(args.geoip).items():
            try:
                nets = [n for src in add for n in source_networks(src)]
                holes = [n for src in sub for n in source_networks(src)]
            except (OSError, EOFError, ValueError, KeyError, IndexError) as e:
                print(f"[ERROR] {target}: {e}", file=sys.stderr)
                ok = False
                continue
            ok &= emit_ip(ip_out, target, subtract(nets, holes), args.mihomo, f"（扣除 {len(holes)} 段）" if holes else "")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
