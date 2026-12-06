"""网页正文提取与反爬识别辅助函数（供收藏晋升 services/promotion.py 复用）"""

import re

# ============ 常量 ============

_LAZY_ATTRS = ["data-src", "data-original", "data-lazy-src", "data-lazy", "data-echo", "data-url"]
_PLACEHOLDER_PATTERNS = re.compile(
    r"data:image/|placeholder|spacer|blank\.(gif|png)|1x1|loading.*\.(gif|png|svg)", re.I
)

_BLOCKED_PAGE_PATTERNS = [
    # Cloudflare
    (re.compile(r"cf-browser-verification|cf-challenge|checking your browser", re.I), "cloudflare_challenge"),
    (re.compile(r"ray\s*id|cloudflare", re.I), "cloudflare_block"),
    # HTTP 错误页
    (re.compile(r"403\s*forbidden|access\s*denied|you don'?t have permission", re.I), "403_forbidden"),
    (re.compile(r"401\s*unauthorized", re.I), "401_unauthorized"),
    # 验证码 / 人机验证
    (re.compile(r"captcha|recaptcha|hcaptcha|verify you are human|are you a robot", re.I), "captcha"),
    # 付费墙
    (re.compile(r"subscribe to (read|continue|access)|paywall|premium content|sign in to read", re.I), "paywall"),
    # 通用拦截
    (re.compile(r"please enable (javascript|cookies)|browser.*not supported", re.I), "browser_requirement"),
]


# ============ 辅助函数 ============

def _parse_srcset_best(srcset: str) -> str | None:
    """从 srcset 中提取最大分辨率的 URL"""
    best_url, best_w = None, 0
    for part in srcset.split(","):
        part = part.strip()
        tokens = part.split()
        if len(tokens) >= 2:
            url = tokens[0]
            descriptor = tokens[-1]
            try:
                w = int(descriptor.rstrip("wx"))
                if w > best_w:
                    best_url, best_w = url, w
            except ValueError:
                pass
        elif len(tokens) == 1 and tokens[0].startswith("http"):
            best_url = tokens[0]
    return best_url


def _fix_lazy_images(html: str) -> str:
    """在正文提取前，将懒加载图片的真实 URL 写入 src"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")

    for img in soup.find_all("img"):
        src = img.get("src", "")
        is_placeholder = not src or _PLACEHOLDER_PATTERNS.search(src)

        if is_placeholder:
            for attr in _LAZY_ATTRS:
                val = img.get(attr, "")
                if val and val.startswith("http"):
                    img["src"] = val
                    break

            if not img.get("src") or _PLACEHOLDER_PATTERNS.search(img.get("src", "")):
                srcset = img.get("srcset", "")
                if srcset:
                    best = _parse_srcset_best(srcset)
                    if best:
                        img["src"] = best

    for noscript in soup.find_all("noscript"):
        noscript_img = noscript.find("img")
        if noscript_img and noscript_img.get("src"):
            prev = noscript.find_previous_sibling("img")
            if prev:
                prev["src"] = noscript_img["src"]
                noscript.decompose()

    return str(soup)


def _extract_with_trafilatura(html: str, url: str | None = None) -> str | None:
    """用 trafilatura 提取正文，输出 Markdown"""
    import trafilatura

    html = _fix_lazy_images(html)

    result = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_images=True,
        include_links=True,
        include_tables=True,
        include_comments=False,
        include_formatting=True,
        favor_precision=True,
    )
    return result


def _detect_anti_scraping(html: str, plain_text: str) -> str | None:
    """检测反爬/拦截页面，返回原因字符串或 None（正常）"""
    if len(plain_text.strip()) < 50:
        return "content_too_short"

    for pattern, reason in _BLOCKED_PAGE_PATTERNS:
        if pattern.search(html) or pattern.search(plain_text):
            return reason

    return None
