"""zip 直読みした Office 系 XML からテキストを取り出す共通ヘルパー。

excel_reader のプレフィルタ（F1）と office_reader（Word/PowerPoint 本文検索）
で共用する。タグ除去 → UTF-8 デコード → XML エンティティ/NCR の unescape
という手順・挙動を 1 箇所に固定するためのモジュール。
"""
from __future__ import annotations

import html
import re
import threading
import zipfile

from app.engine.errors import ContentReadError

_TAG_RE = re.compile(rb"<[^>]+>")
MAX_XML_MEMBER_BYTES = 16 * 1024 * 1024
MAX_XML_FILE_BYTES = 32 * 1024 * 1024


class ZipXmlBudget:
    """ZIP 内 XML の展開サイズをファイル単位で制限する。"""

    def __init__(self, limit: int = MAX_XML_FILE_BYTES) -> None:
        self.remaining = limit


def read_zip_xml(zf: zipfile.ZipFile, name: str,
                 cancel: threading.Event | None = None,
                 budget: ZipXmlBudget | None = None) -> bytes | None:
    """上限付き・キャンセル可能な XML メンバー読み込み。キャンセル時は None。"""
    budget = budget or ZipXmlBudget()
    info = zf.getinfo(name)
    if info.file_size > min(MAX_XML_MEMBER_BYTES, budget.remaining):
        raise ContentReadError(f"Office XML exceeds safety limit: {name}")
    data = bytearray()
    with zf.open(info) as stream:
        while True:
            if cancel is not None and cancel.is_set():
                return None
            chunk = stream.read(min(1024 * 1024, budget.remaining + 1))
            if not chunk:
                break
            if len(chunk) > budget.remaining:
                raise ContentReadError(f"Office XML exceeds safety limit: {name}")
            data.extend(chunk)
            budget.remaining -= len(chunk)
    return bytes(data)


def xml_to_text(data: bytes, paragraph_tag: bytes | None = None) -> str:
    """XML バイト列からタグを除去し、unescape 済みテキストを返す。

    paragraph_tag（例: b"</w:p>"）を渡すと、その閉じタグを改行に置換して
    からタグ除去する。段落/スライド内テキストの境界を改行として保存し、
    呼び出し側が行単位で位置番号を数えられるようにするため。
    """
    if paragraph_tag is not None:
        data = data.replace(paragraph_tag, b"\n")
    text = _TAG_RE.sub(b"", data).decode("utf-8", errors="replace")
    if "&" in text:
        # エンティティ/NCR はどちらも必ず & を含む。
        # 含まないテキストは unescape 不要（高速パス）。
        text = html.unescape(text)
    return text
