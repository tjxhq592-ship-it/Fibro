"""検索パネル: QThread ワーカー + 結果ストリーミング + キャンセル。

結果は1件ずつ Signal で受け取り逐次表示。クリックで該当フォルダへジャンプ。
"""
from __future__ import annotations

import atexit
import enum
import threading
from pathlib import Path

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from app.engine.index_engine import SearchIndex
from app.engine.search_engine import (
    SearchHit, SearchMode, SearchOptions, SearchStats, is_wildcard, search,
)
from app.gui.icons import material_pixmap
from app.i18n import _
from app.paths import INDEX_DB

INDEX_MAX_AGE_SEC = 10 * 60  # これより古いインデックスは自動再構築
MAX_RESULTS = 5000           # 一覧に積む上限（超過分は件数だけ数えて通知）
_LOCK_ICON_PX = 14           # ルート表示行の錠アイコン（本文フォントに合わせた小サイズ）

_KIND_ICON = {
    SearchMode.FILENAME: "📁",
    SearchMode.TEXT: "📄",
    SearchMode.EXCEL: "📊",
    SearchMode.DOCUMENT: "📑",
}

# 「ファイルの内容」チェックボックス1つで有効になる内容検索モード一式
_CONTENT_MODES = {SearchMode.TEXT, SearchMode.EXCEL, SearchMode.DOCUMENT}


class SearchState(enum.Enum):
    """検索パネルの状態。UI の有効/無効・表示切替は _set_state() に集約する。"""

    IDLE = "idle"            # 初期状態・リセット直後（ルートはタブに追従）
    SEARCHING = "searching"  # worker 実行中（ルート固定・進行バー表示）
    RESULTS = "results"      # 完了/キャンセル後の結果表示中（ルート固定）


class SearchWorker(QThread):
    hit = Signal(object)        # SearchHit（後方互換のため残す、現在未使用）
    hits_batch = Signal(list)   # 500件まとめて送信（大量ヒット対策）
    status = Signal(str)        # 進捗メッセージ
    finished_ok = Signal(object)  # SearchStats（理由別スキップ内訳を含む）

    def __init__(self, root: str, options: SearchOptions,
                 use_index: bool = False, parent=None) -> None:
        super().__init__(parent)
        self._root = root
        self._options = options
        self._use_index = use_index
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        if self._use_index:
            self._run_indexed()
        else:
            self._run_scan()

    def _run_scan(self) -> None:
        stats = SearchStats()
        buf = []
        for h in search(self._root, self._options,
                        cancel=self._cancel, stats=stats):
            if self._cancel.is_set():
                break
            buf.append(h)
            if len(buf) >= 500:
                self.hits_batch.emit(buf)
                buf = []
        if buf:
            self.hits_batch.emit(buf)
        self.finished_ok.emit(stats)

    def _run_indexed(self) -> None:
        """FTS5 インデックスでファイル名検索（必要なら構築してから照会）。"""
        import time
        index = SearchIndex(INDEX_DB)
        try:
            built_at = index.indexed_at(self._root)
            count = -1
            if built_at is None:
                self.status.emit(_("search_building"))
                count = index.build(self._root, cancel=self._cancel)
                if count < 0:  # キャンセル
                    self.finished_ok.emit(SearchStats())
                    return
            elif time.time() - built_at > INDEX_MAX_AGE_SEC:
                # 期限切れは全再構築せず差分更新（書込量を抑える）
                self.status.emit(_("search_updating"))
                count = index.update(self._root, cancel=self._cancel)
                if count < 0:  # キャンセル
                    self.finished_ok.emit(SearchStats())
                    return
            buf = []
            for path in index.query(self._root, self._options.keyword):
                if self._cancel.is_set():
                    break
                buf.append(SearchHit(path, SearchMode.FILENAME))
                if len(buf) >= 500:
                    self.hits_batch.emit(buf)
                    buf = []
            if buf:
                self.hits_batch.emit(buf)
            self.finished_ok.emit(SearchStats(scanned=max(count, 0)))
        finally:
            index.close()


# A panel may be destroyed while a cancelled filesystem scan is still unwinding.
# Keep detached QThreads alive independently of that panel until their completion
# callback can reap them. The exit hook covers processes that leave before the
# GUI event loop has dispatched the queued ``finished`` callback.
_RETIRED_SEARCH_WORKERS: set[SearchWorker] = set()


def _wait_for_retired_search_workers() -> None:
    for worker in tuple(_RETIRED_SEARCH_WORKERS):
        if worker.isRunning():
            worker.wait()


atexit.register(_wait_for_retired_search_workers)


class SearchPanel(QWidget):
    """検索UI。file_selected(path) でメインウィンドウにファイル選択を依頼。"""

    file_selected = Signal(str)  # ファイルを選択（親フォルダへ navigate して select）
    # リセットで IDLE に戻った直後、現在のアクティブタブのディレクトリで
    # set_root() し直してもらうための依頼（main_window が接続）
    root_refresh_requested = Signal()
    workers_idle = Signal()

    def __init__(self, parent=None, settings=None) -> None:
        super().__init__(parent)
        self._worker: SearchWorker | None = None
        self._generation = 0
        self._queued_search = None
        self._state = SearchState.IDLE
        self._pinned_root: str | None = None  # 検索開始時に固定したルート
        self._cancelling = False  # キャンセル押下〜worker 停止確定までの間
        # キャンセル後も実行中の QThread を保持し、終了シグナル後に回収する。
        self._retired: list[SearchWorker] = []
        self._root = str(Path.home())
        # settings は ThemeManager 互換オブジェクト（get/set）。
        # 共有することで settings.json の単一ライターを保証する。
        self._settings = settings
        self._pending: list[QListWidgetItem] = []
        self._total_hits = 0
        self._capped = False
        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(100)  # 100ms ごと = 最大10回/秒
        self._flush_timer.timeout.connect(self._flush_hits)
        self._build_ui()
        self._set_state(SearchState.IDLE)
        self._load_options()  # 保存されたオプションを復元（signal 接続前）
        # 復元後に signal 接続 → 以降のユーザー変更だけが保存される
        for check in (self.recursive_check, self.index_check):
            check.stateChanged.connect(self.save_options)
        # インクリメンタル検索（ファイル名モードのみ、デバウンス400ms）
        self._debounce = QTimer(self, singleShot=True, interval=400)
        self._debounce.timeout.connect(self._incremental_search)
        self.keyword_edit.textChanged.connect(self._schedule_incremental)

    def set_root(self, path: str) -> None:
        # SEARCHING/RESULTS 中はルート固定。ナビゲーション自体は妨げず、
        # 追従だけを無視する（リセットで解除）
        if self._state is not SearchState.IDLE:
            return
        self._root = path
        self._update_root_label()

    # ---- 状態機械 ----
    def _set_state(self, state: SearchState) -> None:
        """全状態遷移の唯一の入口。UI の有効/無効・表示切替をここに集約する。"""
        self._state = state
        searching = state is SearchState.SEARCHING
        self.search_btn.setEnabled(not searching)
        self.cancel_btn.setEnabled(searching and not self._cancelling)
        self.reset_btn.setEnabled(state is SearchState.RESULTS)
        if searching:
            self.progress_bar.setRange(0, 0)  # インジターミネート開始
            self.progress_bar.show()
        else:
            # 確定レンジに戻してスタイルアニメーションを止めてから隠す
            self.progress_bar.hide()
            self.progress_bar.setRange(0, 1)
            self.progress_bar.reset()
        self._update_root_label()

    def _update_root_label(self) -> None:
        locked = self._state is not SearchState.IDLE
        self.root_lock_icon.setVisible(locked)
        if not locked:
            self.root_label.setText(_("search_root").format(path=self._root))
            self.root_label.setToolTip("")
            self.root_lock_icon.setToolTip("")
        else:
            path = self._pinned_root or self._root
            self.root_label.setText(
                _("search_root_locked").format(path=path))
            self.root_label.setToolTip(_("search_root_locked_tip"))
            self.root_lock_icon.setToolTip(_("search_root_locked_tip"))

    def refresh_icons(self) -> None:
        """テーマ変更後、テーマ色で錠アイコンを描き直す（main_window から呼ぶ）。"""
        self.root_lock_icon.setPixmap(material_pixmap("lock", _LOCK_ICON_PX))

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)

        # ルート表示行: ロック中だけ左端に錠アイコン（Material Symbols "lock"）。
        # 折り返し時に1行目の脇へ来るよう上寄せで並べる。
        root_row = QHBoxLayout()
        root_row.setSpacing(4)
        self.root_lock_icon = QLabel()
        self.root_lock_icon.setPixmap(material_pixmap("lock", _LOCK_ICON_PX))
        self.root_lock_icon.hide()
        root_row.addWidget(self.root_lock_icon, 0, Qt.AlignmentFlag.AlignTop)
        self.root_label = QLabel(_("search_root").format(path=self._root))
        self.root_label.setWordWrap(True)
        root_row.addWidget(self.root_label, 1)
        layout.addLayout(root_row)

        row = QHBoxLayout()
        self.keyword_edit = QLineEdit()
        self.keyword_edit.setPlaceholderText(_("search_keyword_ph"))
        self.keyword_edit.returnPressed.connect(self.start_search)
        self.search_btn = QPushButton(_("search_btn"))
        self.cancel_btn = QPushButton(_("search_cancel_btn"))
        self.reset_btn = QPushButton(_("search_reset_btn"))
        self.search_btn.clicked.connect(self.start_search)
        self.cancel_btn.clicked.connect(self._on_cancel_clicked)
        self.reset_btn.clicked.connect(self.reset_results)
        row.addWidget(self.keyword_edit, stretch=1)
        row.addWidget(self.search_btn)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.reset_btn)
        layout.addLayout(row)

        # 検索入力欄の直下: SEARCHING 中のみ流れるインジターミネートバー。
        # 非表示中もレイアウト高さを保持し、状態遷移で行がガタつかないようにする
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("searchProgress")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(3)
        policy = self.progress_bar.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.progress_bar.setSizePolicy(policy)
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)

        modes = QHBoxLayout()
        self.mode_filename = QCheckBox(_("search_filename"))
        self.mode_filename.setChecked(True)
        # テキスト/Excel/Word/PowerPoint/PDF の内容検索をまとめて有効化
        self.mode_content = QCheckBox(_("search_content"))
        self.mode_content.setToolTip(_("search_content_tip"))
        self.case_check = QCheckBox(_("search_case"))
        for w in (self.mode_filename, self.mode_content, self.case_check):
            modes.addWidget(w)
        modes.addStretch()
        layout.addLayout(modes)

        opts_row = QHBoxLayout()
        self.recursive_check = QCheckBox(_("search_recursive"))
        self.index_check = QCheckBox(_("search_index"))
        self.index_check.setToolTip(_("search_index_tip"))
        # キーワードに * や ? があれば自動でワイルドカード照合（設定不要）。
        self.keyword_edit.setToolTip(_("search_partial_tip"))
        # デフォルト値。signal 接続は _load_options() の後（__init__）で行う。
        self.recursive_check.setChecked(True)
        opts_row.addWidget(self.recursive_check)
        opts_row.addWidget(self.index_check)
        opts_row.addStretch()
        layout.addLayout(opts_row)

        self.results = QListWidget()
        self.results.itemActivated.connect(self._on_item_activated)
        self.results.itemClicked.connect(self._on_item_activated)
        layout.addWidget(self.results, stretch=1)

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)

    # ---- 検索制御 ----
    def _schedule_incremental(self) -> None:
        # 内容検索（テキスト/Excel/文書）は重いので入力追従しない
        if self.mode_content.isChecked():
            return
        self._debounce.start()

    def _incremental_search(self) -> None:
        if self.keyword_edit.text().strip():
            self.start_search()
        else:
            # 空文字はリセット相当（結果クリア + ルート固定解除 + IDLE）
            self.reset_results()

    def current_options(self) -> SearchOptions:
        modes: set[SearchMode] = set()
        if self.mode_filename.isChecked():
            modes.add(SearchMode.FILENAME)
        if self.mode_content.isChecked():
            modes |= _CONTENT_MODES
        return SearchOptions(
            keyword=self.keyword_edit.text().strip(),
            modes=modes or {SearchMode.FILENAME},
            case_sensitive=self.case_check.isChecked(),
            recursive=self.recursive_check.isChecked(),
        )

    def start_search(self) -> None:
        options = self.current_options()
        if not options.keyword:
            return
        self._generation += 1
        generation = self._generation
        self.cancel_search(invalidate=False)
        self._cancelling = False
        if self._pinned_root is None:
            # IDLE からの新規検索はここでルートを固定する。RESULTS からの
            # 再検索は固定済みルートを使い続ける（リセットまで対象不変）
            self._pinned_root = self._root
        self.results.clear()
        self._set_state(SearchState.SEARCHING)
        self.status_label.setText(_("search_running"))

        # インデックスは「ファイル名のみ・通常一致（ワイルドカード無し）・再帰」
        # のときだけ有効
        use_index = (self.index_check.isChecked()
                     and options.modes == {SearchMode.FILENAME}
                     and not is_wildcard(options.keyword)
                     and not options.case_sensitive
                     and options.recursive)
        self._pending.clear()
        self._total_hits = 0
        self._capped = False
        self._flush_timer.start()
        request = (self._pinned_root, options, use_index, generation)
        if self._retired:
            # 旧走査が終わるまで最新の要求だけ保持し、同じルートの走査を
            # 多重起動しない。
            self._queued_search = request
        else:
            self._launch_search(request)

    def _launch_search(self, request) -> None:
        root, options, use_index, generation = request
        if generation != self._generation:
            return
        worker = SearchWorker(root, options, use_index, self)
        self._worker = worker
        worker.hits_batch.connect(
            lambda hits, g=generation: self._on_worker_hits(g, hits))
        worker.status.connect(
            lambda message, g=generation: self._on_worker_status(g, message))
        worker.finished_ok.connect(
            lambda stats, g=generation: self._on_worker_finished(g, stats))
        worker.finished.connect(lambda w=worker: self._reap(w))
        worker.start()

    def _on_worker_hits(self, generation: int, hits: list) -> None:
        if generation == self._generation:
            self._on_hits_batch(hits)

    def _on_worker_status(self, generation: int, message: str) -> None:
        if generation == self._generation:
            self.status_label.setText(message)

    def _on_worker_finished(self, generation: int, stats: SearchStats) -> None:
        if generation == self._generation:
            self._on_finished(stats)

    def _on_cancel_clicked(self) -> None:
        """キャンセルボタン: cancel フラグだけ立てて即 UI 応答する。

        合流待ちをしないため GUI はブロックしない。worker は次のチェック
        ポイントで停止して finished_ok を出すので、停止確定は
        _on_finished() 側で検知して RESULTS へ遷移する。
        """
        if self._state is not SearchState.SEARCHING or self._worker is None:
            return
        self._cancelling = True
        self._set_state(SearchState.SEARCHING)  # cancel_btn 無効化（多重押下防止）
        self.status_label.setText(_("search_cancelling"))
        self._worker.cancel()

    def reset_results(self) -> None:
        """リセット: 結果・カウンタをクリアしルート固定を解除して IDLE へ。

        キーワード入力欄は保持する（絞り込みやり直しのため）。ボタンは
        RESULTS でのみ有効だが、パネル閉鎖時の暗黙リセット（main_window の
        Ctrl+F トグル/ドック✕）とインクリメンタルの空文字経路からは
        他状態でも呼ばれる。
        """
        if self._worker is not None:
            self.cancel_search()  # SEARCHING 中は合流してから片付ける
        self._cancelling = False
        self._flush_timer.stop()
        self._pending.clear()
        self.results.clear()
        self._total_hits = 0
        self._capped = False
        self.status_label.setText("")
        self._pinned_root = None
        self._set_state(SearchState.IDLE)
        # IDLE 復帰後にルート追従を即時回復してもらう（main_window 接続時）
        self.root_refresh_requested.emit()

    def cancel_search(self, invalidate: bool = True) -> None:
        if invalidate:
            self._generation += 1
            self._queued_search = None
        self._flush_timer.stop()
        self._pending.clear()
        worker, self._worker = self._worker, None
        if worker is None:
            return
        worker.cancel()
        if worker.isFinished():
            worker.deleteLater()
            if not self._retired:
                self.workers_idle.emit()
        else:
            worker.setParent(None)
            self._retired.append(worker)
            _RETIRED_SEARCH_WORKERS.add(worker)
            # launch 時点で finished 回収を接続済み。finished と cancel が
            # 競合した場合も、イベントループ復帰後に _reap が実行される。
            if worker.isFinished():
                self._reap(worker)

    def _reap(self, worker: SearchWorker) -> None:
        if worker not in self._retired and self._worker is not worker:
            return
        if worker in self._retired:
            self._retired.remove(worker)
        _RETIRED_SEARCH_WORKERS.discard(worker)
        if self._worker is worker:
            self._worker = None
        if worker.isFinished():
            worker.deleteLater()
        if not self._retired and self._queued_search is not None:
            request, self._queued_search = self._queued_search, None
            self._launch_search(request)
        elif self._worker is None and not self._retired:
            self.workers_idle.emit()

    @property
    def has_workers(self) -> bool:
        return self._worker is not None or bool(self._retired)

    # ---- 結果 ----
    def _on_hits_batch(self, hits: list) -> None:
        self._total_hits += len(hits)
        room = MAX_RESULTS - (self.results.count() + len(self._pending))
        if room <= 0:
            self._capped = True
            if self._worker is not None:
                self._worker.cancel()
            return
        for hit in hits[:room]:
            rel = hit.path
            try:
                # 相対表示の基準も固定ルート。走行中に IDLE へ戻る経路は
                # 無いが、フォールバックとして現在ルートを使う
                base = self._pinned_root or self._root
                rel = str(Path(hit.path).relative_to(base))
            except ValueError:
                pass
            text = f"{_KIND_ICON[hit.kind]} {rel}"
            if hit.detail:
                text += f"  —  {hit.detail}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, hit.path)
            item.setToolTip(hit.path)
            self._pending.append(item)
        if len(hits) > room:
            self._capped = True
        if self._capped and self._worker is not None:
            self._worker.cancel()

    def _flush_hits(self) -> None:
        if not self._pending:
            return
        batch = self._pending
        self._pending = []
        self.results.setUpdatesEnabled(False)
        for item in batch:
            self.results.addItem(item)
        self.results.setUpdatesEnabled(True)
        if self._cancelling:
            return  # 「キャンセルしています…」表示を維持（積み増しは継続）
        if self._capped:
            self.status_label.setText(
                _("search_cap_running").format(max=MAX_RESULTS))
        else:
            self.status_label.setText(
                _("search_running_n").format(n=self.results.count()))

    @staticmethod
    def _skip_detail(stats: SearchStats) -> str:
        """スキップ内訳の文字列（0 件の理由は省略）。"""
        parts = []
        if stats.skipped_size:
            parts.append(_("search_skip_size").format(n=stats.skipped_size))
        if stats.skipped_read_error:
            parts.append(_("search_skip_read").format(
                n=stats.skipped_read_error))
        if stats.skipped_binary:
            parts.append(_("search_skip_binary").format(
                n=stats.skipped_binary))
        return _("search_skip_sep").join(parts)

    def _on_finished(self, stats: SearchStats) -> None:
        self._flush_hits()
        self._flush_timer.stop()
        cancelled = self._cancelling
        self._cancelling = False
        self._set_state(SearchState.RESULTS)  # 0件・キャンセルでも RESULTS
        if cancelled:
            self.status_label.setText(
                _("search_cancelled_n").format(n=self.results.count()))
            return
        scanned = stats.scanned
        skipped = stats.skipped
        if self._capped:
            if skipped:
                text = _("search_cap_done_skip").format(
                    total=self._total_hits, max=MAX_RESULTS,
                    scanned=scanned, skipped=skipped,
                    detail=self._skip_detail(stats))
            else:
                text = _("search_cap_done").format(
                    total=self._total_hits, max=MAX_RESULTS, scanned=scanned)
        elif skipped:
            text = _("search_done_skip").format(
                n=self.results.count(), scanned=scanned, skipped=skipped,
                detail=self._skip_detail(stats))
        else:
            text = _("search_done_n").format(
                n=self.results.count(), scanned=scanned)
        self.status_label.setText(text)

    def _on_item_activated(self, item: QListWidgetItem) -> None:
        """検索結果クリック時、ファイルを選択（親フォルダへ navigate して select）。"""
        path = item.data(Qt.ItemDataRole.UserRole)
        if path:
            self.file_selected.emit(path)

    def _load_options(self) -> None:
        """共有 settings から検索オプションを復元。"""
        if self._settings is None:
            return
        search_opts = self._settings.get("search_options", {}) or {}
        self.recursive_check.setChecked(search_opts.get("recursive", True))
        self.index_check.setChecked(search_opts.get("use_index", False))

    def save_options(self) -> None:
        """検索オプションを共有 settings に保存（単一ライター）。"""
        if self._settings is None:
            return
        self._settings.set("search_options", {
            "recursive": self.recursive_check.isChecked(),
            "use_index": self.index_check.isChecked(),
        })

    def closeEvent(self, event) -> None:  # noqa: N802 — Qt API
        self.cancel_search()
        super().closeEvent(event)
