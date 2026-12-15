#!/usr/bin/env python3
"""将 `the-one` 仓库的历史沉淀（`archive/`、`journal/` 2015–2026-02 个人笔记、`_assets/` 截图）批量幂等导入 v2

设计依据:
  - the-one `_spec/goal/40-流程.md` §2.3 & `50-用例.md` §2.3
  - the-one `_spec/决策记录.md` D37, D39, D40
  - 严格遵守只读原则：本脚本只读取 `the-one` 原文件并通过 `/api/library/import` 写入 v2，
    输出 `path_to_id` 对账映射，绝不直接修改或删除 `the-one` 任何文件。

用法（在 Mac 本机执行，直连 `:8010` 或正式 `:8000`）:
  python3 allin-one/scripts/migration/import_the_one_markdown.py \
    --api-base http://192.168.1.103:8000 \
    --api-key "$API_KEY" \
    --the-one-root /Users/lin/workspace/the-one \
    --report-out /tmp/stage4_import_report.json
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from doc_meta_extract import extract_doc_meta  # noqa: E402

MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
WIKI_IMG_RE = re.compile(r"!\[\[([^\]]+)\]\]")
H2_DATE_RE = re.compile(r"^##\s*(\d{4}[-.]\d{2}[-.]\d{2})(.*)$", re.M)
LEADING_WEEKDAY_RE = re.compile(r"\A(?:>\s*星期[^\r\n]*\r?\n\s*)+")

MAX_BATCH_ITEMS = 25
MAX_BATCH_BYTES = 8 * 1024 * 1024  # 单批 JSON 载荷上限 ~8MB


def _build_opener() -> urllib.request.OpenerDirector:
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
    # 兼容在 YAML frontmatter 或正文前带有 `> 星期X` 前导行的历史笔记
    text = re.sub(r"\A(?:>\s*星期[^\r\n]*\r?\n\s*)+(?=---\r?\n)", "", text)
    missing_refs: list[tuple[str, str]] = []
    seen_refs: dict[str, dict[str, Any]] = {}
    rel_doc_path = str(md_file.relative_to(the_one_root))

    def _wiki_repl(m: re.Match) -> str:
        inner = m.group(1).strip()
        target = inner.split("|", 1)[0].strip()
        return f"![{Path(target).name}]({target})"

    text = WIKI_IMG_RE.sub(_wiki_repl, text)

    for m in MD_IMG_RE.finditer(text):
        raw_target = m.group(2).strip()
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


def _split_monthly_fragments(md_file: Path, rel_path: str) -> list[dict[str, Any]]:
    """将 `YYYY-MM/碎片笔记合集.md` 按 `## YYYY-MM-DD` 拆为独立按日备忘"""
    txt = md_file.read_text("utf-8", errors="ignore")
    matches = list(H2_DATE_RE.finditer(txt))
    entries: list[dict[str, Any]] = []
    seen_dates: dict[str, int] = {}

    for idx, m in enumerate(matches):
        date_str = m.group(1).replace(".", "-")
        heading_rest = m.group(2).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(txt)
        body = txt[start:end].strip()
        if not body and heading_rest:
            body = heading_rest
        seen_dates[date_str] = seen_dates.get(date_str, 0) + 1
        occ = seen_dates[date_str]
        orig = f"{rel_path}#{date_str}" if occ == 1 else f"{rel_path}#{date_str}-{occ}"
        title = f"{date_str} {heading_rest}".strip() if heading_rest else date_str
        entries.append(
            {
                "kind": "note",
                "title": title,
                "markdown": body or title,
                "published_at": f"{date_str} 12:00:00",
                "original_path": orig,
                "initial_status": "processed",
            }
        )
    return entries


def _split_aphorism_collection(md_file: Path, rel_path: str) -> list[dict[str, Any]]:
    """将 `2026-02/碎片感悟合集.md`（`### 句子` + `🕒 YYYY年M月D日 ...`）拆为独立备忘"""
    txt = md_file.read_text("utf-8", errors="ignore")
    blocks = re.split(r"\n---\s*\n?", txt)
    entries: list[dict[str, Any]] = []
    idx = 0
    for blk in blocks:
        m_title = re.search(r"^###\s+(.+)$", blk, flags=re.M)
        if not m_title:
            continue
        idx += 1
        sentence = m_title.group(1).strip()
        m_ts = re.search(r"🕒\s*(.+)$", blk, flags=re.M)
        pub_raw = m_ts.group(1).strip() if m_ts else "2026-02-01 11:10:57"
        # 提取除标题与时间戳外的附加正文（若有）
        extra_lines = [
            ln.strip()
            for ln in blk.splitlines()
            if ln.strip()
            and not ln.strip().startswith("> 自动合并于")
            and not ln.strip().startswith("### ")
            and not ln.strip().startswith("🕒")
        ]
        body = "\n\n".join([sentence, *extra_lines])
        entries.append(
            {
                "kind": "note",
                "title": sentence[:80],
                "markdown": body,
                "published_at": pub_raw,
                "original_path": f"{rel_path}#{idx:02d}",
                "initial_status": "processed",
            }
        )
    return entries


def _flush_batches(
    opener: urllib.request.OpenerDirector,
    api_base: str,
    api_key: str,
    kind: str,
    entries: list[dict[str, Any]],
    path_to_id: dict[str, str],
) -> tuple[int, int]:
    created_total = updated_total = 0
    cur_batch: list[dict[str, Any]] = []
    cur_bytes = 0

    def _send(batch: list[dict[str, Any]]) -> None:
        nonlocal created_total, updated_total
        data = _post_import_batch(opener, api_base, api_key, kind, batch)
        created_total += data["created"]
        updated_total += data["updated"]
        for it in data.get("items") or []:
            op = it.get("original_path")
            cid = it.get("id")
            if op and cid:
                path_to_id[op] = cid

    for entry in entries:
        est_size = len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
        if cur_batch and (len(cur_batch) >= MAX_BATCH_ITEMS or cur_bytes + est_size > MAX_BATCH_BYTES):
            _send(cur_batch)
            cur_batch = []
            cur_bytes = 0
        cur_batch.append(entry)
        cur_bytes += est_size

    if cur_batch:
        _send(cur_batch)

    return created_total, updated_total


def main() -> int:
    parser = argparse.ArgumentParser(description="Import the-one archive/, historical journal/, and _assets/ into Allin-One v2")
    parser.add_argument("--api-base", required=True, help="v2 API 地址，如 http://192.168.1.103:8000")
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
    path_to_id: dict[str, str] = {}

    # 1. 扫描并导入 archive/ -> kind=doc
    archive_files = sorted(p for p in archive_dir.rglob("*.md") if p.is_file()) if archive_dir.is_dir() else []
    doc_entries: list[dict[str, Any]] = []
    all_missing_refs: list[tuple[str, str]] = []
    total_attached_imgs = 0

    for p in archive_files:
        rel_path = str(p.relative_to(root))
        md_text, assets_list, missing = _prepare_markdown_and_assets(p, root, assets_dir)
        all_missing_refs.extend(missing)
        total_attached_imgs += len(assets_list)
        rel_parts = p.relative_to(archive_dir).parts
        auto_tags = [rel_parts[0]] if len(rel_parts) > 1 else []
        # 元数据提取（2026-12-15 修复：此前未传 author/published_at，
        # 导致批量导入统一落导入时间、作者 NULL 被前端显示为源名"文档库"）
        meta = extract_doc_meta(rel_path, md_text)
        entry: dict[str, Any] = {
            "kind": "doc",
            "markdown": md_text,
            "original_path": rel_path,
            "tags": auto_tags,
            "assets": assets_list,
        }
        if meta["author"]:
            entry["author"] = meta["author"]
        if meta["published_at"]:
            entry["published_at"] = meta["published_at"].strftime("%Y-%m-%d %H:%M:%S")
        if meta["url"]:
            entry["url"] = meta["url"]
        doc_entries.append(entry)

    print(f"[archive] 准备导入 {len(doc_entries)} 篇文档（解析到本地附件 {total_attached_imgs} 个，缺失历史外链 {len(all_missing_refs)} 个）...")
    doc_created, doc_updated = _flush_batches(opener, args.api_base, args.api_key, "doc", doc_entries, path_to_id)
    print(f"[archive] 导入完成：新增 {doc_created} 篇，幂等更新 {doc_updated} 篇")

    # 2. 扫描并导入 journal/ 历史个人笔记（2015 至 2026-02） -> kind=note (initial_status=processed)
    #    保留 2026-03 起的 AI 会话日志（对话日记）在 the-one 不导入
    journal_files = sorted(p for p in journal_dir.rglob("*.md") if p.is_file()) if journal_dir.is_dir() else []
    note_entries: list[dict[str, Any]] = []
    journal_stats = {
        "apple_notes_files": 0,
        "monthly_fragment_files": 0,
        "monthly_fragment_split_notes": 0,
        "standalone_note_files": 0,
        "kept_ai_session_logs": 0,
    }
    migrated_journal_files: list[str] = []

    for p in journal_files:
        rel_path = str(p.relative_to(root))
        month_folder = p.relative_to(journal_dir).parts[0]
        raw_head = p.read_text("utf-8", errors="ignore")

        if "source: Apple Notes" in raw_head[:500]:
            md_text, assets_list, missing = _prepare_markdown_and_assets(p, root, assets_dir)
            all_missing_refs.extend(missing)
            note_entries.append(
                {
                    "kind": "note",
                    "markdown": md_text,
                    "original_path": rel_path,
                    "initial_status": "processed",
                    "assets": assets_list,
                }
            )
            journal_stats["apple_notes_files"] += 1
            migrated_journal_files.append(rel_path)
        elif p.name == "碎片笔记合集.md":
            splits = _split_monthly_fragments(p, rel_path)
            note_entries.extend(splits)
            journal_stats["monthly_fragment_files"] += 1
            journal_stats["monthly_fragment_split_notes"] += len(splits)
            migrated_journal_files.append(rel_path)
        elif p.name == "碎片感悟合集.md":
            splits = _split_aphorism_collection(p, rel_path)
            note_entries.extend(splits)
            journal_stats["monthly_fragment_files"] += 1
            journal_stats["monthly_fragment_split_notes"] += len(splits)
            migrated_journal_files.append(rel_path)
        elif month_folder >= "2026-03":
            journal_stats["kept_ai_session_logs"] += 1
        else:
            md_text, assets_list, missing = _prepare_markdown_and_assets(p, root, assets_dir)
            md_text = LEADING_WEEKDAY_RE.sub("", md_text)
            all_missing_refs.extend(missing)
            note_entries.append(
                {
                    "kind": "note",
                    "markdown": md_text,
                    "original_path": rel_path,
                    "initial_status": "processed",
                    "assets": assets_list,
                }
            )
            journal_stats["standalone_note_files"] += 1
            migrated_journal_files.append(rel_path)

    print(
        f"[journal] 准备导入历史备忘 {len(note_entries)} 条 "
        f"（来自 {len(migrated_journal_files)} 个历史文件：Apple Notes {journal_stats['apple_notes_files']}、"
        f"合集拆条 {journal_stats['monthly_fragment_files']}->{journal_stats['monthly_fragment_split_notes']}、"
        f"独立笔记 {journal_stats['standalone_note_files']}；跳过 2026-03+ AI 会话日志 {journal_stats['kept_ai_session_logs']} 篇）..."
    )
    note_created, note_updated = _flush_batches(opener, args.api_base, args.api_key, "note", note_entries, path_to_id)
    print(f"[journal] 导入完成：新增 {note_created} 条，幂等更新 {note_updated} 条")

    # 3. 扫描并导入 _assets/ 下的独立图片文件 -> kind=file
    asset_files = (
        sorted(p for p in assets_dir.iterdir() if p.is_file() and p.name != ".DS_Store")
        if assets_dir.is_dir()
        else []
    )
    file_entries: list[dict[str, Any]] = []
    for p in asset_files:
        rel_path = str(p.relative_to(root))
        raw_bytes = p.read_bytes()
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        mtime_iso = dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        file_entries.append(
            {
                "kind": "file",
                "title": p.name,
                "markdown": "",
                "published_at": mtime_iso,
                "original_path": rel_path,
                "assets": [
                    {
                        "filename": p.name,
                        "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
                        "mime": mime,
                        "role": "file",
                        "original_ref": rel_path,
                    }
                ],
            }
        )

    file_created = file_updated = 0
    if file_entries:
        print(f"[_assets] 准备导入独立图片文件 {len(file_entries)} 个...")
        file_created, file_updated = _flush_batches(opener, args.api_base, args.api_key, "file", file_entries, path_to_id)
        print(f"[_assets] 导入完成：新增 {file_created} 个，幂等更新 {file_updated} 个")

    report = {
        "archive_files_scanned": len(archive_files),
        "archive_created": doc_created,
        "archive_updated": doc_updated,
        "archive_assets_attached": total_attached_imgs,
        "journal_notes_total": len(note_entries),
        "journal_files_migrated_count": len(migrated_journal_files),
        "journal_files_migrated": migrated_journal_files,
        "journal_breakdown": journal_stats,
        "journal_created": note_created,
        "journal_updated": note_updated,
        "assets_files_scanned": len(file_entries),
        "assets_created": file_created,
        "assets_updated": file_updated,
        "missing_local_image_refs": all_missing_refs,
        "path_to_id": path_to_id,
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
