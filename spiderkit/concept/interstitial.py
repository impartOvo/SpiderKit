"""识别留存样本所示的 HTML 访问确认页。"""
from __future__ import annotations

import re

from lxml import etree, html


_INSTRUCTION = "click the button below to continue shopping"
_HINT = re.compile(rb"continue\s+shopping", re.IGNORECASE)


def softwall_response(status: int, content_type: str, body: bytes) -> bool:
    media = (content_type or "").partition(";")[0].strip().lower()
    if status != 200 or media not in ("", "text/html", "application/xhtml+xml"):
        return False
    if len(body) >= 20_000 or not _HINT.search(body):
        return False
    try:
        document = html.fromstring(body)
    except (etree.ParserError, ValueError):
        return False
    notice = " ".join(" ".join(document.xpath(
        "//body//text()[not(ancestor::script or ancestor::style)]"
    )).split()).casefold()
    if _INSTRUCTION not in notice:
        return False
    for control in document.xpath("//form//button[@type='submit' or not(@type)] | //form//input[@type='submit']"):
        label = control.get("value") if control.tag == "input" else control.text_content()
        if " ".join((label or "").split()).casefold() == "continue shopping":
            return True
    return False
