#!/usr/bin/env python3
"""回填 2026-12-13 Stage 4 批量导入 archive 文档的作者与发布时间

背景: import_the_one_markdown.py 的 archive->doc 路径未传 author/published_at，
后端兜底 published_at=导入时刻、author=NULL，前端把源名"文档库"当作者显示。
本脚本从 git 恢复的原件提取真实元数据（见 doc_meta_extract.py），经
`POST /api/library/import` 按 original_path 幂等回写（免部署；该接口更新路径
支持 author/published_at/url，不传 assets 则正文与资源不动）。

无本地时间线索的条目保留导入时间，并在 frontmatter 标注 published_at_source=import；
Notion `最后更新` 整理时间存 notion_updated 备查，不冒充发布时间。
所有条目的原值写入报告 JSON，可据此回滚。

原件恢复（the-one 仓库根目录执行）:
  mkdir -p allin-one/.temp/doc-meta-census
  git archive f371097^ archive/ | tar -x -C allin-one/.temp/doc-meta-census/

用法:
  python3 scripts/migration/backfill_doc_metadata.py \
    --archive-dir .temp/doc-meta-census \
    --report-out .temp/backfill_doc_metadata_report.json          # 干跑预览
  python3 scripts/migration/backfill_doc_metadata.py ... --apply  # 实际回写
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from doc_meta_extract import extract_doc_meta  # noqa: E402

MAX_BATCH_ITEMS = 25
DEFAULT_API_BASE = os.environ.get("ALLIN_API_BASE", "http://192.168.1.103:8000")


def _load_api_key() -> str:
    """环境变量 ALLIN_API_KEY -> macOS Keychain(service=allin-api-key) -> allin-one/.env"""
    k = os.environ.get("ALLIN_API_KEY")
    if k:
        return k
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", "allin-api-key", "-w"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    envpath = Path(__file__).resolve().parents[2] / ".env"
    if envpath.exists():
        for line in envpath.read_text(encoding="utf-8").splitlines():
            if line.startswith("API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def _request(opener, method: str, url: str, api_key: str, payload: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=120) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if res.get("code") != 0:
        raise RuntimeError(f"{method} {url} failed: {res.get('message')}")
    return res


def _ext_id_for(original_path: str) -> str:
    """与 library.py 导入幂等键一致: import:doc:sha256(original_path)[:28]"""
    return "import:doc:" + hashlib.sha256(original_path.strip().encode("utf-8")).hexdigest()[:28]


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _yaml_value(v: Any) -> str:
    """双引号 JSON 风格标量，兼容后端轻量解析器与 PyYAML"""
    return json.dumps(str(v), ensure_ascii=False)


def _build_markdown(fm: dict[str, Any], body: str) -> str:
    lines = [f"{k}: {_yaml_value(v)}" for k, v in fm.items() if v is not None]
    return "---\n" + "\n".join(lines) + "\n---\n\n" + (body or "")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--archive-dir", required=True, help="git 恢复的原件目录（内含 archive/）")
    ap.add_argument("--api-base", default=DEFAULT_API_BASE)
    ap.add_argument("--api-key", default="")
    ap.add_argument("--report-out", default="")
    ap.add_argument("--apply", action="store_true", help="实际回写（默认干跑预览）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 篇（调试用）")
    args = ap.parse_args()

    api_key = args.api_key or _load_api_key()
    base = args.api_base.rstrip("/")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    archive_root = Path(args.archive_dir).resolve()
    archive_dir = archive_root / "archive"
    if not archive_dir.is_dir():
        print(f"错误: {archive_dir} 不存在（应内含 archive/ 子目录）", file=sys.stderr)
        return 1

    # 1. 全量 doc 列表 -> external_id 索引
    print("拉取 doc 列表...")
    by_ext: dict[str, dict] = {}
    page = 1
    while True:
        res = _request(opener, "GET", f"{base}/api/content?kind=doc&page={page}&page_size=100", api_key)
        items = res["data"]
        for it in items:
            by_ext[it["external_id"]] = it
        if len(items) < 100:
            break
        page += 1
    print(f"  共 {len(by_ext)} 篇 doc")

    # 2. 逐篇匹配 + 提取 + 构造回写条目
    files = sorted(p for p in archive_dir.rglob("*.md") if p.is_file())
    if args.limit:
        files = files[: args.limit]
    entries: list[dict] = []
    records: list[dict] = []
    unmatched: list[str] = []
    no_author: list[str] = []
    t0 = time.monotonic()

    for i, p in enumerate(files):
        rel_path = str(p.relative_to(archive_root))
        ext_id = _ext_id_for(rel_path)
        item = by_ext.get(ext_id)
        if item is None:
            unmatched.append(rel_path)
            continue
        detail = _request(opener, "GET", f"{base}/api/content/{item['id']}", api_key)["data"]
        raw = detail.get("raw_data") or {}
        body = detail.get("body") or ""
        text = p.read_text("utf-8", errors="ignore")
        meta = extract_doc_meta(rel_path, text)

        pub_db = _parse_dt(detail.get("published_at"))
        col_db = _parse_dt(detail.get("collected_at"))
        is_import_time = bool(pub_db and col_db and abs((pub_db - col_db).total_seconds()) <= 2)

        new_author = meta["author"] or detail.get("author")
        author_source = meta["author_source"] or ("existing" if detail.get("author") else None)
        if meta["published_at"]:
            new_pub = meta["published_at"].strftime("%Y-%m-%d %H:%M:%S")
            pub_source = meta["published_at_source"]
        else:
            new_pub = detail.get("published_at")  # 原样保留（导入时间或已有真实时间）
            pub_source = "import" if is_import_time else "existing"
        new_url = detail.get("url") or meta["url"]

        fm = dict(raw.get("frontmatter") or {})
        fm.update({
            "title": detail.get("title"),
            "author_source": author_source,
            "published_at_source": pub_source,
            "meta_backfill": "2026-12-15",
            "original_imported_at": raw.get("imported_at"),
        })
        if meta["notion_updated"]:
            fm["notion_updated"] = meta["notion_updated"]
        if meta["original_source"]:
            fm["original_source"] = meta["original_source"]

        entry: dict[str, Any] = {
            "kind": "doc",
            "markdown": _build_markdown(fm, body),
            "original_path": rel_path,
            "published_at": new_pub,
        }
        if new_author:
            entry["author"] = new_author
        if new_url:
            entry["url"] = new_url
        entries.append(entry)
        records.append({
            "id": item["id"],
            "original_path": rel_path,
            "title": detail.get("title"),
            "before": {
                "author": detail.get("author"),
                "published_at": detail.get("published_at"),
                "url": detail.get("url"),
                "frontmatter": raw.get("frontmatter"),
                "imported_at": raw.get("imported_at"),
            },
            "after": {"author": new_author, "published_at": new_pub, "url": new_url,
                      "author_source": author_source, "published_at_source": pub_source},
        })
        if not new_author:
            no_author.append(rel_path)
        if (i + 1) % 200 == 0:
            print(f"  已处理 {i + 1}/{len(files)} ({time.monotonic() - t0:.0f}s)")

    # 3. 汇总
    from collections import Counter
    a_src = Counter(r["after"]["author_source"] for r in records)
    p_src = Counter(r["after"]["published_at_source"] for r in records)
    real_dates = sum(1 for r in records if r["after"]["published_at_source"] not in ("import", "existing"))
    print(f"\n匹配 {len(records)} 篇，未匹配 {len(unmatched)} 篇，作者仍缺失 {len(no_author)} 篇")
    print("作者来源分布:", dict(a_src))
    print("时间来源分布:", dict(p_src))
    print(f"恢复真实日期: {real_dates} 篇")
    if unmatched:
        print("未匹配文件:", unmatched[:10])
    if no_author:
        print("作者缺失文件:", no_author[:15])
    print("\n变更样例（前 8 篇）:")
    for r in records[:8]:
        b, a = r["before"], r["after"]
        print(f"  {r['title'][:30]}: author {b['author']!r}->{a['author']!r} ({a['author_source']}), "
              f"pub {str(b['published_at'])[:10]}->{str(a['published_at'])[:10]} ({a['published_at_source']})")

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "api_base": base, "applied": args.apply,
        "matched": len(records), "unmatched": unmatched, "no_author": no_author,
        "author_source_dist": dict(a_src), "published_at_source_dist": dict(p_src),
        "records": records,
    }

    # 4. 回写
    if args.apply:
        print(f"\n开始回写 {len(entries)} 篇（每批 {MAX_BATCH_ITEMS}）...")
        updated = created = 0
        for i in range(0, len(entries), MAX_BATCH_ITEMS):
            batch = entries[i:i + MAX_BATCH_ITEMS]
            res = _request(opener, "POST", f"{base}/api/library/import", api_key,
                           {"kind": "doc", "items": batch})
            d = res["data"]
            updated += d["updated"]
            created += d["created"]
            if d["created"]:
                print(f"  警告: 批 {i // MAX_BATCH_ITEMS + 1} 出现新增 {d['created']} 条（预期全部幂等更新）")
        print(f"回写完成: 更新 {updated}，新增 {created}")
        report["apply_result"] = {"updated": updated, "created": created}
        # 抽样验证
        print("\n抽样验证:")
        for r in records[:3] + records[len(records) // 2:len(records) // 2 + 2]:
            d = _request(opener, "GET", f"{base}/api/content/{r['id']}", api_key)["data"]
            print(f"  {d['title'][:30]}: author={d.get('author')!r} pub={str(d.get('published_at'))[:19]} "
                  f"fm_source={(d.get('raw_data') or {}).get('frontmatter', {}).get('published_at_source')}")
    else:
        print("\n[干跑] 未写入。确认无误后加 --apply 执行。")

    if args.report_out:
        out = Path(args.report_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"报告已写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
