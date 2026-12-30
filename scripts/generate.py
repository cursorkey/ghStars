#!/usr/bin/env python3
"""抓取 GitHub Stars 并按 categories.yml 的规则生成分类目录 README.md"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "categories.yml"
OUTPUT = ROOT / "README.md"
API = "https://api.github.com"
TZ_BJ = timezone(timedelta(hours=8))


def api_get(url: str, token: str | None):
    """优先用 curl 抓取（更抗网络抖动），无 curl 时退回 urllib；无 token 走匿名请求（限额 60 次/小时）"""
    curl = shutil.which("curl")
    if curl:
        cmd = [curl, "-sf", "-m", "90", url,
               "-H", "Accept: application/vnd.github+json",
               "-H", "X-GitHub-Api-Version: 2022-11-28",
               "-H", "User-Agent: stars-catalog"]
        if token:
            cmd += ["-H", f"Authorization: Bearer {token}"]
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"curl 退出码 {proc.returncode}: {proc.stderr.decode(errors='replace')[:200]}")
        return json.loads(proc.stdout.decode("utf-8"))

    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url)
            req.add_header("Accept", "application/vnd.github+json")
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            req.add_header("X-GitHub-Api-Version", "2022-11-28")
            req.add_header("User-Agent", "stars-catalog")
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # 网络抖动时退避重试
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise last_err


def fetch_starred(owner: str, token: str | None):
    """分页拉取全部 Star，每页失败时退避重试"""
    starred, page, per_page = [], 1, 50
    while True:
        q = urllib.parse.urlencode({"per_page": per_page, "page": page})
        batch = None
        for attempt in range(4):
            try:
                batch = api_get(f"{API}/users/{owner}/starred?{q}", token)
                break
            except Exception as e:
                print(f"第 {page} 页第 {attempt + 1} 次抓取失败：{e}，重试中...", flush=True)
                time.sleep(3 * (attempt + 1))
        if batch is None:
            raise RuntimeError(f"第 {page} 页多次重试后仍失败")
        if not batch:
            break
        starred.extend(batch)
        print(f"已抓取 {len(starred)} 个仓库（第 {page} 页）", flush=True)
        if len(batch) < per_page:
            break
        page += 1
    return starred


def _kw_match(keyword: str, text: str) -> bool:
    """英文关键词按词边界匹配（避免 plain/email 误命中 ai），其余做子串匹配"""
    kw = keyword.lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9+\-_.]*", kw):
        return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text) is not None
    return kw in text


def classify(repo: dict, categories: list, default_name: str) -> str:
    """repos 精确匹配 > keywords 关键词匹配 > languages 主语言匹配，命中即返回"""
    full = repo["full_name"].lower()
    text = " ".join(filter(None, [
        repo.get("name") or "",
        repo.get("description") or "",
        " ".join(repo.get("topics") or []),
    ])).lower().replace(".js", "js")
    lang = repo.get("language") or ""
    for cat in categories:
        if full in [r.lower() for r in cat.get("repos", [])]:
            return cat["name"]
        if any(_kw_match(k, text) for k in cat.get("keywords", [])):
            return cat["name"]
        if lang and lang in cat.get("languages", []):
            return cat["name"]
    return default_name


def anchor(name: str) -> str:
    """生成与 GitHub Markdown 锚点一致的 slug"""
    return re.sub(r"[^\w\-]", "", name.lower().replace(" ", "-"))


def build_readme(owner: str, groups: dict) -> str:
    total = sum(len(v) for v in groups.values())
    now = datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M")
    lines = [
        f"# ⭐ {owner} 的 GitHub Stars 分类目录",
        "",
        f"> 共 **{total}** 个项目 · 由 GitHub Actions 每日自动更新 · 更新于 {now}（UTC+8）",
        "",
    ]
    names = [n for n, repos in groups.items() if repos]
    if names:
        lines.append("## 目录")
        lines.append("")
        for name in names:
            lines.append(f"- [{name}](#{anchor(name)})（{len(groups[name])}）")
        lines.append("")
    for name in names:
        lines.append(f"## {name}")
        lines.append("")
        lines.append("| 项目 | 描述 | 最后更新 |")
        lines.append("| --- | --- | --- |")
        for r in sorted(groups[name], key=lambda x: x["updated"], reverse=True):
            lines.append(f"| [{r['full_name']}]({r['url']}) | {r['desc']} | {r['updated']} |")
        lines.append("")
    return "\n".join(lines)


def main():
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    owner = os.environ.get("STARRED_OWNER") or config.get("username")
    token = os.environ.get("GITHUB_TOKEN")
    if not owner:
        sys.exit("缺少 STARRED_OWNER 环境变量或 categories.yml 中的 username")

    include_forks = bool(config.get("include_forks", False))
    default_name = config.get("default_category", "其他")
    categories = config.get("categories", [])

    raw = fetch_starred(owner, token)
    groups = {c["name"]: [] for c in categories}
    groups.setdefault(default_name, [])

    skipped = 0
    for item in raw:
        repo = item["repo"] if "repo" in item else item  # 兼容 star+json 与普通两种响应格式
        if repo.get("fork") and not include_forks:
            skipped += 1
            continue
        cat = classify(repo, categories, default_name)
        groups.setdefault(cat, [])
        groups[cat].append({
            "full_name": repo["full_name"],
            "url": repo["html_url"],
            "desc": (repo.get("description") or "").replace("|", "\\|").replace("\n", " "),
            "updated": (repo.get("pushed_at") or repo.get("updated_at") or "")[:10],
        })

    OUTPUT.write_text(build_readme(owner, groups), encoding="utf-8")
    total = sum(len(v) for v in groups.values())
    print(f"已生成 README.md：{total} 个项目（跳过 {skipped} 个 fork）")


if __name__ == "__main__":
    main()
