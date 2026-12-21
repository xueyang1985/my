#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
摸鱼接口 / TVBox(空壳) 配置镜像 + 聚合脚本  v3
================================================================
做的事：
  1. 按 my.json 拉主源（摸鱼 5 个入口，内容一致 → 抓到一个成功就停）
  2. 拉公开补充源（role=aggregate），把相对路径 ./lib/xx.js 重写成绝对地址后合并进来
  3. 外来源里的 csp_XXX 站点，只有本配置 jar 认识的才保留（避免死站点）
  4. spider jar 镜像进仓库并重算 md5（壳子严格校验 md5）
  5. 变更检测：内容没变不刷提交；但每次都会更新 heartbeat（防 GitHub 60 天无活动停掉定时任务）

用法：
  python scripts/fetch.py                 # 正常跑
  python scripts/fetch.py --dry-run       # 只抓校验，不落盘
  CHECK_ALL=1 python scripts/fetch.py     # 全量体检：逐个测所有入口
退出码：0 正常（有更新或无变化，看 changed 输出） / 2 主源全挂（保留旧版，workflow 只给 warning） / 1 配置错误
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
HISTORY = DIST / "history"
CFG_CANDIDATES = [ROOT / "my.json", ROOT / "sources.json"]

CST = timezone(timedelta(hours=8))
PATHY = re.compile(r'^[.~/]?[^\s"\'<>{}]+\.(js|json|txt|m3u|jar|mjs)$', re.I)  # 允许 [ ] ( ) 空格外的任意文件名


def log(msg: str) -> None:
    print(f"[{datetime.now(CST):%H:%M:%S}] {msg}", flush=True)


def gh_output(**kv) -> None:
    p = os.environ.get("GITHUB_OUTPUT")
    if not p:
        return
    with open(p, "a", encoding="utf-8") as f:
        for k, v in kv.items():
            f.write(f"{k}={v}\n")


def flag(name: str, default: bool = False) -> bool:
    return str(os.environ.get(name, "1" if default else "0")).lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- HTTP
def http_get(url: str, ua: str, timeout: int, retries: int, binary: bool = False):
    last = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": ua,
                "Accept": "*/*" if binary else "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": "https://www.y456y.com/",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            body = b""
            try:
                body = e.read()[:120]
            except Exception:  # noqa: BLE001
                pass
            log(f"  第 {attempt}/{retries} 次失败：{last} {body!r}")
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            log(f"  第 {attempt}/{retries} 次失败：{last}")
        if attempt < retries:
            time.sleep(min(2 ** attempt + random.random(), 10))
    raise RuntimeError(f"拉取失败 {url} -> {last}")


# ---------------------------------------------------------------- JSON
def load_json(text: str):
    """容错解析：允许 // 注释、/* */、尾逗号（不少公开源就是这么写的）"""
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        t = re.sub(r"^\s*//.*$", "", text, flags=re.M)
        t = re.sub(r"/\*.*?\*/", "", t, flags=re.S)
        t = re.sub(r",(\s*[}\]])", r"\1", t)
        return json.loads(t)


def validate(cfg, where: str) -> dict:
    if not isinstance(cfg, dict):
        raise ValueError(f"{where}: 顶层不是 JSON 对象")
    sites = cfg.get("sites")
    if not isinstance(sites, list) or not sites:
        raise ValueError(f"{where}: sites 为空")
    cfg["sites"] = [s for s in sites if isinstance(s, dict) and s.get("key") and s.get("name")]
    log(f"  ✓ {where}: {len(cfg['sites'])} 个站点")
    return cfg


# ---------------------------------------------------------------- 站内相对路径改写
def encode_url(u: str) -> str:
    """中文/空格文件名必须百分号编码，否则 jsDelivr 直接 400（实测 js/139影视.js 不编码=400，编码后 200）"""
    if not isinstance(u, str) or not u.startswith("http"):
        return u
    if all(ord(c) < 128 for c in u):
        return u
    p = urllib.parse.urlsplit(u)
    path = urllib.parse.quote(p.path, safe="/%:@!$&'()*+,;=~-._")
    query = urllib.parse.quote(p.query, safe="=&%#+/:?@!$'()*,;~-._")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, path, query, p.fragment))


def rewrite_paths(site: dict, base: str) -> dict:
    """把 ./lib/x.js → https://cdn/.../lib/x.js，否则换到别人仓库里就 404"""
    if not base:
        return site
    for field in ("api", "ext", "jar", "logo", "icon"):
        v = site.get(field)
        if isinstance(v, str) and v and not v.startswith(("http://", "https://", "csp_", "js:", "py:")):
            # ext 常见复合格式：./json/x.json$$$1 或 ./lib/token.json$$$https://...$$$1，只改写第一段
            head, sep, tail = v.partition("$$$")
            if PATHY.match(head.strip()):
                joined = urllib.parse.urljoin(
                    base, head.strip().lstrip("./") if head.strip().startswith("./") else head.strip()
                )
                site[field] = joined + sep + tail
    for field in ("api", "ext", "jar", "logo", "icon"):
        if isinstance(site.get(field), str):
            site[field] = encode_url(site[field])
    return site


# ---------------------------------------------------------------- 拉一个源
def fetch_source(src: dict, ua: str, timeout: int, retries: int):
    """返回 (cfg, used_url, used_base)；base 用来解析站内相对路径"""
    tries = []
    for u in (src.get("url"), src.get("fallback_url")):
        if u:
            tries.append(u)
    # 反协议兜底：https 挂了试 http，反之亦然
    for u in list(tries):
        if u.startswith("https://"):
            tries.append("http://" + u[8:])
        elif u.startswith("http://"):
            tries.append("https://" + u[7:])

    last = None
    for u in tries:
        base = src.get("base") if u == src.get("url") else src.get("fallback_base")
        if not base:
            base = u.rsplit("/", 1)[0] + "/"
        try:
            body, hdrs = http_get(u, ua, timeout, retries)
            if body.lstrip()[:1] not in (b"{", b"["):
                raise ValueError(
                    f"返回的不是 JSON（{len(body)}B, Content-Type={hdrs.get('Content-Type')}）"
                    f"，多半被 UA 识别或上游回源 503"
                )
            cfg = validate(load_json(body.decode("utf-8-sig")), src.get("name", u))
            return cfg, u, base
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"  ✗ {u} 失败：{e}")
    raise RuntimeError(str(last))


# ---------------------------------------------------------------- 合并
def merge(primary: dict, others: list[tuple[dict, str]], allowed_csp: set[str]) -> tuple[dict, dict]:
    out = json.loads(json.dumps(primary))
    seen_keys = {s.get("key") for s in out["sites"]}
    seen_names = {str(s.get("name", "")).strip().lower() for s in out["sites"]}
    stats = {}
    for cfg, name in others:
        added = dropped_csp = dropped_dup = 0
        for s in cfg.get("sites", []):
            api = str(s.get("api") or "")
            if api.startswith("csp_") and api not in allowed_csp:
                dropped_csp += 1
                continue
            nm = str(s.get("name", "")).strip().lower()
            if s.get("key") in seen_keys or nm in seen_names:
                dropped_dup += 1
                continue
            seen_keys.add(s.get("key"))
            seen_names.add(nm)
            out["sites"].append(s)
            added += 1
        stats[name] = {"added": added, "skip_csp": dropped_csp, "skip_dup": dropped_dup}
        log(f"  + {name}: 新增 {added}，丢弃 csp 不匹配 {dropped_csp}，重复 {dropped_dup}")
    return out, stats


# ---------------------------------------------------------------- 外部资源镜像（自持化）
ASSETS = ROOT / "assets"


def mirror_assets(sites: list[dict], prefixes: list[dict], base_out: str, ua: str, timeout: int, retries: int) -> tuple[list[dict], dict]:
    """把聚合站点引用的外部 js/json 搬进自己仓库，并把 api/ext 改成指向自己的地址。
    下载失败的文件保留原外链（不会因此把站点搞坏）。"""
    from concurrent.futures import ThreadPoolExecutor

    if not prefixes or not base_out:
        return sites, {}

    def pick_head(v: str) -> tuple[str, str, str]:
        head, sep, tail = v.partition("$$$")
        return head.strip(), sep, tail

    remote_map: dict[str, tuple[str, str]] = {}
    for s in sites:
        for f in ("api", "ext", "jar"):
            v = s.get(f)
            if not isinstance(v, str) or not v.startswith("http"):
                continue
            head, _, _ = pick_head(v)
            for item in prefixes:
                pre = item["prefix"]
                if head.startswith(pre):
                    # 注意：head 可能已被百分号编码，落盘必须用解码后的真实文件名
                    rel = urllib.parse.unquote(head[len(pre):].split("?")[0])
                    remote_map[head] = (item.get("slug") or "misc", rel)
                    break

    if not remote_map:
        log("没有需要镜像的外部资源")
        return sites, {}

    log(f"外部资源镜像：共 {len(remote_map)} 个文件")

    def fetch_one(item):
        url, (slug, rel) = item
        safe_rel = Path(rel.replace("\\", "/"))
        dest = ASSETS / slug / safe_rel
        try:
            data, _ = http_get(url, ua, timeout, retries, binary=True)
            if not data:
                raise ValueError("空文件")
            dest.parent.mkdir(parents=True, exist_ok=True)
            old = dest.read_bytes() if dest.exists() else None
            if old != data:
                dest.write_bytes(data)
            return url, {"local": str(dest.relative_to(ROOT)), "size": len(data),
                         "sha256": hashlib.sha256(data).hexdigest()[:16], "changed": old != data}
        except Exception as e:  # noqa: BLE001
            if dest.exists() and dest.stat().st_size > 0:
                return url, {"local": str(dest.relative_to(ROOT)), "size": dest.stat().st_size,
                             "sha256": hashlib.sha256(dest.read_bytes()).hexdigest()[:16],
                             "changed": False, "stale": True}
            return url, {"error": str(e)[:80]}

    results = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for url, meta in ex.map(fetch_one, list(remote_map.items())):
            results[url] = meta

    ok = {u: m for u, m in results.items() if "error" not in m}
    stale = sum(1 for m in ok.values() if m.get("stale"))
    log(f"  成功 {len(ok)} / 失败 {len(results) - len(ok)}（失败但已有本地副本的用本地 {stale} 个，其余保留原外链）")

    local_url = {}
    for url, (slug, rel) in remote_map.items():
        if url in ok:
            local_url[url] = f"{base_out}/assets/{slug}/{urllib.parse.quote(rel, safe='/')}"

    for s in sites:
        for f in ("api", "ext", "jar"):
            v = s.get(f)
            if not isinstance(v, str) or not v.startswith("http"):
                continue
            head, sep, tail = pick_head(v)
            if head in local_url:
                s[f] = local_url[head] + sep + tail

    # 清理映射目录里已经不再被引用的文件（比如文件名从编码名纠正为真实名之后留下的残骸）
    expected = {str(ASSETS / slug / Path(rel)) for _u, (slug, rel) in remote_map.items()}
    removed = 0
    for slug in {v[0] for v in remote_map.values()}:
        base_dir = ASSETS / slug
        if not base_dir.exists():
            continue
        for f in base_dir.rglob("*"):
            if f.is_file() and str(f) not in expected:
                f.unlink()
                removed += 1
    if removed:
        log(f"  清理陈旧资源 {removed} 个")

    stats = {
        "files": len(remote_map),
        "mirrored": len(ok),
        "failed": len(results) - len(ok),
        "bytes": sum(m["size"] for m in ok.values()),
    }
    return sites, stats


# ---------------------------------------------------------------- spider 镜像
def mirror_spider(cfg: dict, ua: str, timeout: int, retries: int) -> dict:
    raw = str(cfg.get("spider", ""))
    url = raw.split(";")[0].strip()
    if not url.startswith("http"):
        log("spider 不是远程链接，跳过镜像")
        return cfg

    owner = os.environ.get("GH_OWNER") or "OWNER"
    repo = os.environ.get("GH_REPO") or "REPO"
    branch = os.environ.get("GH_BRANCH") or "main"
    base = os.environ.get("SPIDER_BASE") or f"https://cdn.jsdelivr.net/gh/{owner}/{repo}@{branch}"

    local = DIST / "spider.jar"
    upstream_md5 = raw.split(";md5;")[-1].strip() if ";md5;" in raw else ""
    if local.exists() and upstream_md5 and hashlib.md5(local.read_bytes()).hexdigest() == upstream_md5:
        log(f"spider 未变化（md5 命中缓存 {upstream_md5}），跳过下载")
        cfg["spider"] = f"{base}/dist/spider.jar;md5;{upstream_md5}"
        return cfg

    try:
        data, _ = http_get(url, ua, timeout, retries, binary=True)
    except Exception as e:  # noqa: BLE001
        log(f"! spider 下载失败，保留上游原链接：{e}")
        return cfg

    if len(data) < 20 * 1024:
        log(f"! spider 体积异常（{len(data)}B），保留上游原链接")
        return cfg

    DIST.mkdir(parents=True, exist_ok=True)
    tmp = DIST / "spider.jar"
    tmp.write_bytes(data)
    if not zipfile.is_zipfile(tmp):
        log("! 下载内容不是 zip/jar，丢弃")
        tmp.unlink(missing_ok=True)
        return cfg

    md5 = hashlib.md5(data).hexdigest()
    if upstream_md5 and upstream_md5 != md5:
        log(f"! md5 与上游声明不一致（上游 {upstream_md5} / 实际 {md5}），以实际值写回")
    cfg["spider"] = f"{base}/dist/spider.jar;md5;{md5}"
    log(f"spider 已镜像：{len(data)/1024/1024:.2f} MB, md5={md5}")
    return cfg


# ---------------------------------------------------------------- 主流程
def find_config() -> Path:
    for p in CFG_CANDIDATES:
        if p.exists():
            return p
    raise SystemExit("找不到 my.json")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--config")
    args = ap.parse_args()

    cfg_path = Path(args.config) if args.config else find_config()
    conf = json.loads(cfg_path.read_text(encoding="utf-8"))
    opts = conf.get("options", {})

    # spider 的托管基址：jsDelivr 会 403 掉 .jar（实测），所以 jar 走 GitHub Pages
    if opts.get("spider_base") and not os.environ.get("SPIDER_BASE"):
        os.environ["SPIDER_BASE"] = str(opts["spider_base"]).rstrip("/")

    ua = os.environ.get("UPSTREAM_UA") or opts.get("ua", "okhttp/3.12.0")
    timeout = int(opts.get("timeout", 20))
    retries = int(opts.get("retries", 2))
    keep = int(opts.get("keep_history", 8))
    do_mirror = flag("MIRROR_SPIDER", bool(opts.get("mirror_spider", True)))
    do_rewrite = bool(opts.get("aggregate_relrewrite", True))
    want_heartbeat = bool(opts.get("heartbeat", True))
    do_assets = flag("MIRROR_ASSETS", bool(opts.get("mirror_assets", False)))
    asset_prefixes = opts.get("asset_prefixes") or []
    check_all = flag("CHECK_ALL", False)
    first_ok_only = flag("FIRST_OK_ONLY", bool(opts.get("first_ok_only", True)))

    sources = conf.get("sources", [])
    primaries = [s for s in sources if s.get("enabled", True) and s.get("role", "primary") == "primary"]
    aggregates = [s for s in sources if s.get("enabled", True) and s.get("role") == "aggregate"]

    log(f"配置：{cfg_path.name}（主源 {len(primaries)}，补充源 {len(aggregates)}）")

    # ---- 主源
    primary = None
    ok_sources, failed = [], []
    for src in primaries:
        if primary is not None and first_ok_only and not check_all:
            log("首个主源已成功，其余入口当故障池跳过（CHECK_ALL=1 可全量体检）")
            break
        log(f"主源 {src.get('name')} <{src.get('url')}>")
        try:
            cfg, used, _ = fetch_source(src, ua, timeout, retries)
            ok_sources.append({"id": src.get("id"), "name": src.get("name"), "url": used, "sites": len(cfg["sites"]), "role": "primary"})
            if primary is None:
                primary = cfg
        except Exception as e:  # noqa: BLE001
            failed.append({"id": src.get("id"), "url": src.get("url"), "error": str(e)})

    if primary is None:
        log("所有主源都失败，保留上一次的 dist/ 产物不动")
        gh_output(changed="false", ok="false")
        return 2

    # ---- 补充源（聚合）
    others = []
    for src in aggregates:
        log(f"补充源 {src.get('name')} <{src.get('url')}>")
        try:
            cfg, used, base = fetch_source(src, ua, timeout, retries)
            if do_rewrite:
                cfg["sites"] = [rewrite_paths(s, base) for s in cfg["sites"]]
            others.append((cfg, src.get("name", used)))
            ok_sources.append({"id": src.get("id"), "name": src.get("name"), "url": used, "sites": len(cfg["sites"]), "role": "aggregate"})
        except Exception as e:  # noqa: BLE001
            log(f"  ✗ {src.get('name')} 失败：{e}")
            failed.append({"id": src.get("id"), "url": src.get("url"), "error": str(e)})

    allowed_csp = {s.get("api") for s in primary["sites"] if str(s.get("api", "")).startswith("csp_")}
    out, merge_stats = merge(primary, others, allowed_csp)
    log(f"聚合结果：{len(primary['sites'])} → {len(out['sites'])} 个站点")

    asset_stats = {}
    if do_assets and not args.dry_run:
        asset_base = (os.environ.get("SPIDER_BASE") or str(opts.get("spider_base", "")).rstrip("/")
                      or f"https://cdn.jsdelivr.net/gh/{os.environ.get('GH_OWNER','OWNER')}/{os.environ.get('GH_REPO','REPO')}@{os.environ.get('GH_BRANCH','main')}")
        out["sites"], asset_stats = mirror_assets(out["sites"], asset_prefixes, asset_base, ua, timeout, retries)

    if do_mirror and not args.dry_run:
        out = mirror_spider(out, ua, timeout, retries)

    payload = json.dumps(out, ensure_ascii=False, indent=1)
    sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    now = datetime.now(CST)

    # ---- 入口变体：同一个配置换不同托管前缀（例如整份走 gh-proxy 反代）
    variants = opts.get("variants") or []
    variant_payloads = {}
    for v in variants:
        frm, to = v.get("from"), v.get("to")
        if not (v.get("file") and frm and to):
            continue
        raw = json.dumps(out, ensure_ascii=False, indent=1).replace(frm, to)
        variant_payloads[v["file"]] = raw
        log(f"生成变体 {v['file']}：{frm} → {to}")

    variant_changed = False
    for fname, body in variant_payloads.items():
        fp = DIST / fname
        if not fp.exists() or fp.read_text(encoding="utf-8").strip() != body.strip():
            variant_changed = True

    meta_path = DIST / "meta.json"
    old_meta = {}
    if meta_path.exists():
        try:
            old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old_meta = {}
    changed = old_meta.get("sha256") != sha or variant_changed

    direct = [u for u in [
        os.environ.get("PRIMARY_URL", ""),
        (str(opts.get("spider_base", "")).rstrip("/") + "/dist/interface.json") if opts.get("spider_base") else "",
        f"https://cdn.jsdelivr.net/gh/{os.environ.get('GH_OWNER','OWNER')}/{os.environ.get('GH_REPO','REPO')}@{os.environ.get('GH_BRANCH','main')}/dist/interface.json",
        f"https://raw.githubusercontent.com/{os.environ.get('GH_OWNER','OWNER')}/{os.environ.get('GH_REPO','REPO')}/{os.environ.get('GH_BRANCH','main')}/dist/interface.json",
    ] if u]

    meta = {
        "updated_at": now.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "version": int(old_meta.get("version", 0)) + (1 if changed else 0),
        "sha256": sha,
        "sites_total": len(out["sites"]),
        "sites_primary": len(primary["sites"]),
        "spider": out.get("spider", ""),
        "spider_md5": out.get("spider", "").split(";md5;")[-1] if ";md5;" in out.get("spider", "") else "",
        "merge": merge_stats,
        "assets": asset_stats,
        "sources_ok": ok_sources,
        "sources_failed": failed,
        "direct_urls": direct,
    }

    if args.dry_run:
        log(f"dry-run：{len(out['sites'])} 站点，sha256={sha[:16]}…，changed={changed}")
        return 0

    DIST.mkdir(parents=True, exist_ok=True)
    HISTORY.mkdir(parents=True, exist_ok=True)

    if changed:
        text = payload + "\n"
        (DIST / "interface.json").write_text(text, encoding="utf-8")
        (DIST / "last-good.json").write_text(text, encoding="utf-8")
        for fname, body in variant_payloads.items():
            (DIST / fname).write_text(body + "\n", encoding="utf-8")
        (HISTORY / f"{now:%Y%m%d-%H%M}.json").write_text(text, encoding="utf-8")
        olds = sorted(HISTORY.glob("*.json"))
        if len(olds) > keep:
            for p in olds[:-keep]:
                p.unlink(missing_ok=True)
        log(f"已写入 dist/interface.json（v{meta['version']}，{len(out['sites'])} 站点）")
    else:
        log("接口内容无变化，跳过写 interface.json")

    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    # 心跳：确保仓库每周都有一次提交，规避 GitHub「60 天无活动停用 scheduled workflow」
    hb_changed = False
    if want_heartbeat:
        hb_path = DIST / "heartbeat.json"
        today = now.strftime("%Y-%m-%d")
        old = {}
        if hb_path.exists():
            try:
                old = json.loads(hb_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                old = {}
        hb_changed = old.get("date") != today
        hb_path.write_text(
            json.dumps(
                {
                    "date": today,
                    "updated_at": now.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "version": meta["version"],
                    "sites": len(out["sites"]),
                    "note": "每周自动写一次，防止 GitHub 因仓库长期无提交停用定时任务",
                },
                ensure_ascii=False,
                indent=1,
            ) + "\n",
            encoding="utf-8",
        )

    (DIST / "sources.txt").write_text(
        "上游源状态（" + now.strftime("%Y-%m-%d %H:%M") + "）\n"
        + "\n".join([f"OK   [{s['role']}] {s['name']}: {s['url']} ({s['sites']} 站点)" for s in ok_sources]
                    + [f"FAIL {s['url']}: {s['error'][:90]}" for s in failed])
        + f"\n\n合并明细：\n" + "\n".join(
            f"  {k}: +{v['added']} 新增 / -{v['skip_csp']} csp不匹配 / -{v['skip_dup']} 重复"
            for k, v in merge_stats.items()
        )
        + "\n",
        encoding="utf-8",
    )

    gh_output(changed="true" if (changed or hb_changed) else "false", ok="true")
    log(f"完成：sites={len(out['sites'])}，接口{'有' if changed else '无'}变化，心跳{'已刷新' if hb_changed else '未变'}，commit={'需要' if (changed or hb_changed) else '不需要'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
