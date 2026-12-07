#!/usr/bin/env python3
"""将 `the-one` 仓库的历史沉淀（`archive/` 与 2015–2025 Apple Notes `journal/`）批量幂等导入 v2

设计依据:
  - the-one `_spec/goal/50-用例.md` §2.3
  - the-one `_spec/决策记录.md` D37, D39, D40
  - 严格遵守只读原则：本脚本只读取 `the-one` 原文件并通过 `/api/library/import` 写入 v2，绝不修改或删除 `the-one` 任何文件。

用法（在 Mac 本机执行，直连 `:8010` 或正式 `:8000`）:
  python3 allin-one/scripts/migration/import_the_one_markdown.py \
    --api-base http://192.168.1.103:8010 \
    --api-key "$API_KEY" \
    --the-one-root /Users/lin/workspace/the-one
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import unquote

MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
WIKI_IMG_RE = re.compile(r"!\[\[([^\]]+)\]\]")

MAX_BATCH_ITEMS = 25
MAX_BATCH_BYTES = 8 * 1024 * 1024  # 单批 JSON 载荷上限 ~8MB，避免超大图片单次请求超时


def _build_opener() -> urllib.request.OpenerDirector:
    # 绕过本机 HTTP 代理直连局域网 IP
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _post_import_batch(
    opener: urllib.request.OpenerDirector,
    api_base: str,
    api_key: str,
    kind: str,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    payload = json.dumps({"kind": kind, "items": items}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(
        f"{api_base.rstrip('/')}/api/library/import",
        data=payload,
        headers=headers,
        method="POST",
    )
    with opener.open(req, timeout=120) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if res.get("code") != 0:
        raise RuntimeError(f"Import batch failed: {res}")
    return res["data"]


def _resolve_local_attachment(md_file: Path, raw_ref: str, assets_dir: Path) -> Path | None:
    dec = unquote(raw_ref)
    cand1 = (md_file.parent / dec).resolve()
    if cand1.is_file():
        return cand1
    cand2 = (assets_dir / Path(dec).name).resolve()
    if cand2.is_file():
        return cand2
    return None


def _prepare_markdown_and_assets(
    md_file: Path,
    the_one_root: Path,
    assets_dir: Path,
) -> tuple[str, list[dict[str, Any]], list[tuple[str, str]]]:
    text = md_file.read_text("utf-8", errors="ignore")
    # 兼容极少数在 YAML frontmatter 之前带有 `> 星期X` 前导行的历史笔记
    text = re.sub(r"\A(?:>\s*星期[^\r\n]*\r?\n\s*)+(?=---\r?\n)", "", text)
    missing_refs: list[tuple[str, str]] = []
    seen_refs: dict[str, dict[str, Any]] = {}
    rel_doc_path = str(md_file.relative_to(the_one_root))

    # 1. 将 Obsidian ![[foo.png|600]] 转为标准 Markdown ![foo.png](foo.png)，便于统一落地改写
    def _wiki_repl(m: re.Match) -> str:
        inner = m.group(1).strip()
        target = inner.split("|", 1)[0].strip()
        return f"![{Path(target).name}]({target})"

    text = WIKI_IMG_RE.sub(_wiki_repl, text)

    # 2. 扫描标准 Markdown 图片引用，收集存在的本地附件
    for m in MD_IMG_RE.finditer(text):
        raw_target = m.group(2).strip()
        # 去掉可选 title: ![alt](path "title")
        clean_ref = raw_target.split()[0].strip("<>") if raw_target else ""
        if not clean_ref or clean_ref.startswith(("http://", "https://", "data:", "#", "/api/assets/")):
            continue
        if clean_ref in seen_refs:
            continue
        fp = _resolve_local_attachment(md_file, clean_ref, assets_dir)
        if fp is None:
            missing_refs.append((rel_doc_path, clean_ref))
            continue
        raw_bytes = fp.read_bytes()
        mime = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
        seen_refs[clean_ref] = {
            "filename": fp.name,
            "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
            "mime": mime,
            "role": "inline",
            "original_ref": clean_ref,
        }

    return text, list(seen_refs.values()), missing_refs


def _flush_batches(
    opener: urllib.request.OpenerDirector,
    api_base: str,
    api_key: str,
    kind: str,
    entries: list[dict[str, Any]],
) -> tuple[int, int]:
    created_total = updated_total = 0
    cur_batch: list[dict[str, Any]] = []
    cur_bytes = 0

    for entry in entries:
        est_size = len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
        if cur_batch and (len(cur_batch) >= MAX_BATCH_ITEMS or cur_bytes + est_size > MAX_BATCH_BYTES):
            data = _post_import_batch(opener, api_base, api_key, kind, cur_batch)
            created_total += data["created"]
            updated_total += data["updated"]
            cur_batch = []
            cur_bytes = 0
        cur_batch.append(entry)
        cur_bytes += est_size

    if cur_batch:
        data = _post_import_batch(opener, api_base, api_key, kind, cur_batch)
        created_total += data["created"]
        updated_total += data["updated"]

    return created_total, updated_total


def main() -> int:
    parser = argparse.ArgumentParser(description="Import the-one archive/ and Apple Notes journal/ into Allin-One v2")
    parser.add_argument("--api-base", required=True, help="v2 API 地址，如 http://192.168.1.103:8010")
    parser.add_argument("--api-key", default=os.environ.get("ALLIN_API_KEY", ""), help="API Key")
    parser.add_argument("--the-one-root", default="/Users/lin/workspace/the-one", help="the-one 仓库根目录")
    parser.add_argument("--report-out", default="", help="导入报告 JSON 输出路径")
    args = parser.parse_args()

    t0 = time.monotonic()
    root = Path(args.the_one_root).resolve()
    archive_dir = root / "archive"
    journal_dir = root / "journal"
    assets_dir = root / "_assets"
    opener = _build_opener()

    # 1. 扫描并导入 archive/ -> kind=doc
    archive_files = sorted(p for p in archive_dir.rglob("*.md") if p.is_file())
    doc_entries: list[dict[str, Any]] = []
    all_missing_refs: list[tuple[str, str]] = []
    total_attached_imgs = 0

    for p in archive_files:
        rel_path = str(p.relative_to(root))
        md_text, assets_list, missing = _prepare_markdown_and_assets(p, root, assets_dir)
        all_missing_refs.extend(missing)
        total_attached_imgs += len(assets_list)
        # 用 archive/ 下的第一级子目录作为分类标签（若有）
        rel_parts = p.relative_to(archive_dir).parts
        auto_tags = [rel_parts[0]] if len(rel_parts) > 1 else []
        doc_entries.append(
            {
                "kind": "doc",
                "markdown": md_text,
                "original_path": rel_path,
                "tags": auto_tags,
                "assets": assets_list,
            }
        )

    print(f"[archive] 准备导入 {len(doc_entries)} 篇文档（解析到本地附件 {total_attached_imgs} 个，缺失历史外链 {len(all_missing_refs)} 个）...")
    doc_created, doc_updated = _flush_batches(opener, args.api_base, args.api_key, "doc", doc_entries)
    print(f"[archive] 导入完成：新增 {doc_created} 篇，幂等更新 {doc_updated} 篇")

    # 2. 扫描并导入 journal/ 2015-2025 Apple Notes -> kind=note (initial_status=processed)
    journal_files = sorted(p for p in journal_dir.rglob("*.md") if p.is_file())
    apple_note_entries: list[dict[str, Any]] = []
    skipped_journal_breakdown = {"y2026_ai_logs": 0, "pre2026_non_apple": 0}

    for p in journal_files:
        rel_path = str(p.relative_to(root))
        raw_head = p.read_text("utf-8", errors="ignore")
        if "source: Apple Notes" in raw_head[:500]:
            md_text, assets_list, missing = _prepare_markdown_and_assets(p, root, assets_dir)
            all_missing_refs.extend(missing)
            apple_note_entries.append(
                {
                    "kind": "note",
                    "markdown": md_text,
                    "original_path": rel_path,
                    "initial_status": "processed",
                    "assets": assets_list,
                }
            )
        elif p.relative_to(journal_dir).parts[0].startswith("2026"):
            skipped_journal_breakdown["y2026_ai_logs"] += 1
        else:
            skipped_journal_breakdown["pre2026_non_apple"] += 1

    print(
        f"[journal] 准备导入 Apple Notes 备忘 {len(apple_note_entries)} 篇 "
        f"（跳过 2026 AI 会话日志 {skipped_journal_breakdown['y2026_ai_logs']} 篇、"
        f"非 Apple Notes 历史合集 {skipped_journal_breakdown['pre2026_non_apple']} 篇）..."
    )
    note_created, note_updated = _flush_batches(opener, args.api_base, args.api_key, "note", apple_note_entries)
    print(f"[journal] 导入完成：新增 {note_created} 篇，幂等更新 {note_updated} 篇")

    report = {
        "archive_files_scanned": len(archive_files),
        "archive_created": doc_created,
        "archive_updated": doc_updated,
        "archive_assets_attached": total_attached_imgs,
        "journal_apple_notes_scanned": len(apple_note_entries),
        "journal_created": note_created,
        "journal_updated": note_updated,
        "skipped_journal": skipped_journal_breakdown,
        "missing_local_image_refs": all_missing_refs,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }
    if args.report_out:
        out_p = Path(args.report_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== the-one 历史沉淀导入完成，耗时 {report['elapsed_seconds']}s ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
