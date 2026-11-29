"""MediaWiki 页面 HTML → 本地可截图文档 / 多列拼接。

wiki.gg 对无头浏览器有 Cloudflare 校验，直接打开页面会截到校验页。
这里改为走 MediaWiki ``action=parse`` 拿页面 HTML 与 head，套用站点 CSS，
在本地 Chromium 渲染；长页面按高度切成 1～3 段横向拼接，避免单张图被
QQ 压成一条细线。
"""

from __future__ import annotations

import html as html_lib
import math
import re
from pathlib import Path
from typing import Sequence

from PIL import Image

_SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_HEAD_RE = re.compile(r"<head[^>]*>(.*?)</head>", re.IGNORECASE | re.DOTALL)

_BASE_CSS = """
html, body { margin: 0; padding: 0; background: #0f1115 !important; }
body {
  color: #e8e8e8;
  font-family: "Noto Sans SC", "Source Han Sans SC", "Microsoft YaHei", sans-serif;
  -webkit-font-smoothing: antialiased;
}
#wiki-page {
  width: 2300px;
  max-width: 2300px;
  margin: 0 auto;
  padding: 24px 28px 72px;
  box-sizing: border-box;
}
#wiki-page-head {
  border-bottom: 2px solid #d8b32a;
  margin-bottom: 20px;
  padding-bottom: 10px;
}
#wiki-page-head .brand {
  color: #f2d14b;
  font-size: 12px;
  letter-spacing: 2px;
}
#wiki-page-head h1 {
  color: #f2d14b;
  font-size: 30px;
  line-height: 1.25;
  margin: 8px 0 0;
}
.mw-parser-output { font-size: 15px; line-height: 1.55; }
.mw-parser-output a { color: #9dc8ff; }
.mw-editsection { display: none !important; }
::-webkit-scrollbar { width: 0; height: 0; }
"""


def compose_wiki_html(
    headhtml: str,
    body_html: str,
    *,
    title: str,
    base_url: str,
    content_width: int = 2300,
) -> str:
    """把 MediaWiki ``headhtml`` / ``text`` 组装成本地截图文档。

    headhtml 中的脚本会被剥离（RLCONF 等脚本对静态截图无用，且可能报错）；
    样式表保留，配合 ``<base>`` 从 wiki.gg 正常加载。
    """
    head = headhtml or ""
    match = _HEAD_RE.search(head)
    head_inner = match.group(1) if match else head
    head_inner = _SCRIPT_RE.sub("", head_inner)
    base = str(base_url or "").rstrip("/") + "/"
    safe_title = html_lib.escape(str(title or ""))
    safe_body = body_html or "<p>（页面内容为空）</p>"
    css = _BASE_CSS.replace("width: 1920px;", f"width: {int(content_width)}px;")
    return f"""<!DOCTYPE html>
<html class="client-js" lang="zh" dir="ltr">
<head>
<base href="{html_lib.escape(base)}">
<meta charset="utf-8">
<title>{safe_title}</title>
{head_inner}
<style>{css}</style>
</head>
<body class="skin-vector-2022">
<div id="wiki-page">
<div id="wiki-page-head"><div class="brand">HELLDIVERS WIKI · 中文</div><h1>{safe_title}</h1></div>
{safe_body}
</div>
</body>
</html>"""


def plan_wiki_columns(width: int, height: int, *, max_columns: int = 3) -> int:
    """按页面长宽比决定横向切几列。"""
    width = max(1, int(width))
    height = max(1, int(height))
    ratio = height / width
    if ratio >= 2.8:
        return max(1, min(3, int(max_columns)))
    if ratio >= 1.9:
        return max(1, min(2, int(max_columns)))
    return 1


def _open_column(path: Path) -> Image.Image:
    image = Image.open(path)
    image.load()
    return image.convert("RGB")


def stitch_wiki_columns(
    columns: Sequence[Path],
    output: Path,
    *,
    gap: int = 48,
    background: tuple[int, int, int] = (15, 17, 21),
    max_pixels: int | None = None,
    max_bytes: int | None = None,
) -> Path:
    """把等宽竖向切片横向拼接，返回实际写出的文件路径。"""
    if not columns:
        raise ValueError("没有可拼接的 wiki 截图切片")
    images = [_open_column(path) for path in columns]
    width = max(image.width for image in images)
    height = max(image.height for image in images)
    canvas_width = width * len(images) + gap * (len(images) - 1)
    canvas = Image.new("RGB", (canvas_width, height), background)
    for index, image in enumerate(images):
        canvas.paste(image, (index * (width + gap), 0))
    if max_pixels and canvas.width * canvas.height > max_pixels:
        scale = math.sqrt(max_pixels / float(canvas.width * canvas.height))
        canvas = canvas.resize(
            (max(1, int(canvas.width * scale)), max(1, int(canvas.height * scale))),
            Image.LANCZOS,
        )
    output = Path(output)
    suffix = output.suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
        output = output.with_suffix(".png")
    if output.suffix.lower() == ".png":
        canvas.save(output, format="PNG", optimize=True)
    else:
        canvas.save(output, format="JPEG", quality=90, optimize=True)
    if max_bytes and output.stat().st_size > max_bytes and output.suffix.lower() == ".png":
        jpeg = output.with_suffix(".jpg")
        canvas.save(jpeg, format="JPEG", quality=88, optimize=True)
        output.unlink(missing_ok=True)
        return jpeg
    return output
