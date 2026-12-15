#!/usr/bin/env python3
"""archive 文档元数据提取（回填脚本与导入脚本共享）

从 the-one archive/ 原件（Markdown）中提取作者与发布时间。
提取规则按优先级排列，全部基于文件中实际存在的署名/日期线索，不臆造：

作者优先级:
  1. 微信署名行 `原创 X X [账号]` / `X X [账号]` -> wechat_byline
  2. 微信账号行 `[账号](javascript...)`   -> wechat_account（账号映射表）
  3. Notion 头 `分享者:`            -> notion_sharer
  4. Notion 头 `来源:`（干净人名，仅 Notion 式导出/个人文档） -> notion_source
  5. 标题署名 `李录：...`（仅 来源:转载 的剪藏，取首个标题行） -> title_byline
  6. 目录映射（智堡->朱尘Mikko 等）       -> dir_map
  7. 根目录个人文档 / _导读 / Apple Notes 导出 -> personal（林林）

微信剪藏的 `来源:` 头（BIS/宾夕法尼亚联储/公众号名等）是**原文来源机构**，
不是微信作者，只作为 original_source 备查字段返回，不充当 author。

发布时间优先级:
  1. Notion 头 `发布时间:`  -> notion_publish
  2. Notion 头 `创建时间:`  -> notion_created
  3. 正文头 `整理时间：`    -> body_header
  4. frontmatter created/published_at/date -> frontmatter
  5. 文件名 YYYYMMDD / YYYY-MM-DD -> filename
     （排除喻以流年目录：其文件名是历史事件日期，如"234年10月8日"；
       排除仅年份：事件年份 != 写作时间）

`最后更新:` / `更新时间:` 是 Notion 整理时间而非原文发布时间，
只作为 notion_updated 备查字段返回，不充当 published_at。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

PERSONAL_AUTHOR = "林林"

DIR_AUTHOR_MAP = {
    "智堡": "朱尘Mikko",
    "产品沉思录": "Plidezus",
    "喻以流年": "在下流年君",
    "热带榕树": "热带榕树",
    "重远投资观": "重远投资观",
}

ACCOUNT_AUTHOR_MAP = {
    "智堡Mikko": "朱尘Mikko",
    "产品沉思录 PMThinking": "Plidezus",
    "喻以流年": "在下流年君",
    "热带榕树": "热带榕树",
    "重远投资观": "重远投资观",
}

# 微信署名行：名字重复两次 + 账号方括号，"原创"前缀可选
BYLINE_RE = re.compile(r"^(?:原创\s+)?([^\s\[\]]+)\s+\1\s+\[([^\]]+)\]", re.M)
# 仅账号行（无署名名字），如 [智堡Mikko](javascript:void\(0\);)
ACCOUNT_RE = re.compile(r"^\[([^\]]+)\]\(javascript", re.M)
# 标题署名：李录：投资是一个发现自己的过程
TITLE_BYLINE_RE = re.compile(r"^([^\s：:]{2,12})[：:]", re.M)

NON_AUTHOR_SOURCES = {"转载", "原创", "微信公众号", "微信", "网络"}

HEADER_KEYS = ("发布时间", "创建时间", "更新时间", "最后更新", "分享者", "来源", "链接", "整理时间",
               "标签", "类型", "指数", "状态", "推荐到索引", "分类")

NOTION_MARKERS = ("指数", "类型", "创建时间", "发布时间", "分享者")


def _header(text: str, key: str) -> str | None:
    """取正文前 1500 字符内的 `键: 值` / `键： 值` 头（Notion 导出风格）"""
    m = re.search(r"^" + key + r"[:：][ \t]*(.+)$", text[:1500], re.M)
    return m.group(1).strip() if m else None


def parse_flexible_date(val: Any) -> datetime | None:
    """解析 ISO / 中文日期（2024年5月22日 21:20 / 2024年3月23日 星期六 00:02:49）"""
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    s = str(val).strip()
    s = re.sub(r"星期[一二三四五六日天]", "", s).strip()
    m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh, mm, ss = (int(m.group(i) or 0) for i in (4, 5, 6))
        try:
            return datetime(y, mo, d, hh, mm, ss)
        except ValueError:
            return None
    for candidate in (s, s.replace("Z", "+00:00")):
        try:
            dt = datetime.fromisoformat(candidate)
            return dt.replace(tzinfo=None)
        except ValueError:
            continue
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def _clean_person_name(source: str) -> str | None:
    """来源头 -> 干净人名；URL/markdown 链接/超长/机构性值返回 None"""
    s = source.strip()
    if not s or "http" in s or "[" in s or len(s) > 15 or s in NON_AUTHOR_SOURCES:
        return None
    m = re.search(r"[“\"']([^”\"']{2,15})[”\"']", s)
    if m:
        return m.group(1)
    if s.startswith(("微信公众号", "公众号")):
        return None
    return s


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", text, re.DOTALL)
    if not m:
        return {}
    fm: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.strip().startswith("#"):
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip('"').strip("'")
    return fm


def extract_doc_meta(rel_path: str, text: str) -> dict[str, Any]:
    """返回 {author, author_source, published_at, published_at_source,
    notion_updated, original_source, url}

    published_at 为 datetime 或 None（None 表示本地无时间线索，调用方保留原值）。
    """
    parts = rel_path.split("/")
    # archive/<dir>/<file> -> parts[1] 是目录；archive/<file> -> 根目录个人文档
    subdir = parts[1] if len(parts) > 2 else None
    filename = parts[-1]
    fm = _frontmatter(text)
    is_notion = any(_header(text, k) for k in NOTION_MARKERS)
    is_personal = (
        subdir is None
        or filename.startswith("_导读")
        or "导读" in filename
        or fm.get("source") == "Apple Notes"
    )

    out: dict[str, Any] = {
        "author": None,
        "author_source": None,
        "published_at": None,
        "published_at_source": None,
        "notion_updated": None,
        "original_source": None,
        "url": None,
    }

    # ---- 作者 ----
    sharer = _header(text, "分享者")
    source = _header(text, "来源")
    byline = BYLINE_RE.search(text[:1500])
    account = ACCOUNT_RE.search(text[:1500])

    if byline:
        out["author"], out["author_source"] = byline.group(1), "wechat_byline"
    elif account:
        name = ACCOUNT_AUTHOR_MAP.get(account.group(1)) or DIR_AUTHOR_MAP.get(subdir or "")
        if name:
            out["author"], out["author_source"] = name, "wechat_account"
    elif sharer:
        out["author"], out["author_source"] = sharer, "notion_sharer"
    elif source and (is_notion or is_personal) and _clean_person_name(source):
        out["author"], out["author_source"] = _clean_person_name(source), "notion_source"
    elif source in NON_AUTHOR_SOURCES or is_notion:
        # 转载剪藏：尝试标题署名（李录：...），只取首个标题行，排除 Notion 头键
        first_heading = next(
            (ln.lstrip("#").strip() for ln in text.splitlines()[:10]
             if ln.strip() and not ln.strip().startswith(("!", ">", "---"))),
            "",
        )
        tb = TITLE_BYLINE_RE.match(first_heading)
        if tb and tb.group(1) not in HEADER_KEYS:
            out["author"], out["author_source"] = tb.group(1), "title_byline"

    if not out["author"] and subdir in DIR_AUTHOR_MAP:
        out["author"], out["author_source"] = DIR_AUTHOR_MAP[subdir], "dir_map"
    if not out["author"] and is_personal:
        out["author"], out["author_source"] = PERSONAL_AUTHOR, "personal"

    # 来源头未充当作者时（BIS/联储/公众号名/数据链接等），存为原文来源备查
    if source and out["author_source"] != "notion_source":
        out["original_source"] = source

    # ---- 发布时间 ----
    for key, src in (("发布时间", "notion_publish"), ("创建时间", "notion_created"), ("整理时间", "body_header")):
        dt = parse_flexible_date(_header(text, key))
        if dt:
            out["published_at"], out["published_at_source"] = dt, src
            break

    if not out["published_at"]:
        for key in ("published_at", "created", "date", "created_at"):
            dt = parse_flexible_date(fm.get(key))
            if dt:
                out["published_at"], out["published_at_source"] = dt, "frontmatter"
                break

    if not out["published_at"] and subdir != "喻以流年":
        m = re.search(r"(20\d{2})(\d{2})(\d{2})", filename) or re.search(r"(20\d{2})-(\d{2})-(\d{2})", filename)
        if m:
            dt = parse_flexible_date(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
            if dt:
                out["published_at"], out["published_at_source"] = dt, "filename"

    # ---- Notion 整理时间（备查，不充当 published_at）----
    out["notion_updated"] = _header(text, "最后更新") or _header(text, "更新时间")

    # ---- 真实源 URL ----
    link = _header(text, "链接")
    if link and link.startswith("http"):
        out["url"] = link
    elif source and source.startswith("http"):
        out["url"] = source

    return out
