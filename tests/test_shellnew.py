"""shellnew.create_item の回帰テスト（既存ファイルを上書きしないこと）。

すべて tmp_path 配下の合成フィクスチャのみを使う。実ユーザーのフォルダには触れない。
"""
from __future__ import annotations

import os
from pathlib import Path

from app import shellnew


def test_create_item_never_overwrites_existing_file(tmp_path: Path):
    """全方式・複合拡張子・壊れたリンクのいずれでも既存の内容・対象は不変で、
    作成されるのは別名（(2) 付き）であり、戻り値はその実パスである。"""
    template = tmp_path / "tpl_source.docx"
    template.write_bytes(b"TEMPLATE")

    # --- 1. 全方式（null / data / file）で既存ファイルは不変 -------------
    methods = [
        {"ext": ".txt", "label": "テキスト ドキュメント", "method": "null",
         "data": None, "template": None},
        {"ext": ".bin", "label": "バイナリ", "method": "data",
         "data": b"NEW-DATA", "template": None},
        {"ext": ".docx", "label": "Word 文書", "method": "file",
         "data": None, "template": str(template)},
    ]
    for item in methods:
        base = f"新しい {item['label']}"
        existing = tmp_path / f"{base}{item['ext']}"
        existing.write_bytes(b"ORIGINAL-CONTENT")

        created = shellnew.create_item(item, str(tmp_path), base)

        assert existing.read_bytes() == b"ORIGINAL-CONTENT", item["method"]
        assert created == tmp_path / f"{base} (2){item['ext']}", item["method"]
        assert created.is_file()
        assert created.name != existing.name

    # 作成内容も方式どおりであること（上書き防止と同時に中身の正しさも確認）。
    assert (tmp_path / "新しい バイナリ (2).bin").read_bytes() == b"NEW-DATA"
    assert (tmp_path / "新しい Word 文書 (2).docx").read_bytes() == b"TEMPLATE"
    assert (tmp_path / "新しい テキスト ドキュメント (2).txt").read_bytes() == b""

    # --- 2. 複合拡張子: チェック名＝作成名＝戻り値（二重拡張子にならない） ----
    compound = {"ext": ".tar.gz", "label": "アーカイブ", "method": "null",
                "data": None, "template": None}
    compound_base = "新しい アーカイブ"
    (tmp_path / f"{compound_base}.tar.gz").write_bytes(b"KEEP")

    created = shellnew.create_item(compound, str(tmp_path), compound_base)

    assert created.name == "新しい アーカイブ (2).tar.gz"
    assert not (tmp_path / "新しい アーカイブ.tar.tar.gz").exists()
    assert (tmp_path / "新しい アーカイブ.tar.gz").read_bytes() == b"KEEP"

    # --- 3. 同名の壊れたシンボリックリンクはリンク先を書き換えない --------
    victim = tmp_path / "victim_target.txt"  # 存在しない（壊れたリンクの先）
    dangling = tmp_path / "新しい リンク.txt"
    try:
        os.symlink(victim, dangling)
    except (OSError, NotImplementedError):
        return  # シンボリックリンク不可の環境ではここまで（他は検証済み）

    null_item = {"ext": ".txt", "label": "リンク", "method": "null",
                 "data": None, "template": None}
    created = shellnew.create_item(null_item, str(tmp_path), "新しい リンク")

    assert created.name == "新しい リンク (2).txt"
    assert not victim.exists(), "壊れたリンクの先に書き込まれてはならない"
    assert os.path.islink(dangling)
