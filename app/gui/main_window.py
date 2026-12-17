"""メインウィンドウ: QFileSystemModel ベースの3ペイン構成。

左=フォルダツリー(QTreeView)、中央=ファイル一覧(QTableView)、右=詳細。
上部にパンくず+パス直接入力。下部にステータス+主要操作。
"""
from __future__ import annotations

import os
import stat as stat_module
import sys
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import (
    QDir, QFileInfo, QItemSelectionModel, QModelIndex, Qt,
    QThread, QThreadPool, QTimer, Signal,
)
from PySide6.QtGui import QAction, QActionGroup, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QDockWidget, QFileIconProvider,
    QFileSystemModel, QFormLayout, QFrame, QGridLayout, QHBoxLayout,
    QInputDialog, QLabel,
    QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressBar, QSizePolicy,
    QSplitter, QStackedLayout, QStackedWidget, QStatusBar, QStyle, QTabBar,
    QToolButton, QTreeView, QVBoxLayout, QWidget,
)

from app.engine.file_ops import FileOps
from app.engine.rename_history import RenameExecutor
from app.i18n import _
from app.gui.async_icons import shared_icon_provider
from app.gui.dnd_views import FolderTreeView
from app.gui.file_pane import FilePane
from app.gui.favorites_sidebar import FavoritesSidebar
from app.gui.icons import material_icon
from app.gui.jobs import JobTracker, StoppableJob
from app.gui.places_sidebar import PlacesSidebar
from app.gui.recent_sidebar import RecentSidebar
from app.gui.theme import THEME_META, THEME_ORDER, ThemeManager
from app.models.favorite import FavoriteStore
from app.models.project import ProjectManager
from app.models.project_settings import ProjectSettingsStore
from app.models.recent import RecentStore
from app.models.rename_presets import RenamePresetStore

from app.paths import CONFIG_DIR


# ショートカット一覧（カテゴリキー → [(キー, 機能名キー)]）。
# _build_actions と eventFilter（Ctrl+Tab / Space）に対応。一覧ポップアップの表示元。
# 文字列は i18n キーで保持し、表示時に _() で解決する（モジュール読込は言語適用前のため）。
SHORTCUTS: list[tuple[str, list[tuple[str, str]]]] = [
    ("sc_cat_file", [
        ("Ctrl+C", "sc_copy"),
        ("Ctrl+X", "sc_cut"),
        ("Ctrl+V", "sc_paste"),
        ("Ctrl+Shift+C", "sc_copy_path"),
        ("Delete", "sc_trash"),
        ("Shift+Delete", "sc_delete"),
        ("F2", "sc_rename"),
        ("Ctrl+H", "sc_batch_rename"),
        ("Ctrl+Shift+N", "sc_new_folder"),
        ("Ctrl+Z", "sc_undo"),
    ]),
    ("sc_cat_nav", [
        ("Alt+↑", "sc_up"),
        ("Alt+←", "sc_back"),
        ("Alt+→", "sc_forward"),
        ("F4", "sc_path_input"),
        ("F5", "sc_refresh"),
    ]),
    ("sc_cat_search", [
        ("Ctrl+F", "sc_search"),
        ("F3", "sc_filter"),
        ("Ctrl+A", "sc_select_all"),
    ]),
    ("sc_cat_view", [
        ("Ctrl+T", "sc_new_tab"),
        ("Ctrl+W", "sc_close_tab"),
        ("Ctrl+Tab / Ctrl+Shift+Tab", "sc_switch_tab"),
        ("Alt+1〜5", "sc_switch_project"),
        ("F9", "sc_dual_pane"),
        ("F6", "sc_switch_pane"),
        ("Ctrl+Shift+T", "sc_toggle_view"),
        ("Space", "sc_quick_preview"),
    ]),
]


def _human_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:,.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:,.1f} TB"


_DRIVE_REMOTE = 4  # Win32 DRIVE_REMOTE（ネットワークに割り当てられたドライブ）


@lru_cache(maxsize=64)
def _drive_type(root: str) -> int:
    """ドライブルート（例 "Z:\\\\"）の種別を返す。Windows 以外は 0。

    GetDriveTypeW はドライブレターの割り当て種別を返すだけで、実際の
    ネットワーク接続は行わない（切断中のリモートドライブでもブロックせず
    DRIVE_REMOTE を返す）。種別は実行中ほぼ固定なので lru_cache で保持する。
    実行中にドライブの割り当て/解除が起きうる場面（places 再読込など）では
    呼び出し側で _drive_type.cache_clear() を呼べば安全（必須ではない）。
    """
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        return int(ctypes.windll.kernel32.GetDriveTypeW(root))
    except Exception:
        return 0


def _is_network_path(path: str) -> bool:
    """ネットワークパス（UNC またはリモート割り当てドライブ）かを判定する。

    切断中のネットワークパスへ is_dir/exists を打つと SMB タイムアウトで
    数秒ブロックしうる。この判定はブロックしない（文字列判定＋非ブロッキングな
    GetDriveTypeW のみ）ので、ブロックしうる同期 I/O を避ける分岐に使う。
    - UNC（\\\\server\\share）: 先頭 2 バックスラッシュ／スラッシュで判定
      （Path で正規化済みなら UNC は先頭 2 バックスラッシュ）。
    - リモート割り当てドライブ（例 "Z:\\folder"）: ドライブルートの
      GetDriveType == DRIVE_REMOTE で判定（非 Windows は UNC 判定のみ）。
    """
    if path.startswith("\\\\") or path.startswith("//"):
        return True
    # ドライブレター割り当て（例 "Z:\\folder"）のリモート判定。UNC は上で
    # True を返すのでここには到達しない（splitdrive に UNC を渡さない）。
    drive, _rest = os.path.splitdrive(path)
    if drive and drive.endswith(":"):
        return _drive_type(drive + "\\") == _DRIVE_REMOTE
    return False


class SingleRenameDialog(QDialog):
    """名前と拡張子を別フィールドで編集するリネームダイアログ。

    ファイルは「名前」と「拡張子（先頭の . は除く）」を分けて表示する。
    フォルダや拡張子なしのファイルは拡張子欄を空のまま使える。
    起動時は名前欄に拡張子を除いた部分を選択した状態でフォーカスする。
    """

    def __init__(self, old_name: str, is_dir: bool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(_("rename_title"))
        stem, ext = self._split(old_name, is_dir)

        self.name_edit = QLineEdit(stem)
        self.ext_edit = QLineEdit(ext)

        form = QFormLayout()
        form.addRow(_("rename_name_label"), self.name_edit)
        # フォルダは拡張子の概念がないため欄を出さない
        if not is_dir:
            form.addRow(_("rename_ext_label"), self.ext_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

        # 長いファイル名でも見やすいよう、既定の約2倍の幅を確保。
        self.setMinimumWidth(560)

        self.name_edit.setFocus()
        self.name_edit.selectAll()

    @staticmethod
    def _split(name: str, is_dir: bool) -> tuple[str, str]:
        """name を (ステム, 拡張子) に分割。先頭ドットのみ等は拡張子扱いしない。"""
        if is_dir:
            return name, ""
        dot = name.rfind(".")
        if dot <= 0:  # 先頭ドット（.gitignore 等）や拡張子なしは分割しない
            return name, ""
        return name[:dot], name[dot + 1:]

    def new_name(self) -> str:
        """編集後の完全なファイル名を返す。"""
        stem = self.name_edit.text().strip()
        ext = self.ext_edit.text().strip().lstrip(".")
        if ext:
            return f"{stem}.{ext}"
        return stem

    @classmethod
    def get_new_name(cls, old_name: str, is_dir: bool,
                     parent=None) -> tuple[str, bool]:
        """(新しい名前, OK押下か) を返す（QInputDialog.getText 互換の使い勝手）。"""
        dlg = cls(old_name, is_dir, parent)
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        return (dlg.new_name() if ok else ""), ok


class _ClickableWidget(QFrame):
    clicked = Signal()

    def mousePressEvent(self, event) -> None:
        self.clicked.emit()
        super().mousePressEvent(event)


class BreadcrumbBar(QWidget):
    """パンくずバー。クリックで切替、ダブルクリック相当でパス直接入力。"""

    path_selected = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._stack = QStackedLayout(self)

        self._crumb_widget = _ClickableWidget()
        self._crumb_widget.setObjectName("pathBox")
        self._crumb_widget.clicked.connect(self._show_edit)
        self._crumb_layout = QHBoxLayout(self._crumb_widget)
        self._crumb_layout.setContentsMargins(6, 2, 6, 2)
        self._crumb_layout.setSpacing(0)

        self._edit = QLineEdit()
        self._edit.returnPressed.connect(self._commit_edit)
        self._edit.editingFinished.connect(self._show_crumbs)

        self._stack.addWidget(self._crumb_widget)
        self._stack.addWidget(self._edit)
        self._path = ""

    def set_path(self, path: str) -> None:
        self._path = path
        while self._crumb_layout.count():
            item = self._crumb_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        parts = Path(path).parts
        accumulated = ""
        for i, part in enumerate(parts):
            accumulated = part if i == 0 else os.path.join(accumulated, part)
            btn = QToolButton(text=part.rstrip("\\") or part)
            btn.setAutoRaise(True)
            btn.clicked.connect(
                lambda checked=False, p=accumulated: self.path_selected.emit(p))
            self._crumb_layout.addWidget(btn)
            if i < len(parts) - 1:
                self._crumb_layout.addWidget(QLabel("›"))
        self._crumb_layout.addStretch()
        self._stack.setCurrentWidget(self._crumb_widget)

    def _show_edit(self) -> None:
        self._edit.setText(self._path)
        self._stack.setCurrentWidget(self._edit)
        self._edit.setFocus()
        self._edit.selectAll()

    def focus_path_edit(self) -> None:
        """パス直接入力欄にフォーカス（F4 から呼び出し）。"""
        self._show_edit()

    def _show_crumbs(self) -> None:
        self._stack.setCurrentWidget(self._crumb_widget)

    def _commit_edit(self) -> None:
        path = self._edit.text().strip()
        if path and Path(path).is_dir():
            self.path_selected.emit(path)
        self._show_crumbs()


class _SelectionSizeJob(StoppableJob):
    """選択ファイルのサイズ合計をバックグラウンドで計算する。

    OneDrive 等のクラウド/低速パスでは stat() が遅く、GUI スレッドで回すと
    固まるため別スレッドで集計し、結果を emit(gen, total) で返す。
    """

    def __init__(self, paths: list[str], gen: int, emit) -> None:
        super().__init__(emit)
        self._paths = paths
        self._gen = gen

    def _work(self) -> None:
        total = 0
        for p in self._paths:
            if self._stopped:
                return
            try:
                st = os.stat(p)
                if not stat_module.S_ISDIR(st.st_mode):
                    total += st.st_size
            except OSError:
                pass
        self._notify(self._gen, total)


class _OpenFileJob(StoppableJob):
    """ファイルを関連付けアプリで開く（バックグラウンド）。

    os.startfile は通常ノンブロッキングだが、関連付けが壊れている/未導入の
    アプリ（例: VS Code 未インストールなのに .json が VS Code 関連付け）だと
    ShellExecute の解決でブロックし GUI が固まる。別スレッドで実行し、関連付けが
    無ければ「プログラムから開く」へフォールバック、それも失敗なら通知する。
    """

    def __init__(self, path: str, on_fail) -> None:
        super().__init__(on_fail)
        # QFileSystemModel はスラッシュ区切りを返し、UNC（//server/share/…）だと
        # os.startfile が「ファイルが見つからない」になる。バックスラッシュへ正規化。
        self._path = os.path.normpath(path)

    def _work(self) -> None:
        try:
            os.startfile(self._path)  # noqa: S606 — ユーザー操作による「開く」
        except OSError:
            try:
                os.startfile(self._path, "openas")  # 「プログラムから開く」
            except OSError as e:
                self._notify(self._path, str(e))


class _DiskUsageJob(StoppableJob):
    """ドライブ空き容量の取得をバックグラウンドで行う。

    safe_disk_usage 自体にタイムアウトはあるが、future.result() を GUI
    スレッドで待つと切断中のネットワークドライブで最大2秒固まるため、
    待つのもワーカーで行い、結果を emit(gen, usage) で返す。
    """

    def __init__(self, path: str, gen: int, emit) -> None:
        super().__init__(emit)
        self._path = path
        self._gen = gen

    def _work(self) -> None:
        from app.netpath import safe_disk_usage
        self._notify(self._gen, safe_disk_usage(self._path))


class _PathValidateJob(StoppableJob):
    """保存タブのネットワークパスの実在確認をバックグラウンドで行う。

    ネットワークパス（UNC・リモート割り当てドライブ）への is_dir は切断時に
    数秒ブロックしうるため、GUI スレッドではなくここで確認し、結果を
    emit(pane, path, is_valid) で返す。復元タブのフォールバック判定
    （_on_tab_changed）を非同期化するために使う。
    """

    def __init__(self, path: str, pane, emit) -> None:
        super().__init__(emit)
        self._path = path
        self._pane = pane

    def _work(self) -> None:
        try:
            ok = Path(self._path).is_dir()
        except OSError:
            ok = False
        self._notify(self._pane, self._path, ok)


class _NavReachJob(StoppableJob):
    """移動先ネットワークパスの到達性をバックグラウンドで確かめる。

    _PathValidateJob（復元タブ用）と分けてあるのは待ち方が違うため。あちらは
    「起動時に開いていたタブを諦めずに開き直す」のが目的なので上限なしの
    is_dir で待つ。こちらは利用者が今まさに入力した先なので、返らないなら
    2 秒で見切って知らせる（netpath.reachable の既定）。お気に入りの到達性
    表示・空き容量取得と同じ土俵に揃えてある。

    emit(gen, path, reachable) で返す。
    """

    def __init__(self, path: str, gen: int, emit) -> None:
        super().__init__(emit)
        self._path = path
        self._gen = gen

    def _work(self) -> None:
        from app.netpath import reachable
        self._notify(self._gen, self._path, reachable(self._path))


class MainWindow(QMainWindow):
    # 選択サイズ合計の非同期計算結果（gen, 合計バイト）
    _size_computed = Signal(int, int)
    # ファイルを開くのに失敗（path, エラー文）
    _open_failed = Signal(str, str)
    # 空き容量の非同期取得結果（gen, (free, total) | None）
    _disk_usage_ready = Signal(int, object)
    # 復元タブのネットワークパス実在確認の結果（pane, path, is_valid）
    _tab_path_validated = Signal(object, str, bool)
    # 移動先ネットワークパスの到達性確認の結果（gen, path, reachable）
    _nav_reach_checked = Signal(int, str, bool)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(_("app_title"))
        self.resize(1100, 700)
        # 破棄後にワーカーがシグナルを emit しないよう、実行中の分を保持して
        # closeEvent / destroyed でまとめて止める。
        self._jobs = JobTracker(self)
        self._sel_gen = 0            # 選択世代（古い計算結果を破棄）
        self._sel_count = 0          # 直近の選択件数
        self._size_computed.connect(self._apply_selection_size)
        self._open_failed.connect(self._on_open_failed)
        self._disk_gen = 0           # 空き容量表示の世代（古い結果を破棄）
        self._disk_path = ""         # 直近に空き容量を要求したパス
        self._disk_usage_ready.connect(self._apply_disk_usage)
        self._tab_path_validated.connect(self._on_tab_path_validated)
        self._nav_gen = 0            # 移動先到達性チェックの世代
        self._nav_from = ""          # 到達不可だった時の戻り先
        self._nav_reach_checked.connect(self._on_nav_reach_checked)

        self.rename_executor = RenameExecutor()
        self.file_ops = FileOps()
        # プロジェクト範囲のストア（favorite/preset/project_settings）は
        # アクティブプロジェクトのディレクトリから組み立てる。
        self.project_manager = ProjectManager(CONFIG_DIR)
        self._load_project_scoped_stores()
        # 履歴・アプリ全般設定（language/initial_dir 等）はプロジェクト非依存。
        self.recent_store = RecentStore(CONFIG_DIR / "recent.json")
        self.theme_manager = ThemeManager(CONFIG_DIR / "settings.json")
        self._clipboard: tuple[str, list[str]] | None = None  # ("copy"|"cut", paths)
        # 実行中のファイル操作（コピー/移動/削除/Undo、非同期）。実行中のみ非 None。
        self._op_thread = None
        self._op_worker = None
        self._op_close_pending = False
        self._search_close_pending = False
        self._op_label_key = "copy_progress"  # 進捗ラベルの i18n キー
        self._op_cancellable = True           # キャンセルボタンを出すか
        self._op_cancelled = False

        # --- ペイン（タブ＝主ペイン群 + デュアル用サブペイン） ---
        self._tabs: list[FilePane] = []        # タブ順に並ぶ主ペイン
        # index →（未ロードパス, 検証済みか）。遅延ロード用。検証済みフラグは
        # ネットワークタブの実在検証を1タブ最大1回に抑えるため（B3）。検証後に
        # pending へ戻す値は常に navigate 可能な確定パス（有効パス or フォールバック）。
        self._pending_paths: dict[int, tuple[str, bool]] = {}
        self._active_pane: FilePane | None = None
        self._dual = False
        # ツリー同期の遅延実行（B4）。連続 navigate で singleShot が複数積まれるのを
        # 防ぎ、保留は最新パス1つに集約する。ハンドラは最新値を読んで同期する。
        self._pending_tree_path = ""
        self._tree_sync_scheduled = False

        # ツリーは共有（左サイドバー）
        self.tree_model = QFileSystemModel(self)
        self.tree_model.setFilter(
            QDir.Filter.Dirs | QDir.Filter.NoDotAndDotDot | QDir.Filter.Drives)
        # カスタムフォルダアイコンのシェル問い合わせを無効化（OneDrive 対策）
        self.tree_model.setOption(
            QFileSystemModel.Option.DontUseCustomDirectoryIcons, True)
        # 拡張子単位の遅延アイコンプロバイダを共有し、ツリー展開時のシェル
        # 問い合わせ回数を抑える（解決後に差分で再描画）。
        self.tree_model.setIconProvider(shared_icon_provider())
        self.tree_model.setRootPath("")

        self._build_ui()
        self._build_actions()
        self._restore_tabs()
        # デュアルペインはアプリ全体設定（プロジェクト切替では復元しない）
        if self.theme_manager.get("dual_pane", False):
            self.toggle_dual_pane()
        # Ctrl+Tab / Ctrl+Shift+Tab はフォーカス移動に横取りされ QAction まで
        # 届かないため、アプリ全体のイベントフィルタで先に捕捉する。
        app = QApplication.instance()
        if app:
            app.installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 — Qt API
        """Ctrl+Tab / Ctrl+Shift+Tab をタブ切替に割り当てる。"""
        from PySide6.QtCore import QEvent
        # 検索ドックの✕での閉鎖 = 検索パネルの暗黙リセット。
        # hide/show を経由するフロート化等と区別するため Close だけを見る
        if (event.type() == QEvent.Type.Close
                and obj is getattr(self, "search_dock", None)
                and self.search_panel is not None):
            self.search_panel.reset_results()
            return super().eventFilter(obj, event)
        if event.type() == QEvent.Type.KeyPress:
            mods = event.modifiers()
            if mods & Qt.KeyboardModifier.ControlModifier:
                key = event.key()
                # Shift+Tab は Key_Backtab として届く
                if key == Qt.Key.Key_Backtab or (
                        key == Qt.Key.Key_Tab
                        and mods & Qt.KeyboardModifier.ShiftModifier):
                    self.prev_tab()
                    return True
                if key == Qt.Key.Key_Tab:
                    self.next_tab()
                    return True
        return super().eventFilter(obj, event)

    # ---- アクティブペインへの委譲（既存コードを無修正で活かす） ----
    @property
    def table(self):
        return self._active_pane.table

    @property
    def proxy(self):
        return self._active_pane.proxy

    @property
    def list_model(self):
        return self._active_pane.list_model

    @property
    def _history(self) -> list[str]:
        return self._active_pane.history

    @_history.setter
    def _history(self, value: list[str]) -> None:
        self._active_pane.history = value

    @property
    def _history_pos(self) -> int:
        return self._active_pane.history_pos

    @_history_pos.setter
    def _history_pos(self, value: int) -> None:
        self._active_pane.history_pos = value

    # ---- UI ----
    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("centralRoot")
        root = QVBoxLayout(central)
        root.setContentsMargins(6, 6, 6, 6)

        # 上部バー: パンくず（戻る/進む/上は Alt+←/→/↑ のショートカットで）
        top = QHBoxLayout()
        # パンくずの左隣: プロジェクトメニューボタン
        self.project_menu_btn = QToolButton()
        self.project_menu_btn.setIcon(material_icon("menu"))
        self.project_menu_btn.setToolTip(_("tip_project_menu"))
        self.project_menu_btn.setAutoRaise(True)
        self.project_menu_btn.clicked.connect(self._show_project_menu)
        top.addWidget(self.project_menu_btn)
        # メニューボタンとパンくずの間: 現在プロジェクト名（クリックで切替メニュー）
        self.project_name_btn = QToolButton()
        self.project_name_btn.setObjectName("projectNameBtn")
        self.project_name_btn.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.project_name_btn.setAutoRaise(True)
        self.project_name_btn.clicked.connect(
            lambda checked=False: self._show_project_menu(
                anchor=self.project_name_btn))
        top.addWidget(self.project_name_btn)
        self._update_project_button()
        self.breadcrumb = BreadcrumbBar()
        self.breadcrumb.path_selected.connect(self.navigate)
        top.addWidget(self.breadcrumb, stretch=1)
        # ショートカット一覧の左隣: 設定ボタン（歯車）
        self.settings_btn = QToolButton()
        self.settings_btn.setIcon(material_icon("settings"))
        self.settings_btn.setToolTip(_("tip_settings"))
        self.settings_btn.setAutoRaise(True)
        self.settings_btn.clicked.connect(self._show_settings_menu)
        top.addWidget(self.settings_btn)
        # パンくず行の右端: ショートカット一覧ボタン（⌘）
        self.shortcuts_btn = QToolButton()
        self.shortcuts_btn.setIcon(material_icon("keyboard_command_key"))
        self.shortcuts_btn.setToolTip(_("tip_shortcuts"))
        self.shortcuts_btn.setAutoRaise(True)
        self.shortcuts_btn.clicked.connect(self._show_shortcuts)
        top.addWidget(self.shortcuts_btn)
        # ショートカット一覧の右隣: ヘルプボタン（?）
        self.help_btn = QToolButton()
        self.help_btn.setIcon(material_icon("help"))
        self.help_btn.setToolTip(_("tip_help"))
        self.help_btn.setAutoRaise(True)
        self.help_btn.clicked.connect(self._show_help_menu)
        top.addWidget(self.help_btn)
        root.addLayout(top)

        # 3ペイン
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("mainSplitter")
        splitter.setHandleWidth(10)
        splitter.setChildrenCollapsible(False)

        self.tree = FolderTreeView()
        self.tree.setModel(self.tree_model)
        self.tree.files_dropped.connect(self._on_files_dropped)
        self.tree.native_drop_requested.connect(self._on_native_drop)
        self.tree.mouse_nav.connect(self._on_mouse_nav)
        for col in range(1, self.tree_model.columnCount()):
            self.tree.hideColumn(col)
        self.tree.setHeaderHidden(True)
        self.tree.clicked.connect(self._on_tree_clicked)
        # 遅延アイコン解決後にツリーを差分再描画
        shared_icon_provider().signals.ready.connect(
            self.tree.viewport().update)

        # 中央右側: タブバー + ペインスプリッタ（主スタック + サブペイン）
        self.tab_bar = QTabBar()
        self.tab_bar.setMovable(True)
        self.tab_bar.setTabsClosable(False)
        self.tab_bar.setExpanding(False)
        # スクロールボタン用の予約領域を無くし、タブと「＋」の間の隙間を解消
        self.tab_bar.setUsesScrollButtons(False)
        self.tab_bar.currentChanged.connect(self._on_tab_changed)

        # 21: タブの右に「＋」新規タブボタン
        self.new_tab_btn = QToolButton()
        self.new_tab_btn.setText("＋")
        self.new_tab_btn.setAutoRaise(True)
        self.new_tab_btn.setToolTip(_("new_tab_tooltip"))
        self.new_tab_btn.clicked.connect(lambda: self.new_tab())
        tab_row = QHBoxLayout()
        tab_row.setContentsMargins(0, 0, 0, 0)
        tab_row.setSpacing(0)
        tab_row.addWidget(self.tab_bar)
        tab_row.addWidget(self.new_tab_btn)
        tab_row.addStretch(1)

        self.primary_stack = QStackedWidget()  # 各タブ = 1 FilePane
        self.secondary_pane = self._make_pane()
        self.secondary_pane.hide()

        self.pane_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.pane_splitter.setHandleWidth(1)
        self.pane_splitter.addWidget(self.primary_stack)
        self.pane_splitter.addWidget(self.secondary_pane)

        # フィルタボックス（タブ行の下）
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText(_("filter_placeholder"))
        self.filter_edit.setClearButtonEnabled(True)
        self._filter_debounce = QTimer(self, singleShot=True, interval=200)
        self._filter_debounce.timeout.connect(self._apply_filter)
        self.filter_edit.textChanged.connect(self._filter_debounce.start)

        right_area = QFrame()
        right_area.setObjectName("rightContentBox")
        right_area.setFrameShape(QFrame.Shape.NoFrame)
        right_layout = QVBoxLayout(right_area)
        right_layout.setContentsMargins(8, 8, 8, 8)
        right_layout.setSpacing(2)
        right_layout.addLayout(tab_row)
        right_layout.addWidget(self.filter_edit)
        right_layout.addWidget(self.pane_splitter, stretch=1)

        # 左ペイン: お気に入い（上）+ 履歴（中）+ フォルダツリー（下）
        self.favorites = FavoritesSidebar(self.favorite_store)
        self.favorites.path_selected.connect(self.navigate)
        self.favorites.file_activated.connect(self._open_file)
        self.favorites.notify_requested.connect(self.notify)
        self.recent_sidebar = RecentSidebar(self.recent_store)
        self.recent_sidebar.path_selected.connect(self.navigate)
        self.places_sidebar = PlacesSidebar(self.project_settings)
        self.places_sidebar.path_selected.connect(self.navigate)
        from app.gui.collapsible import CollapsibleSection
        self.fav_section = CollapsibleSection(_("sidebar_fav"), self.favorites)
        # 一括開閉はお気に入り（全ノードがメモリ上にある QTreeWidget）のみ。
        # フォルダツリーは QFileSystemModel の遅延ロードなので、同じ見た目の
        # ボタンでも同じ実装にはできない（expandAll が全ドライブ走査になる）。
        self.fav_section.add_action("collapse_all", _("collapse_all_tip"),
                                    lambda: self.favorites.expand_all_groups(False))
        self.fav_section.add_action("expand_all", _("expand_all_tip"),
                                    lambda: self.favorites.expand_all_groups(True))
        self.recent_section = CollapsibleSection(_("sidebar_history"), self.recent_sidebar)
        self.places_section = CollapsibleSection(_("sidebar_places"), self.places_sidebar)
        self.tree_section = CollapsibleSection(_("sidebar_tree"), self.tree)
        left = QSplitter(Qt.Orientation.Vertical)
        left.setHandleWidth(1)
        left.addWidget(self.fav_section)
        left.addWidget(self.recent_section)
        left.addWidget(self.places_section)
        left.addWidget(self.tree_section)
        # 全セクション折りたたみ時に左ペインが縦に潰れないよう、
        # 余白を吸収する伸縮スペーサーを最下段に置く（初期高さ0）。
        left_spacer = QWidget()
        left_spacer.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        left.addWidget(left_spacer)
        left.setSizes([160, 160, 100, 320, 0])
        for sec in (self.fav_section, self.recent_section,
                    self.places_section, self.tree_section):
            sec.toggled.connect(lambda _checked: self._save_layout())

        left_box = QFrame()
        left_box.setObjectName("leftSidebarBox")
        left_box.setFrameShape(QFrame.Shape.NoFrame)
        left_box_layout = QVBoxLayout(left_box)
        left_box_layout.setContentsMargins(8, 8, 8, 8)
        left_box_layout.setSpacing(0)
        left_box_layout.addWidget(left)
        splitter.addWidget(left_box)
        splitter.addWidget(right_area)
        splitter.setSizes([220, 860])
        root.addWidget(splitter, stretch=1)
        self._main_splitter = splitter
        self._left_splitter = left
        self._restore_layout()
        # タブ行の実高さにサイドバー見出しの高さを合わせる（QSS 適用後に実行）。
        # 第2引数の context を渡すと self の破棄で自動キャンセルされる。渡さない
        # と破棄後に発火して shiboken の "already deleted" を踏む。以降同様。
        QTimer.singleShot(0, self, self._align_section_headers)

        # 各パネルの Ctrl+ホイール ズーム（75〜200%・倍率は settings に保存）
        from app.gui.zoom import ZoomController
        ZoomController(self.favorites.tree, "favorites", self.theme_manager)
        ZoomController(self.recent_sidebar.tree, "recent", self.theme_manager)
        ZoomController(self.places_sidebar.list, "places", self.theme_manager)
        ZoomController(self.tree, "folder_tree", self.theme_manager)

        # 検索ドックは初回 Ctrl+F まで作らない（起動を速く保つ。SearchPanel は
        # 検索エンジン等を引き込み import が重いため遅延生成）。
        self.search_panel = None
        self.search_dock = None

        # 下部: ステータス（選択情報 + コピー進捗 + ドライブ空き容量）
        bottom = QHBoxLayout()
        self.selection_label = QLabel(_("sel_0"))
        self.selection_label.setObjectName("statusLabel")
        # コピー/移動の進捗（実行中のみ表示）。
        self.progress_label = QLabel("")
        self.progress_label.setObjectName("statusLabel")
        self.progress_label.hide()
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("copyProgress")
        self.progress_bar.setFixedWidth(180)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.hide()
        self.cancel_btn = QToolButton()
        self.cancel_btn.setObjectName("copyCancel")
        self.cancel_btn.setText("✕")
        self.cancel_btn.setToolTip(_("copy_cancel"))
        self.cancel_btn.setAutoRaise(True)
        self.cancel_btn.clicked.connect(self._cancel_copy_operation)
        self.cancel_btn.hide()
        self.disk_label = QLabel("")
        self.disk_label.setObjectName("statusLabel")
        bottom.addWidget(self.selection_label, stretch=1)
        bottom.addWidget(self.progress_label)
        bottom.addWidget(self.progress_bar)
        bottom.addWidget(self.cancel_btn)
        bottom.addWidget(self.disk_label)
        root.addLayout(bottom)

        self.setCentralWidget(central)
        self.setStatusBar(QStatusBar())

    # ---- ペイン / タブ / デュアル ----
    def _make_pane(self) -> FilePane:
        """FilePane を生成し、テーブルのシグナルを MainWindow へ接続する。"""
        pane = FilePane()
        for view in (pane.table, pane.icon_view):
            view.files_dropped.connect(self._on_files_dropped)
            view.native_drop_requested.connect(self._on_native_drop)
            view.mouse_nav.connect(self._on_mouse_nav)
            view.doubleClicked.connect(self._on_table_double_clicked)
            view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            view.customContextMenuRequested.connect(self._show_context_menu)
            view.preview_requested.connect(self.quick_preview)
            view.open_requested.connect(self._open_selected)
            # F2: このビューにフォーカスがある時だけ単一リネームを発火。
            rename_act = QAction("単一リネーム", view)
            rename_act.setShortcut(QKeySequence("F2"))
            rename_act.setShortcutContext(
                Qt.ShortcutContext.WidgetWithChildrenShortcut)
            rename_act.triggered.connect(self.rename_single)
            view.addAction(rename_act)
        pane.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        pane.set_view_mode(self.theme_manager.get("view_mode", "details"))
        cols = self.theme_manager.get("columns")
        if isinstance(cols, str) and cols:
            from PySide6.QtCore import QByteArray
            pane.header.restoreState(QByteArray.fromBase64(cols.encode()))
        pane.activated.connect(self._set_active_pane)
        pane.list_model.directoryLoaded.connect(
            lambda p, pn=pane: self._on_directory_loaded(pn, p))
        # ファイル一覧（詳細ビュー）の Ctrl+ホイール ズーム。タブ間で同じ
        # キーを共有し、保存倍率を各ペインが読み込む。
        from app.gui.zoom import ZoomController
        ZoomController(pane.table, "filelist", self.theme_manager)
        return pane

    def _on_directory_loaded(self, pane: FilePane, path: str) -> None:
        """QFileSystemModel の非同期ロード完了時: バーを消し、一致 root なら一括ソート。

        読み込みバーは begin_loading と対で「必ず」消す（B2）。current と一致しない
        古いロード完了でも消す。さもないと別ドライブ A→B の素早い切替や、キャッシュ
        済み root への再 navigate で directoryLoaded が再発火せず、begin_loading で
        出したバーが end_loading されないまま残りうる（実測で残存を確認）。
        一括ソート（finish_population）とステータス表示は「今表示中の root」の完了
        時だけ行う。別 root（古いロード／中断された遷移）の完了でここを走らせると、
        進行中の current root の population 中に動的ソートが復活し P1 の逐次ソート
        回避を損なう。ゆえに finish_population は一致時のみ（不一致はバー消しだけ）。
        """
        # 読み込みバーは無条件で消す（残存バー防止・B2 の主眼）。
        pane.end_loading()
        if str(Path(path)) != pane.current_path:
            return
        # navigate/refresh の begin_population() で止めていた動的ソートを、
        # ここで一括ソートしてから再開する（100件ごとの逐次ソートを回避）。
        pane.finish_population()
        if pane is not self._active_pane:
            return
        count = pane.list_model.rowCount(pane.list_model.index(path))
        self.statusBar().showMessage(_("items_n").format(n=count), 4000)

    def _default_dir(self) -> str:
        initial = self.theme_manager.get("initial_dir", str(Path.home()))
        return initial if Path(initial).is_dir() else str(Path.home())

    def _tab_title(self, path: str) -> str:
        return Path(path).name or path

    def _current_primary(self) -> FilePane:
        idx = self.tab_bar.currentIndex()
        if 0 <= idx < len(self._tabs):
            return self._tabs[idx]
        return self._tabs[0]

    def _set_active_pane(self, pane: FilePane) -> None:
        if pane is None or pane is self._active_pane:
            return
        self._active_pane = pane
        self._sync_active_pane()

    def _sync_active_pane(self) -> None:
        """共有 UI（パンくず/フィルタ/ツリー/検索/ステータス）をアクティブペインに揃える。"""
        pane = self._active_pane
        path = pane.current_path
        self.breadcrumb.set_path(path)
        self.filter_edit.blockSignals(True)
        self.filter_edit.setText(pane.filter_text)
        self.filter_edit.blockSignals(False)
        if self.search_panel is not None:
            self.search_panel.set_root(path)
        if path:
            self.tree.setCurrentIndex(self.tree_model.index(path))
        sel = pane.table.selectionModel()
        if sel:
            sel.selectionChanged.connect(
                self._update_selection_status, Qt.ConnectionType.UniqueConnection)
        self._update_selection_status()
        self._update_disk_usage(path)
        self._update_pane_borders()

    def _update_pane_borders(self) -> None:
        """デュアル時にアクティブペインを枠線で示す（paintEvent 描画・SS不使用）。"""
        if not self._dual:
            self.secondary_pane.set_active_border(None)
            self._current_primary().set_active_border(None)
            return
        for pane in (self._current_primary(), self.secondary_pane):
            pane.set_active_border(pane is self._active_pane)

    def new_tab(self, path: str | None = None) -> FilePane:
        target = path or (self._active_pane.current_path
                          if self._active_pane else self._default_dir())
        if not Path(target).is_dir():
            target = self._default_dir()
        pane = self._make_pane()
        self._tabs.append(pane)
        self.primary_stack.addWidget(pane)
        idx = self.tab_bar.addTab(self._tab_title(target))
        self._install_tab_close_button(idx)
        self.tab_bar.setCurrentIndex(idx)  # → _on_tab_changed でアクティブ化
        self.navigate(target)
        return pane

    def handle_remote_open(self, paths: list[str]) -> None:
        """別プロセス（Win+E/再起動）からの依頼で新規タブを開き最前面化。"""
        targets = []
        for p in paths:
            path = Path(p)
            if path.is_dir():
                targets.append(str(path))
            elif path.exists():
                targets.append(str(path.parent))
        if not targets:
            self.new_tab()
        else:
            for t in targets:
                self.new_tab(t)
        # 最前面化。現在のサイズ・最大化状態は維持し、最小化のときだけ解除する
        # （showNormal() は通常サイズに戻してしまうため使わない）。
        if self.isMinimized():
            self.setWindowState(
                self.windowState() & ~Qt.WindowState.WindowMinimized)
        if not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()
        # 別プロセス（Win+E 等）からの依頼では SetForegroundWindow 制限により
        # 上記だけでは前面化しないため、AttachThreadInput 方式で確実に前面化する。
        from app.foreground import force_foreground
        force_foreground(int(self.winId()))

    def _on_tab_changed(self, index: int) -> None:
        if not (0 <= index < len(self._tabs)):
            return
        # 未ロードのタブを初めて選択したとき、ここで遅延ロードを実行する
        if index in self._pending_paths:
            path, validated = self._pending_paths.pop(index)
            pane = self._tabs[index]
            self.primary_stack.setCurrentWidget(pane)
            self._set_active_pane(pane)
            # 保存タブの妥当性はここで初めて検証する。ネットワークパスは is_dir が
            # 切断時にブロックしうるためワーカーで検証し、結果に応じて navigate/
            # フォールバックする（_on_tab_path_validated）。ローカルは従来どおり
            # 同期検証し、失敗（削除済み等）なら既定ディレクトリへフォールバックして
            # タブタイトルを更新する（空ペインのまま残さない）。
            # 検証済み（再選択で pending に戻された確定/フォールバック値）は
            # ネットワークでも再検証せず直接 navigate する（B3: 検証は最大1回）。
            if not validated and _is_network_path(path):
                QThreadPool.globalInstance().start(self._jobs.track(
                    _PathValidateJob(path, pane,
                                     self._tab_path_validated.emit)))
            # ここへ来るのはローカルか検証済みネットワーク。どちらも
            # navigate 側の到達性確認は要らない（B3: 検証は最大1回）。
            elif not self.navigate(path, verify=False):
                fallback = self._default_dir()
                self.tab_bar.setTabText(index, self._tab_title(fallback))
                self.tab_bar.setTabToolTip(index, fallback)
                self.navigate(fallback, verify=False)
            return
        pane = self._tabs[index]
        self.primary_stack.setCurrentWidget(pane)
        self._set_active_pane(pane)

    def close_tab(self, index: int) -> None:
        if len(self._tabs) <= 1 or not (0 <= index < len(self._tabs)):
            return
        # 閉じるタブの pending を削除し、それより後ろの index を補正する
        self._pending_paths.pop(index, None)
        self._pending_paths = {
            (i - 1 if i > index else i): p
            for i, p in self._pending_paths.items()
        }
        pane = self._tabs.pop(index)
        self.primary_stack.removeWidget(pane)
        self.tab_bar.removeTab(index)  # currentChanged → _on_tab_changed
        pane.deleteLater()
        # サブがアクティブだった場合に備えて主へ寄せる
        if self._active_pane is pane:
            self._set_active_pane(self._current_primary())

    def close_current_tab(self) -> None:
        self.close_tab(self.tab_bar.currentIndex())

    def _install_tab_close_button(self, index: int) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QTabBar
        btn = QToolButton()
        btn.setObjectName("tabClose")
        btn.setText("✕")
        btn.setAutoRaise(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(_("tab_close_tooltip"))
        btn.clicked.connect(lambda: self._close_tab_for_button(btn))
        self.tab_bar.setTabButton(index, QTabBar.ButtonPosition.RightSide, btn)

    def _close_tab_for_button(self, btn) -> None:
        from PySide6.QtWidgets import QTabBar
        for i in range(self.tab_bar.count()):
            if self.tab_bar.tabButton(i, QTabBar.ButtonPosition.RightSide) is btn:
                self.close_tab(i)
                return

    def next_tab(self) -> None:
        n = self.tab_bar.count()
        if n > 1:
            self.tab_bar.setCurrentIndex((self.tab_bar.currentIndex() + 1) % n)

    def prev_tab(self) -> None:
        n = self.tab_bar.count()
        if n > 1:
            self.tab_bar.setCurrentIndex((self.tab_bar.currentIndex() - 1) % n)

    def _update_tab_title(self, pane: FilePane) -> None:
        if pane in self._tabs:
            idx = self._tabs.index(pane)
            self.tab_bar.setTabText(idx, self._tab_title(pane.current_path))
            self.tab_bar.setTabToolTip(idx, pane.current_path)

    def toggle_dual_pane(self) -> None:
        self._dual = not self._dual
        if self._dual:
            self.secondary_pane.show()
            self.pane_splitter.setSizes([1, 1])
            primary_path = self._current_primary().current_path
            prev = self._active_pane
            self._set_active_pane(self.secondary_pane)
            if not self.secondary_pane.history:
                self.navigate(primary_path)
            self._set_active_pane(prev)
        else:
            self.secondary_pane.hide()
            self._set_active_pane(self._current_primary())
        self._update_pane_borders()
        self.theme_manager.set("dual_pane", self._dual)

    def toggle_active_pane(self) -> None:
        """F6: 主ペイン⇔サブペインでアクティブを切替（デュアル時のみ）。"""
        if not self._dual:
            return
        primary = self._current_primary()
        target = (primary if self._active_pane is self.secondary_pane
                  else self.secondary_pane)
        self._set_active_pane(target)
        target.table.setFocus()

    def quick_preview(self) -> None:
        """Space: 選択中の先頭ファイルを軽量プレビュー。"""
        paths = self.selected_paths()
        if paths:
            # preview_dialog は text_reader→charset_normalizer を引き込み
            # import が重い（~50ms）。Space 押下時に初めて読み込む。
            from app.gui.preview_dialog import QuickPreviewDialog
            QuickPreviewDialog(paths[0], self).exec()

    def toggle_view_mode(self) -> None:
        """17: 詳細 ⇔ サムネイル表示を全ペインで切替し、設定に保存。"""
        new_mode = ("thumbnails"
                    if self._active_pane.view_mode == "details" else "details")
        for pane in (*self._tabs, self.secondary_pane):
            pane.set_view_mode(new_mode)
        self.theme_manager.set("view_mode", new_mode)
        self.statusBar().showMessage(
            _("view_mode_thumb" if new_mode == "thumbnails" else "view_mode_detail"),
            3000)

    def _restore_tabs(self) -> None:
        """保存済みタブ一覧（プロジェクト範囲）を現在のタブ列の後ろへ復元する。

        起動時はタブ0枚の状態から、プロジェクト切替時は仮タブ1枚の後ろへ
        追加される。各タブは pending 登録し、選択時に遅延ロードする。
        """
        # 保存タブの is_dir 検証はここでは行わない（ネットワークパスが混ざると
        # 全タブ分の is_dir で起動がブロックしうる）。文字列であることだけ確認して
        # pending 登録し、妥当性は各タブの初回アクティブ化時（_on_tab_changed の
        # navigate）で1タブずつ検証する。
        saved = self.project_settings.get("tabs", [])
        paths = ([p for p in saved if isinstance(p, str) and p]
                 if isinstance(saved, list) else [])
        if not paths:
            paths = [self._default_dir()]

        base = self.tab_bar.count()
        for p in paths:
            pane = self._make_pane()
            self._tabs.append(pane)
            self.primary_stack.addWidget(pane)
            idx = self.tab_bar.addTab(self._tab_title(p))
            self._install_tab_close_button(idx)
            self.tab_bar.setTabToolTip(idx, p)
            self._pending_paths[idx] = (p, False)  # 未検証（初回選択時に検証）

        # 復元した先頭タブを選択してロード。起動直後は先頭 addTab の時点で
        # index 0 が current 化済み（signal が再発火しない）ため直接呼ぶ。
        if self.tab_bar.currentIndex() == base:
            self._on_tab_changed(base)
        else:
            self.tab_bar.setCurrentIndex(base)

    # ---- プロジェクト ----
    def _load_project_scoped_stores(self) -> None:
        """アクティブプロジェクトの保存先からプロジェクト範囲ストアを組み立てる。"""
        paths = self.project_manager.store_paths(
            self.project_manager.active_project_id)
        self.favorite_store = FavoriteStore(paths["favorites"])
        self.preset_store = RenamePresetStore(paths["rename_presets"])
        self.project_settings = ProjectSettingsStore(paths["project_settings"])

    def _show_project_menu(self, checked=False, anchor=None) -> None:
        """メニューボタン/プロジェクト名ボタン: プロジェクト一覧＋作成/管理を
        ポップアップ表示。anchor で表示位置の基準ボタンを指定できる。

        上位5件には Alt+N を併記する。実際のキー処理は _build_actions の
        QAction 側に一本化しており、ここでは表示のみ（テキストの \t 以降は
        QMenu がショートカット欄として右寄せ描画する）。
        """
        menu = QMenu(self)
        active = self.project_manager.active_project_id
        for i, proj in enumerate(self.project_manager.projects):
            label = f"{proj.name}\tAlt+{i + 1}" if i < 5 else proj.name
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(proj.id == active)
            action.triggered.connect(
                lambda checked=False, pid=proj.id: self._switch_project(pid))
        if self.project_manager.projects:
            menu.addSeparator()
        menu.addAction(_("project_menu_new"), self._new_project)
        menu.addAction(_("project_menu_manage"), self._manage_projects)
        btn = anchor if anchor is not None else self.project_menu_btn
        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _new_project(self) -> None:
        """新規プロジェクト作成。作成方法（コピー/空）→名前の順に確認する。"""
        box = QMessageBox(self)
        box.setWindowTitle(_("project_new_title"))
        box.setText(_("project_new_mode_msg"))
        copy_btn = box.addButton(
            _("project_new_copy"), QMessageBox.ButtonRole.AcceptRole)
        empty_btn = box.addButton(
            _("project_new_empty"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is copy_btn:
            mode = "copy_current"
        elif clicked is empty_btn:
            mode = "empty"
        else:
            return
        name, ok = QInputDialog.getText(
            self, _("project_new_title"), _("project_name_label"),
            text=_("project_default_new_name"))
        name = name.strip()
        if not ok or not name:
            return
        self._create_project(mode, name)

    def _create_project(self, mode: str, name: str) -> None:
        """mode: 'copy_current' | 'empty'。作成後は新規プロジェクトへ即切替。"""
        proj = self.project_manager.add(name)
        if mode == "copy_current":
            self._save_tabs()  # コピー元ファイルを最新化してからコピー
            self._copy_current_project_data(dest_id=proj.id)
        self._switch_project(proj.id)

    def _copy_current_project_data(self, dest_id: str) -> None:
        """現在アクティブな保存元の3ファイルを新規プロジェクトのディレクトリへ
        コピーする（移動ではない。コピー元は変更しない）。"""
        import shutil
        src = self.project_manager.store_paths(
            self.project_manager.active_project_id)
        dst = self.project_manager.store_paths(dest_id)
        for key in ("favorites", "rename_presets", "project_settings"):
            if src[key].exists():
                shutil.copy2(src[key], dst[key])

    # プロジェクト名ボタンの最大テキスト幅（超過分はエリジオン表示）
    _PROJECT_NAME_MAX_PX = 160

    def _update_project_button(self) -> None:
        """トップバーの現在プロジェクト名表示を最新化する。

        切替・リネーム・削除・並び替えの後に呼ぶ。未選択（デフォルト
        プロジェクト）時は控えめな色（QSS の noProject ルール）で表示する。
        """
        active = self.project_manager.active
        name = active.name if active is not None else _("project_none")
        fm = self.project_name_btn.fontMetrics()
        self.project_name_btn.setText(fm.elidedText(
            name, Qt.TextElideMode.ElideRight, self._PROJECT_NAME_MAX_PX))
        self.project_name_btn.setToolTip(
            active.name if active is not None else _("tip_project_menu"))
        no_project = active is None
        if self.project_name_btn.property("noProject") != no_project:
            self.project_name_btn.setProperty("noProject", no_project)
            # 動的プロパティによる QSS セレクタ切替は再ポリッシュが必要
            style = self.project_name_btn.style()
            style.unpolish(self.project_name_btn)
            style.polish(self.project_name_btn)

    def _switch_project_by_index(self, index: int) -> None:
        """Alt+N: 並び順で index 番目のプロジェクトへ切替。

        範囲外（プロジェクト数不足）は何もしない。選択中プロジェクトの
        再指定も _switch_project 側の同一 ID チェックで no-op になる。
        """
        projects = self.project_manager.projects
        if not 0 <= index < len(projects):
            return
        self._switch_project(projects[index].id)

    def _switch_project(self, project_id: str | None) -> None:
        if project_id == self.project_manager.active_project_id:
            return
        if self._op_thread is not None:
            QMessageBox.warning(self, _("project_switch_blocked_title"),
                                _("project_switch_blocked_msg"))
            return
        self._save_tabs()  # 現行アクティブプロジェクトの project_settings へ保存
        self.project_manager.set_active(project_id)
        self._load_project_scoped_stores()
        self._reload_all_project_scoped_ui()

    def _manage_projects(self) -> None:
        """プロジェクト管理ダイアログ（並び替え・リネーム・削除）。"""
        from app.gui.project_dialog import ProjectDialog
        prev_active = self.project_manager.active_project_id
        ProjectDialog(self.project_manager, self).exec()
        if self.project_manager.active_project_id != prev_active:
            # アクティブプロジェクトが削除された → デフォルトへフォールバック
            self._load_project_scoped_stores()
            self._reload_all_project_scoped_ui()
        # リネーム・並び替えのみ（アクティブ不変）でも表示名を最新化
        self._update_project_button()

    def _reload_all_project_scoped_ui(self) -> None:
        """プロジェクト切替後にプロジェクト範囲の UI を全て再読込する。"""
        # お気に入り: ストアを差し替えて再描画
        self.favorites._store = self.favorite_store
        self.favorites.refresh()
        # クイックアクセス: place_names の読み込み元を差し替えて再描画
        self.places_sidebar.set_settings(self.project_settings)
        # テーマ（ライト/ダーク）を再適用
        app = QApplication.instance()
        if app:
            self.theme_manager.apply(
                app, self.project_settings.get("theme", "light"))
            self._refresh_theme_icons()
        # タブ: 全タブを閉じて保存済みタブ一覧を復元
        self._close_all_tabs()   # 仮タブ1枚が残る
        self._restore_tabs()
        self.close_tab(0)        # 仮タブを閉じる
        # トップバーの現在プロジェクト名表示
        self._update_project_button()

    def _close_all_tabs(self) -> None:
        """全タブを閉じる。「最後の1タブは閉じられない」既存制約（close_tab）に
        触れないよう、仮タブを1枚足してから既存タブを全て閉じる。"""
        old = len(self._tabs)
        self.new_tab(self._default_dir())
        for _i in range(old):
            self.close_tab(0)

    def _build_actions(self) -> None:
        def add(text: str, seq: str, slot) -> QAction:
            action = QAction(text, self)
            action.setShortcut(QKeySequence(seq))
            action.triggered.connect(slot)
            self.addAction(action)
            return action

        add("検索", "Ctrl+F", self.toggle_search)
        add("一括リネーム", "Ctrl+H", self.open_rename_dialog)
        add("Undo", "Ctrl+Z", self.undo_last)
        add("削除", "Delete", self.delete_selected)
        add("完全削除", "Shift+Delete", self.delete_selected_permanent)
        add("コピー", "Ctrl+C", lambda: self._set_clipboard("copy"))
        add("切り取り", "Ctrl+X", lambda: self._set_clipboard("cut"))
        add("貼り付け", "Ctrl+V", self.paste_clipboard)
        add("上へ", "Alt+Up", self.go_up)
        add("戻る", "Alt+Left", self.go_back)
        add("進む", "Alt+Right", self.go_forward)
        # F2（単一リネーム）はウィンドウ全体ではなく各ファイルビューにフォーカスが
        # ある時だけ発火させる（お気に入り等にフォーカス中の誤爆を防ぐ）。
        # → _make_pane で view ごとに WidgetWithChildrenShortcut として付与。
        add("フィルタへ", "F3", self._focus_filter)
        add("パス入力へ", "F4", self.breadcrumb.focus_path_edit)
        add("更新", "F5", self.refresh)
        add("新規フォルダー", "Ctrl+Shift+N", self.new_folder)
        add("パスをコピー", "Ctrl+Shift+C", self._copy_selected_paths)
        add("すべて選択", "Ctrl+A", self.select_all)
        add("新規タブ", "Ctrl+T", lambda: self.new_tab())
        add("タブを閉じる", "Ctrl+W", self.close_current_tab)
        # Ctrl+Tab / Ctrl+Shift+Tab は eventFilter で処理（QAction だと
        # フォーカス移動に横取りされ発火しないため）
        add("デュアルペイン", "F9", self.toggle_dual_pane)
        add("ペイン切替", "F6", self.toggle_active_pane)
        add("表示モード切替", "Ctrl+Shift+T", self.toggle_view_mode)
        # Space は FileTableView.preview_requested 経由（QAction だと二重発火するため）

        # プロジェクト上位5件のクイック切替（Alt+1〜5）。
        # 割り当ては「並び順のインデックス」に対して行い、ハンドラが呼び出し
        # 時点の一覧を参照するため、並び替え後の再登録は不要。テンキーの
        # 数字（KeypadModifier 付きで届く）も同じ動作にする。
        for i in range(5):
            action = QAction(f"プロジェクト{i + 1}へ切替", self)
            keypad = (Qt.KeyboardModifier.AltModifier.value
                      | Qt.KeyboardModifier.KeypadModifier.value
                      | (Qt.Key.Key_1.value + i))
            action.setShortcuts(
                [QKeySequence(f"Alt+{i + 1}"), QKeySequence(keypad)])
            action.triggered.connect(
                lambda checked=False, i=i: self._switch_project_by_index(i))
            self.addAction(action)

        # 設定はトップバーの歯車アイコン（settings_btn → _show_settings_menu）に移動。
        # Win+E オーバーライド用の永続アクションをここで生成しておく。
        from app import winekey
        self.winekey_action = QAction(_("menu_override_wine"), self)
        self.winekey_action.setCheckable(True)
        self.winekey_action.setChecked(winekey.is_enabled())
        self.winekey_action.setEnabled(winekey.is_supported())
        self.winekey_action.toggled.connect(self._toggle_winekey)

    def _show_settings_menu(self) -> None:
        """歯車ボタン: 設定項目をポップアップメニューで表示。"""
        menu = QMenu(self)
        # テーマ選択サブメニュー（排他チェック）
        theme_menu = menu.addMenu(_("menu_theme"))
        theme_group = QActionGroup(theme_menu)
        theme_group.setExclusive(True)
        current_theme = self.project_settings.get("theme", "light")
        lang = self.theme_manager.get("language", "ja")
        for key in THEME_ORDER:
            meta = THEME_META[key]
            label = meta["label_ja"] if lang == "ja" else meta["label_en"]
            action = theme_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(key == current_theme)
            action.triggered.connect(
                lambda checked, k=key: self._on_theme_selected(k))
            theme_group.addAction(action)
        menu.addAction(_("menu_set_initial"), self._set_initial_directory)
        # USB 抜き差し後などに場所一覧を手動で再スキャン
        menu.addAction(_("menu_refresh_places"),
                       lambda: self.places_sidebar.refresh())
        # 言語切り替えサブメニュー（保存→次回起動時に反映）
        lang_menu = menu.addMenu(_("menu_language"))
        lang_menu.addAction(_("menu_lang_ja"), lambda: self._set_language("ja"))
        lang_menu.addAction(_("menu_lang_en"), lambda: self._set_language("en"))
        menu.addSeparator()
        # Win+E オーバーライド（HKCU レジストリ・トグル可）の永続アクション
        menu.addAction(self.winekey_action)
        pos = self.settings_btn.mapToGlobal(self.settings_btn.rect().bottomLeft())
        menu.exec(pos)

    def _set_language(self, lang: str) -> None:
        """言語を設定に保存。即時反映はせず次回起動時に適用する。"""
        self.theme_manager.set("language", lang)
        self.notify("status", _("lang_restart"))

    # バグ報告先（GitHub Issues）
    _ISSUES_URL = "https://github.com/tjxhq592-ship-it/release/issues"

    def _report_bug(self) -> None:
        """既定ブラウザで GitHub の Issues ページを開く。"""
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        QDesktopServices.openUrl(QUrl(self._ISSUES_URL))

    def _show_about(self) -> None:
        """バージョン情報ダイアログ。"""
        import platform
        from PySide6 import __version__ as pyside_version
        from app import __version__ as app_version
        QMessageBox.about(
            self, _("dlg_about_title"),
            _("dlg_about_body").format(
                ver=app_version,
                py=platform.python_version(),
                pyside=pyside_version,
                sys=f"{platform.system()} {platform.release()}",
                url=self._ISSUES_URL))

    def _toggle_winekey(self, checked: bool) -> None:
        """Win+E オーバーライドの ON/OFF（レジストリ書換）。"""
        from app import winekey
        if checked:
            exe = winekey.fibro_exe_path()
            if not exe:
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.information(
                    self, _("dlg_wine_title"), _("dlg_wine_exe_only"))
                self.winekey_action.blockSignals(True)
                self.winekey_action.setChecked(False)
                self.winekey_action.blockSignals(False)
                return
            ok = winekey.enable(exe)
            msg = _("win_e_on" if ok else "win_e_fail_on")
        else:
            ok = winekey.disable()
            msg = _("win_e_off" if ok else "win_e_fail_off")
        if not ok:
            # 実状態へチェックを戻す（再帰しないようシグナル抑止）
            self.winekey_action.blockSignals(True)
            self.winekey_action.setChecked(winekey.is_enabled())
            self.winekey_action.blockSignals(False)
        self.notify("status", msg)

    def _set_initial_directory(self) -> None:
        """初期ディレクトリをユーザーが選択して保存。"""
        from PySide6.QtWidgets import QFileDialog
        path = QFileDialog.getExistingDirectory(
            self, _("dlg_initial_dir_title"),
            self.theme_manager.get("initial_dir", "C:\\"))
        if path:
            self.theme_manager.set("initial_dir", path)
            self.navigate(path)
            self.notify("completion", _("initial_dir_set").format(path=path))

    def _apply_filter(self) -> None:
        text = self.filter_edit.text().strip()
        self._active_pane.filter_text = text
        self.proxy.set_needle(text)

    def _focus_filter(self) -> None:
        """簡易フィルタリングボックスにフォーカス（F3 から呼び出し）。"""
        self.filter_edit.setFocus()
        self.filter_edit.selectAll()

    # ---- ナビゲーション ----
    @property
    def current_path(self) -> str:
        return str(Path(self.list_model.rootPath()))

    def navigate(self, path: str, record: bool = True,
                 verify: bool = True) -> bool:
        """path へ移動する。成功で True、無効なパス（非ディレクトリ）で False。

        戻り値は復元タブの妥当性判定（_on_tab_changed）で使う。既存の呼び出し
        側は戻り値を無視しても従来どおり動作する。

        verify=False はネットワークパスの到達性確認を省く。確認済みの結果を
        受けて移動する場合（_on_tab_path_validated / _on_nav_reach_checked）に
        使い、確認の無限往復を止める。
        """
        path = str(Path(path))
        came_from = self.current_path
        # D2-1(方針B)/B1: is_dir の事前チェックはローカルパスのみ同期で行う。
        # ネットワークパス（UNC もリモート割り当てドライブ Z: 等も）は切断時に
        # is_dir が数秒ブロックしうるため、事前チェックを省いて
        # QFileSystemModel.setRootPath に委ねる。
        # ローカル無効パスは従来どおり False を返しフォールバックできる。ネットワークは
        # 楽観的に True を返す（復元タブの実在検証は _on_tab_changed でワーカー化）。
        # ただし setRootPath は無効パスでも黙って失敗し、rootIndex が無効になって
        # 一覧がドライブ一覧に化ける（空表示にはならない）。利用者には移動できた
        # ように見えてしまうので、到達性は末尾で後追い確認する（verify）。
        if not _is_network_path(path) and not Path(path).is_dir():
            return False
        if record:
            self._history = self._history[: self._history_pos + 1]
            self._history.append(path)
            self._history_pos = len(self._history) - 1
            self.recent_store.record(path)
            if hasattr(self, "recent_sidebar"):
                self.recent_sidebar.refresh()
        # population 中の逐次ソートを止める（directoryLoaded 後に一括ソート）。
        # root が実際に変わる時だけ止める。同一 root への再 navigate では
        # QFileSystemModel が directoryLoaded を再発火しないため、ここで止めると
        # finish_population が呼ばれず動的ソートが無効のまま残ってしまう。
        # 読み込みバー（150ms 遅延表示）も同一条件で開始する。さもないと同一 root
        # への再 navigate でタイマーが走り、end_loading されずバーが残る。
        if path != self.current_path:
            self._active_pane.begin_population()
            self._active_pane.begin_loading()
        self.list_model.setRootPath(path)
        self.proxy.set_root_path(path)
        self.filter_edit.clear()
        self._active_pane.set_root_index(
            self.proxy.mapFromSource(self.list_model.index(path)))
        self.breadcrumb.set_path(path)
        if self.search_panel is not None:
            self.search_panel.set_root(path)
        # D2-2: ツリーの選択・展開は祖先チェーンの fetch でシェル問い合わせが
        # ブロックしうるため、navigate の同期区間から外してイベントループ次
        # サイクルへ逃がす（見た目更新は1フレーム遅れるが体感問題なし）。
        # B4: 連続 navigate で singleShot が複数積まれないよう、保留パスを最新へ
        # 更新し、未スケジュール時のみ1本だけ張る。ハンドラは最新値で同期する。
        self._pending_tree_path = path
        if not self._tree_sync_scheduled:
            self._tree_sync_scheduled = True
            QTimer.singleShot(0, self, self._sync_tree_to_path)
        sel_model = self.table.selectionModel()
        if sel_model:
            sel_model.selectionChanged.connect(
                self._update_selection_status, Qt.ConnectionType.UniqueConnection)
        self._update_selection_status()
        self._update_disk_usage(path)
        self._update_tab_title(self._active_pane)
        # 世代は移動のたびに進める。ネットワークの時だけ進めると、確認中に
        # ローカルへ移った利用者を古い結果が引き戻してしまう。
        self._nav_gen += 1
        if verify and _is_network_path(path):
            # 上で事前チェックを省いたぶん、到達可能かは後追いで確かめる。
            # 省いたまま黙っていると、切断先へ移動しても何も起きない（一覧は
            # ルートが無効になりドライブ一覧に化ける）。
            self._nav_from = came_from
            QThreadPool.globalInstance().start(self._jobs.track(
                _NavReachJob(path, self._nav_gen,
                             self._nav_reach_checked.emit)))
        return True

    def _on_nav_reach_checked(self, gen: int, path: str, ok: bool) -> None:
        """移動先の到達性確認の結果を反映する（ワーカーからの非同期通知）。

        到達不可なら知らせて、移動前の場所へ戻す。戻さないと、パンくずは
        移動先を指しているのに一覧はドライブ一覧という食い違った状態が残る。
        戻りは履歴に積まない（利用者が行っていない場所なので）。

        確認の間に利用者が別の場所へ移っていたら黙って捨てる（世代で判定）。
        """
        if gen != self._nav_gen or ok:
            return
        back = self._nav_from
        self._nav_from = ""
        # 直前の移動を履歴から取り消す。行けなかった場所を「戻る」で
        # 踏み直せてしまうため。
        if self._history and self._history[self._history_pos] == path:
            del self._history[self._history_pos]
            self._history_pos = max(0, self._history_pos - 1)
        if back and back != path:
            self.navigate(back, record=False, verify=False)
        QMessageBox.warning(self, _("fav_unreachable_title"),
                            _("fav_unreachable_msg").format(path=path))

    def _sync_tree_to_path(self) -> None:
        """ツリーの選択・展開を最新の保留パスに同期する（navigate から遅延実行）。

        B4: 連続 navigate で積まれる singleShot を1本に集約したハンドラ。保留は
        _pending_tree_path に最新値だけ残る。ツリーが不可視（セクション折りたたみ／
        未表示）なら何もしない。既に別パスへ移動済み（保留が現在のカレントでない）
        なら古い同期をスキップする。
        """
        self._tree_sync_scheduled = False
        path = self._pending_tree_path
        if not self.tree.isVisible() or path != self.current_path:
            return
        idx = self.tree_model.index(path)
        self.tree.setCurrentIndex(idx)
        self.tree.expand(idx)

    def _on_tab_path_validated(self, pane, path: str, valid: bool) -> None:
        """復元タブのネットワークパス検証結果を反映する（ワーカーからの非同期通知）。

        検証中にタブが閉じられていたら無視。無効なら既定ディレクトリへ
        フォールバックしてタブタイトルを更新する。対象ペインがアクティブなら即
        navigate、非アクティブなら pending へ積んで次回選択時にロードする。
        """
        if pane not in self._tabs:
            return  # 検証中に閉じられた
        idx = self._tabs.index(pane)
        if valid:
            target = path
        else:
            target = self._default_dir()
            self.tab_bar.setTabText(idx, self._tab_title(target))
            self.tab_bar.setTabToolTip(idx, target)
        if pane is self._active_pane:
            self.navigate(target, verify=False)   # 検証はいま済ませた
        else:
            # 検証済みの確定パスとして pending に戻す。次回選択時は再検証せず
            # 直接 navigate される（B3: ネットワーク検証は1タブ最大1回）。
            self._pending_paths[idx] = (target, True)

    def _update_disk_usage(self, path: str) -> None:
        """カレントのドライブ空き容量を非同期で取得して表示する。

        切断中のネットワークドライブでは取得が最大2秒待たされるため、
        navigate() を固めないよう QRunnable で取得し、世代カウンタで
        古い結果を破棄する（_SelectionSizeJob と同じパターン）。
        """
        self._disk_gen += 1
        self._disk_path = path
        QThreadPool.globalInstance().start(self._jobs.track(
            _DiskUsageJob(path, self._disk_gen, self._disk_usage_ready.emit)))

    def _apply_disk_usage(self, gen: int, usage) -> None:
        """非同期取得した空き容量をラベルへ反映（GUI スレッド）。"""
        if gen != self._disk_gen:
            return  # 古い結果は破棄
        if usage is None:
            self.disk_label.setText("")
            return
        free, total = usage
        path = self._disk_path
        drive = os.path.splitdrive(str(Path(path)))[0] or str(Path(path).anchor)
        self.disk_label.setText(_("drive_free").format(
            drive=drive, free=_human_size(free), total=_human_size(total)))

    def _on_search_file_selected(self, file_path: str) -> None:
        """検索結果でファイルを選択。親フォルダへ navigate してから select。"""
        file_path = str(Path(file_path))
        if not Path(file_path).exists():
            return
        parent = str(Path(file_path).parent if Path(file_path).is_file() else file_path)
        self.navigate(parent)
        # ファイルをテーブルで select（既存の選択をクリアして置き換え）
        idx = self.list_model.index(file_path)
        if idx.isValid():
            proxy_idx = self.proxy.mapFromSource(idx)
            if proxy_idx.isValid():
                sel_model = self.table.selectionModel()
                if sel_model:
                    # Rows なしの ClearAndSelect だと名前列のみハイライトされる
                    sel_model.select(
                        proxy_idx,
                        QItemSelectionModel.SelectionFlag.ClearAndSelect
                        | QItemSelectionModel.SelectionFlag.Rows)
                    sel_model.setCurrentIndex(
                        proxy_idx, QItemSelectionModel.SelectionFlag.NoUpdate)

    def _on_mouse_nav(self, forward: bool) -> None:
        """マウスサイドボタン: 進む/戻る。"""
        if forward:
            self.go_forward()
        else:
            self.go_back()

    def go_back(self) -> None:
        if self._history_pos > 0:
            self._history_pos -= 1
            self.navigate(self._history[self._history_pos], record=False)

    def go_forward(self) -> None:
        if self._history_pos < len(self._history) - 1:
            self._history_pos += 1
            self.navigate(self._history[self._history_pos], record=False)

    def go_up(self) -> None:
        parent = Path(self.current_path).parent
        if str(parent) != self.current_path:
            self.navigate(str(parent))

    def _on_tree_clicked(self, index: QModelIndex) -> None:
        self.navigate(self.tree_model.filePath(index))

    def _table_path(self, index: QModelIndex) -> str:
        return self.list_model.filePath(self.proxy.mapToSource(index))

    def _on_table_double_clicked(self, index: QModelIndex) -> None:
        path = self._table_path(index)
        if Path(path).is_dir():
            self.navigate(path)
        else:
            self._open_file(path)

    def _open_file(self, path: str) -> None:
        """関連付けアプリでファイルを開く（GUI を固めないよう別スレッド）。"""
        QThreadPool.globalInstance().start(self._jobs.track(
            _OpenFileJob(path, self._open_failed.emit)))

    def _on_open_failed(self, path: str, err: str) -> None:
        QMessageBox.warning(
            self, _("dlg_open_fail"),
            _("dlg_open_fail_msg").format(path=path, err=err))

    # ---- 選択 ----
    def selected_paths(self) -> list[str]:
        sel_model = self.table.selectionModel()
        if not sel_model:
            return []
        return [self._table_path(i) for i in sel_model.selectedRows(0)]

    def _update_selection_status(self, *_args) -> None:
        # 件数は即時表示（I/O なし）。サイズ合計は OneDrive 等で stat() が
        # 重く GUI を固めるため、バックグラウンドで計算して後から反映する。
        paths = self.selected_paths()
        self._sel_count = len(paths)
        self._sel_gen += 1
        self.selection_label.setText(_("sel_n").format(n=self._sel_count))
        if not paths:
            return
        gen = self._sel_gen
        files = paths[:5000]  # 安全弁（大量選択時の上限）
        emit = self._size_computed.emit
        QThreadPool.globalInstance().start(
            self._jobs.track(_SelectionSizeJob(files, gen, emit)))

    def _apply_selection_size(self, gen: int, total: int) -> None:
        """非同期で求めた選択サイズ合計を反映（最新の選択のみ）。"""
        if gen != self._sel_gen:
            return  # 既に選択が変わっている → 破棄
        if total:
            text = _("sel_n_size").format(
                n=self._sel_count, size=_human_size(total))
        else:
            text = _("sel_n").format(n=self._sel_count)
        self.selection_label.setText(text)

    # ---- コンテキストメニュー ----
    def _show_context_menu(self, pos) -> None:
        # 右ドラッグ直後（0.6秒以内）に来る右クリックメニューは抑止する。
        # CustomContextMenu 経由でここに届くため contextMenuEvent では拾えない。
        import time
        src = self.sender()
        if src is not None and (
                time.monotonic() - getattr(src, "_rdrag_release_time", 0.0)
                < 0.6):
            return
        paths = self.selected_paths()
        gpos = self._active_view().viewport().mapToGlobal(pos)
        from app import shell_menu
        # 選択あり: Fibro固有＋シェル拡張(7-Zip等)の統合メニューを表示。
        if paths:
            if shell_menu.is_supported():
                items, callables = self._build_combined_items(paths)
                ok, key = shell_menu.show_combined_menu(
                    int(self.winId()), paths, gpos.x(), gpos.y(), items)
                if ok:
                    if key and key in callables:
                        callables[key]()
                    return  # シェル項目実行/キャンセルも含めここで終了
        # 選択なし（空白）: Windows 本物の「新規作成」＋Fibro追加項目の統合メニュー。
        elif shell_menu.is_supported():
            before = self._dir_snapshot()
            items, callables = self._build_new_menu_items()
            ok, key = shell_menu.show_new_menu(
                int(self.winId()), str(self.current_path),
                gpos.x(), gpos.y(), items)
            if ok:
                if key == "__created__":
                    QTimer.singleShot(
                        0, self, lambda b=before: self._select_new_file(b))
                elif key and key in callables:
                    callables[key]()
                return
        # 非対応 or 失敗 → Fibro 自前メニュー（shellnew レジストリ版を含む）
        menu = self._build_fibro_menu(paths)
        if menu.actions():
            menu.exec(gpos)

    def _build_combined_items(self, paths: list[str]):
        """統合メニューに足す Fibro 項目（「お気に入りに追加」のみ）と key→callable。

        シェルの「プロパティ」の直上に挿入される。フォルダ・ファイルどちらも対象。
        """
        callables: dict = {}
        items: list = []
        fav_target = paths[0] if paths else None
        if fav_target:
            callables["fav"] = lambda: self.favorites.add_favorite(fav_target)
            items.append({"type": "action", "key": "fav",
                          "label": _("ctx_add_fav")})
        return items, callables

    def _build_new_menu_items(self):
        """空白右クリックの統合メニューに足す Fibro 項目（New はシェル側が出す）。

        フォルダー/各ファイル型は CNewMenu が出すため Fibro 側には入れない。
        貼り付け・お気に入りに追加・雛形のみ。戻り値 (items, key→callable)。
        """
        from app import clipboard_files
        callables: dict = {}
        items: list = []
        if clipboard_files.has_files():
            callables["paste"] = self.paste_clipboard
            items.append({"type": "action", "key": "paste",
                          "label": _("ctx_paste")})
        cur = self.current_path
        if cur:
            callables["fav"] = lambda c=cur: self.favorites.add_favorite(c)
            items.append({"type": "action", "key": "fav",
                          "label": _("ctx_add_fav")})
        # config/templates/ の雛形
        try:
            templates = sorted(
                p for p in self._template_dir().iterdir() if p.is_file())
        except OSError:
            templates = []
        for idx, tpl in enumerate(templates):
            key = f"tpl{idx}"
            callables[key] = lambda t=tpl: self._new_from_template(t)
            items.append({"type": "action", "key": key,
                          "label": _("tpl_label").format(name=tpl.name)})
        return items, callables

    def _dir_snapshot(self) -> set:
        """カレント直下の名前集合（作成直後の新規ファイル検出用）。"""
        try:
            return set(os.listdir(self.current_path))
        except OSError:
            return set()

    def _select_new_file(self, before: set) -> None:
        """before に無い新規エントリを選択（シェル New 作成直後のハイライト）。"""
        after = self._dir_snapshot()
        new = sorted(after - before)
        if new:
            self._select_by_name(new[0])

    def _build_fibro_menu(self, paths: list[str]) -> QMenu:
        """Fibro 自前の QMenu（統合メニュー非対応/失敗時・空白時のフォールバック）。"""
        from app import clipboard_files
        menu = QMenu(self)
        if paths:
            menu.addAction(_("ctx_open"), lambda: self._open_paths(paths))
            self._add_open_with_menu(menu, paths)
            menu.addSeparator()
            if len(paths) == 1:
                menu.addAction(_("ctx_rename"), self.rename_single)
            menu.addAction(_("ctx_batch_rename"), self.open_rename_dialog)
            menu.addSeparator()
            menu.addAction(_("ctx_copy"), lambda: self._set_clipboard("copy"))
            menu.addAction(_("ctx_cut"), lambda: self._set_clipboard("cut"))
        if clipboard_files.has_files():
            menu.addAction(_("ctx_paste"), self.paste_clipboard)
        new_menu = menu.addMenu(_("ctx_new"))
        new_menu.addAction(_("menu_new_folder"), self.new_folder)
        # Windows の ShellNew 登録型を展開。空（取得不可）なら従来の固定行。
        if not self._add_shellnew_actions(new_menu):
            new_menu.addAction(_("menu_new_text"), self.new_text_file)
        self._add_template_actions(new_menu)
        if paths:
            menu.addSeparator()
            menu.addAction(_("ctx_copy_path"),
                           lambda: self._copy_paths_to_clipboard(paths))
            menu.addSeparator()
            menu.addAction(_("ctx_trash"), self.delete_selected)
            menu.addAction(_("ctx_delete"),
                           self.delete_selected_permanent)
            menu.addSeparator()
            # フォルダ・ファイルどちらも先頭の選択項目をお気に入りに登録できる
            fav_target = paths[0] if paths else None
        else:
            fav_target = self.current_path
        if fav_target:
            menu.addAction(_("ctx_add_fav"),
                           lambda: self.favorites.add_favorite(fav_target))
        if paths:
            menu.addAction(_("ctx_properties"), self.show_properties)
        return menu

    def _show_shell_menu(self, paths: list[str], gpos) -> bool:
        """選択ファイルの Windows シェルコンテキストメニューを表示。成功で True。"""
        from app import shell_menu
        ok = shell_menu.show_shell_context_menu(
            int(self.winId()), paths, gpos.x(), gpos.y())
        if not ok:
            self.notify("error", _("shell_menu_fail"))
        return ok

    def _active_view(self):
        """アクティブペインの現在表示中ビュー（詳細 or サムネ）。"""
        pane = self._active_pane
        return pane.icon_view if pane.view_mode == "thumbnails" else pane.table

    def _add_open_with_menu(self, menu: QMenu, paths: list[str]) -> None:
        """「ここで開く」系（ターミナル/PowerShell/VS Code/場所）。"""
        dirs = [p for p in paths if Path(p).is_dir()]
        # フォルダ選択時はそのフォルダ、ファイル選択時は親フォルダを対象に
        target = dirs[0] if dirs else str(Path(paths[0]).parent)
        sub = menu.addMenu(_("ctx_open_with"))
        sub.addAction(_("ctx_terminal"),
                      lambda: self._open_terminal(target))
        sub.addAction("PowerShell",
                      lambda: self._open_in(["powershell.exe"], target))
        sub.addAction("VS Code",
                      lambda: self._open_in(["code"], target, shell=True))
        sub.addAction(_("ctx_explorer"),
                      lambda: self._open_in(["explorer.exe"], target))

    def _open_terminal(self, directory: str) -> None:
        """Windows Terminal があれば優先、なければ cmd で開く。"""
        import subprocess
        try:
            subprocess.Popen(["wt.exe", "-d", directory])  # noqa: S603,S607
        except OSError:
            try:
                subprocess.Popen(["cmd.exe"], cwd=directory)  # noqa: S603,S607
            except OSError as e:
                QMessageBox.warning(self, _("dlg_terminal_fail"),
                                    _("dlg_terminal_fail_msg").format(err=e))

    def _open_in(self, cmd: list[str], directory: str, shell: bool = False) -> None:
        import subprocess
        try:
            if cmd[-1] == "code":  # VS Code は対象パスを引数で渡す
                subprocess.Popen([*cmd, directory], shell=shell)  # noqa: S603
            else:
                subprocess.Popen([*cmd, directory], cwd=directory, shell=shell)  # noqa: S603
        except OSError as e:
            QMessageBox.warning(self, _("dlg_open_app_fail"),
                                _("dlg_terminal_fail_msg").format(err=e))

    def _copy_paths_to_clipboard(self, paths: list[str]) -> None:
        clip = QApplication.clipboard()
        if clip:
            clip.setText("\n".join(paths))
            self.notify("completion", _("copied_n").format(n=len(paths)))

    def _open_selected(self) -> None:
        """Enter キー: 選択中の項目を開く/実行（ダブルクリックと同等）。"""
        paths = self.selected_paths()
        if paths:
            self._open_paths(paths)

    def _open_paths(self, paths: list[str]) -> None:
        for p in paths[:5]:  # 誤爆防止に上限
            if Path(p).is_dir():
                self.navigate(p)
                break
            self._open_file(p)

    # ---- ファイル操作 ----
    def _set_clipboard(self, mode: str) -> None:
        paths = self.selected_paths()
        if paths:
            # システムクリップボードへ（エクスプローラーと相互運用）
            from app import clipboard_files
            clipboard_files.set_files(paths, move=(mode == "cut"))
            self._clipboard = (mode, paths)  # 後方互換（内部参照用）
            verb = _("clip_copied" if mode == "copy" else "clip_cut")
            self.notify("completion", _("clipped_n").format(n=len(paths), verb=verb))

    def paste_clipboard(self) -> None:
        # システムクリップボードから読む（エクスプローラーでコピーした物も貼れる）
        if self._op_thread is not None:
            self.notify("warning", _("copy_busy"))
            return
        from app import clipboard_files
        got = clipboard_files.get_files()
        if got is None:
            return
        paths, move = got
        from app.gui.conflict_dialog import make_resolver
        from app.engine.file_ops import build_plan
        plan = build_plan(paths, self.current_path, make_resolver(self))
        if not plan:  # None=中止 / 空=全スキップ
            return
        # move の貼り付けはコピー元クリップボードを完了後にクリアする
        self._start_copy_operation(
            plan, "move" if move else "copy", clear_clipboard=move)

    def _on_files_dropped(self, paths: list, dest: str, copy: bool) -> None:
        """D&D: 既定は移動、Ctrl押下でコピー。どちらも Undo 可（非同期実行）。"""
        if self._op_thread is not None:
            self.notify("warning", _("copy_busy"))
            return
        from app.gui.conflict_dialog import make_resolver
        from app.engine.file_ops import build_plan
        resolver = make_resolver(self)
        if copy:
            # 同フォルダへのコピーは「複製」なので衝突ダイアログを出さず自動で
            # (2) 付きの名前にする。別フォルダは従来の衝突解決。
            dest_norm = str(Path(dest))
            same = [p for p in paths if str(Path(p).parent) == dest_norm]
            cross = [p for p in paths if str(Path(p).parent) != dest_norm]
            plan = (build_plan(same, dest, None) or [])
            cross_plan = build_plan(cross, dest, resolver)
            if cross_plan is None:  # cross 側で中止
                return
            plan += cross_plan
        else:
            plan = build_plan(paths, dest, resolver)
            if plan is None:
                return
        self._start_copy_operation(plan, "copy" if copy else "move")

    # ---- 非同期ファイル操作（コピー/移動/削除/Undo、進捗バー付き） ----
    def _start_op_worker(self, worker, label_key: str, on_finished,
                         cancellable: bool = True) -> None:
        """ワーカーを QThread に載せて開始し、下部に進捗を表示する共通処理。

        呼び出し側は事前に self._op_thread が None であることを確認する。
        worker は progress(done, total, name) / finished(result, error) を持つこと。
        """
        self._op_label_key = label_key
        self._op_cancellable = cancellable
        self._op_cancelled = False
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        thread.finished.connect(worker.deleteLater)
        worker.progress.connect(self._update_progress)
        worker.finished.connect(on_finished)
        self._op_worker = worker
        self._op_thread = thread
        thread.start()
        # 一瞬で終わる操作のちらつきを避け、200ms 後にまだ実行中なら表示する。
        QTimer.singleShot(200, self, self._maybe_show_progress)

    def _finish_op_thread(self) -> None:
        """完了シグナル受信後のスレッド合流と進捗 UI の後片付け。"""
        thread = self._op_thread
        if thread is None:
            return

        def cleanup() -> None:
            if self._op_thread is not thread:
                return
            thread.deleteLater()
            self._op_thread = None
            self._op_worker = None
            self.progress_label.hide()
            self.progress_bar.hide()
            self.cancel_btn.hide()
            if self._op_close_pending:
                self._op_close_pending = False
                QTimer.singleShot(0, self.close)

        if thread.isFinished():
            QTimer.singleShot(0, cleanup)
        else:
            thread.finished.connect(cleanup)
            thread.quit()

    def _start_copy_operation(self, plan: list, kind: str,
                              clear_clipboard: bool = False) -> None:
        """build_plan の計画をワーカースレッドで実行し、下部に進捗を表示する。

        総バイト数の算出もワーカー側で行う（GUI で os.walk すると大量
        ファイル時に進捗バーが出る前に固まるため）。
        """
        if not plan:
            return
        if self._op_thread is not None:
            self.notify("warning", _("copy_busy"))
            return
        from app.gui.copy_worker import CopyWorker
        self._copy_kind = kind
        self._copy_clear_clipboard = clear_clipboard
        label_key = "move_progress" if kind == "move" else "copy_progress"
        self._start_op_worker(CopyWorker(self.file_ops, plan, kind),
                              label_key, self._on_copy_finished)

    def _maybe_show_progress(self) -> None:
        if self._op_worker is not None:  # まだ実行中
            self.progress_label.show()
            self.progress_bar.show()
            if self._op_cancellable:
                self.cancel_btn.show()

    def _update_progress(self, done: int, total: int, name: str) -> None:
        if self._op_worker is None:
            return
        if total > 0:
            self.progress_bar.setRange(0, 1000)
            self.progress_bar.setValue(min(1000, int(done / total * 1000)))
            self.progress_bar.setFormat("%p%")
        else:
            self.progress_bar.setRange(0, 0)  # 不定（総量不明・同一ドライブ移動など）
        self.progress_label.setText(_(self._op_label_key).format(name=name))

    def _cancel_copy_operation(self) -> None:
        worker = self._op_worker
        if worker is not None and hasattr(worker, "cancel"):
            self._op_cancelled = True
            worker.cancel()

    def _on_copy_finished(self, record, error) -> None:
        self._finish_op_thread()

        if record is not None and record.pairs:
            self.file_ops.add_record(record)
            if self._copy_clear_clipboard:
                from app import clipboard_files
                clipboard_files.clear()
                self._clipboard = None
        self.refresh()

        if error:
            QMessageBox.critical(self, _("dlg_paste_fail"), str(error))
            return
        if self._op_cancelled:
            self.notify("warning", _("copy_cancelled"))
        else:
            verb = _("kind_move" if self._copy_kind == "move"
                     else "kind_copy")
            n = len(record.pairs) if record is not None else 0
            self.notify("completion", _("copy_done").format(n=n, verb=verb))

    def _on_native_drop(self, paths: list, dest: str, gx: int, gy: int) -> None:
        """右ドラッグ: Windows ネイティブの「ここに解凍/コピー/移動…」を表示。

        未対応・失敗時は Fibro の簡易メニュー（ここにコピー/移動）へフォールバック。
        """
        from app import shell_menu
        if shell_menu.is_supported() and shell_menu.show_drag_drop_menu(
                int(self.winId()), paths, dest, gx, gy):
            return
        # フォールバック: 自前メニュー（Undo 可能な既存操作を流用）
        from PySide6.QtCore import QPoint
        menu = QMenu(self)
        name = Path(dest).name or dest
        menu.addAction(_("ctx_here_copy").format(name=name),
                       lambda: self._on_files_dropped(paths, dest, True))
        menu.addAction(_("ctx_here_move").format(name=name),
                       lambda: self._on_files_dropped(paths, dest, False))
        menu.addSeparator()
        menu.addAction(_("ctx_cancel"))
        menu.exec(QPoint(gx, gy))

    def delete_selected(self) -> None:
        paths = self.selected_paths()
        if not paths:
            return
        if self._op_thread is not None:
            self.notify("warning", _("copy_busy"))
            return
        names = "\n".join(Path(p).name for p in paths[:10])
        if len(paths) > 10:
            names += f"\n… 他{len(paths) - 10}件"
        answer = QMessageBox.question(
            self, _("dlg_trash_title"),
            _("dlg_trash_msg").format(n=len(paths), names=names))
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_delete_operation(paths, permanent=False)

    def delete_selected_permanent(self) -> None:
        """Shift+Delete: ゴミ箱を経由せず完全削除（元に戻せない）。"""
        paths = self.selected_paths()
        if not paths:
            return
        if self._op_thread is not None:
            self.notify("warning", _("copy_busy"))
            return
        names = "\n".join(Path(p).name for p in paths[:10])
        if len(paths) > 10:
            names += f"\n… 他{len(paths) - 10}件"
        answer = QMessageBox.warning(
            self, _("dlg_delete_title"),
            _("dlg_delete_msg").format(n=len(paths), names=names),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_delete_operation(paths, permanent=True)

    def _start_delete_operation(self, paths: list, permanent: bool) -> None:
        """削除をワーカースレッドで実行する（件数ベースの進捗・キャンセル可能）。

        send2trash / rmtree は大量選択やネットワークドライブで数秒かかる
        ことがあり、GUI スレッドで回すと固まるため CopyWorker と同じ
        パターンで非同期化する。
        """
        if self._op_thread is not None:
            self.notify("warning", _("copy_busy"))
            return
        from app.gui.op_workers import DeleteWorker
        self._delete_permanent = permanent
        label_key = "delete_progress" if permanent else "trash_progress"
        self._start_op_worker(DeleteWorker(self.file_ops, paths, permanent),
                              label_key, self._on_delete_finished)

    def _on_delete_finished(self, record, error) -> None:
        self._finish_op_thread()
        # ゴミ箱移動は従来どおり履歴へ（完全削除は元に戻せないため積まない）
        if record is not None and record.pairs and not self._delete_permanent:
            self.file_ops.add_record(record)
        if error:
            key = "dlg_delete_fail" if self._delete_permanent else "dlg_trash_fail"
            QMessageBox.critical(self, _(key), str(error))
            return
        if self._op_cancelled:
            self.notify("warning", _("copy_cancelled"))
            return
        n = len(record.pairs) if record is not None else 0
        key = "deleted_n" if self._delete_permanent else "trashed_n"
        self.notify("completion", _(key).format(n=n))

    def show_properties(self) -> None:
        paths = self.selected_paths()
        if paths:
            from app.gui.properties_dialog import PropertiesDialog
            PropertiesDialog(paths[0], self).exec()

    # ---- 通知（トースト） ----
    def notify(self, kind: str, message: str) -> None:
        """トースト通知。kind: "status" | "completion" | "warning" | "error"。

        操作の完了・失敗・警告はこちらへ。件数表示など受動的な情報は
        従来どおり statusBar().showMessage を使う。
        """
        if not hasattr(self, "_toaster"):
            from app.gui.toast import ToastManager
            self._toaster = ToastManager(self)
        self._toaster.show_toast(kind, message)

    # ---- 新規作成 ----
    def _unique_path(self, name: str) -> Path:
        """カレント直下で衝突しない名前にして返す（… (2) を付与）。"""
        base = Path(self.current_path) / name
        if not base.exists():
            return base
        stem, suffix = base.stem, base.suffix
        i = 2
        while True:
            candidate = base.with_name(f"{stem} ({i}){suffix}")
            if not candidate.exists():
                return candidate
            i += 1

    def new_folder(self) -> None:
        name, ok = QInputDialog.getText(
            self, _("dlg_new_folder_title"), _("dlg_new_folder_label"),
            text=_("dlg_new_folder_default"))
        name = name.strip()
        if not ok or not name:
            return
        target = self._unique_path(name)
        try:
            target.mkdir()
        except OSError as e:
            QMessageBox.critical(self, _("dlg_create_fail"), str(e))
            return
        # QFileSystemModel はカレントを監視しており作成は自動で一覧へ反映される。
        # 重い全再スキャン（refresh の setRootPath 往復）は避け、反映後に選択する。
        QTimer.singleShot(0, self, lambda n=target.name: self._select_by_name(n))

    def new_text_file(self) -> None:
        name, ok = QInputDialog.getText(
            self, _("dlg_new_text_title"), _("dlg_new_text_label"),
            text=_("dlg_new_text_default"))
        name = name.strip()
        if not ok or not name:
            return
        self._create_file(name, "")

    def _create_file(self, name: str, content: str) -> None:
        target = self._unique_path(name)
        try:
            target.write_text(content, encoding="utf-8")
        except OSError as e:
            QMessageBox.critical(self, _("dlg_create_fail"), str(e))
            return
        # 監視中のモデルが自動反映するため全再スキャンは不要。反映後に選択。
        QTimer.singleShot(0, self, lambda n=target.name: self._select_by_name(n))

    def _add_shellnew_actions(self, menu: QMenu) -> bool:
        """Windows の ShellNew 登録型をメニューに展開。1件でも出せたら True。"""
        from app import shellnew
        items = shellnew.list_new_items()
        if not items:
            return False
        provider = QFileIconProvider()
        for item in items:
            action = menu.addAction(
                item["label"],
                lambda checked=False, it=item: self._new_shellnew(it))
            icon = provider.icon(QFileInfo(f"x{item['ext']}"))
            if not icon.isNull():
                action.setIcon(icon)
        return True

    def _new_shellnew(self, item: dict) -> None:
        """ShellNew 型を Windows 風に「新しい <型名>.<拡張子>」で即作成し選択。"""
        from app import shellnew
        target = self._unique_path(f"新しい {item['label']}{item['ext']}")
        try:
            shellnew.create_item(item, str(self.current_path), target.stem)
        except OSError as e:
            QMessageBox.critical(self, _("dlg_create_fail"), str(e))
            return
        QTimer.singleShot(0, self, lambda n=target.name: self._select_by_name(n))

    def _template_dir(self) -> Path:
        return CONFIG_DIR / "templates"

    def _add_template_actions(self, menu: QMenu) -> None:
        """config/templates/ 内の雛形ファイルをメニューに展開。"""
        tdir = self._template_dir()
        try:
            templates = sorted(p for p in tdir.iterdir() if p.is_file())
        except OSError:
            templates = []
        if not templates:
            return
        menu.addSeparator()
        for tpl in templates:
            menu.addAction(
                _("tpl_label").format(name=tpl.name),
                lambda checked=False, t=tpl: self._new_from_template(t))

    def _new_from_template(self, template: Path) -> None:
        name, ok = QInputDialog.getText(
            self, _("dlg_new_tpl_title"), _("dlg_new_tpl_label"),
            text=template.name)
        name = name.strip()
        if not ok or not name:
            return
        try:
            content = template.read_text(encoding="utf-8")
        except OSError:
            content = ""
        self._create_file(name, content)

    def _select_by_name(self, name: str) -> None:
        """カレント直下の名前を選択してフォーカス（作成直後のハイライト用）。"""
        path = str(Path(self.current_path) / name)
        idx = self.list_model.index(path)
        if not idx.isValid():
            return
        proxy_idx = self.proxy.mapFromSource(idx)
        sel_model = self.table.selectionModel()
        if proxy_idx.isValid() and sel_model:
            # Rows なしの ClearAndSelect だと名前列のみハイライトされる
            sel_model.select(
                proxy_idx,
                QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows)
            sel_model.setCurrentIndex(
                proxy_idx, QItemSelectionModel.SelectionFlag.NoUpdate)

    # ---- 選択操作 ----
    def select_all(self) -> None:
        self.table.selectAll()

    def invert_selection(self) -> None:
        sel_model = self.table.selectionModel()
        if not sel_model:
            return
        root = self.table.rootIndex()
        selected = {i.row() for i in sel_model.selectedRows(0)}
        sel_model.clearSelection()
        for row in range(self.proxy.rowCount(root)):
            if row not in selected:
                idx = self.proxy.index(row, 0, root)
                sel_model.select(
                    idx, QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows)

    def select_by_pattern(self) -> None:
        """ワイルドカード（例 *.png）でカレント直下を一括選択。"""
        import fnmatch
        pattern, ok = QInputDialog.getText(
            self, _("dlg_pattern_title"), _("dlg_pattern_label"), text="*.*")
        pattern = pattern.strip()
        if not ok or not pattern:
            return
        sel_model = self.table.selectionModel()
        if not sel_model:
            return
        root = self.table.rootIndex()
        sel_model.clearSelection()
        matched = 0
        for row in range(self.proxy.rowCount(root)):
            idx = self.proxy.index(row, 0, root)
            name = str(idx.data() or "")
            if fnmatch.fnmatch(name.lower(), pattern.lower()):
                sel_model.select(
                    idx, QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows)
                matched += 1
        self.statusBar().showMessage(_("selected_n").format(n=matched), 3000)

    def _copy_selected_paths(self) -> None:
        """Ctrl+Shift+C: 選択中のフルパスをクリップボードへ。"""
        paths = self.selected_paths()
        if paths:
            self._copy_paths_to_clipboard(paths)

    # ---- 設定 ----
    def _set_initial_directory(self) -> None:
        """初期ディレクトリをユーザーが選択して保存。"""
        from PySide6.QtWidgets import QFileDialog
        path = QFileDialog.getExistingDirectory(
            self, _("dlg_initial_dir_title"), self.theme_manager.get("initial_dir", "C:\\"))
        if path:
            self.theme_manager.set("initial_dir", path)
            self.navigate(path)
            self.notify("completion", _("initial_dir_set").format(path=path))

    # ---- その他操作 ----
    def refresh(self) -> None:
        """一覧を再読み込み（モデルのキャッシュを更新）。"""
        path = self.current_path
        # navigate と同様、再ロード中の逐次ソートを止め、完了後に一括ソートする。
        # 読み込みバーも開始する（150ms を越えれば表示、越えなければ出ない）。
        self._active_pane.begin_population()
        self._active_pane.begin_loading()
        self.list_model.setRootPath("")
        self.list_model.setRootPath(path)
        self._active_pane.set_root_index(
            self.proxy.mapFromSource(self.list_model.index(path)))

    def _is_dark(self) -> bool:
        """現在テーマが暗色系かどうか（テーマはプロジェクト範囲設定）。"""
        theme = self.project_settings.get("theme", "light")
        return THEME_META.get(theme, THEME_META["light"])["is_dark"]

    def _show_help_menu(self) -> None:
        """? ボタン: ヘルプ項目をポップアップメニューで表示。"""
        menu = QMenu(self)
        menu.addAction(_("menu_report_bug"), self._report_bug)
        menu.addSeparator()
        menu.addAction(_("menu_about"), self._show_about)
        pos = self.help_btn.mapToGlobal(self.help_btn.rect().bottomLeft())
        menu.exec(pos)

    def _show_shortcuts(self) -> None:
        """⌘ ボタン: ショートカット一覧を参照専用ポップアップで表示。"""
        dialog = QDialog(self)
        dialog.setWindowTitle(_("shortcuts_title"))
        # 枠（タイトルバー＋×ボタン）なし。設定／ヘルプのメニューと同様に
        # 外側クリックで自動的に閉じる。
        dialog.setWindowFlags(Qt.WindowType.Popup)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(10)

        for category, items in SHORTCUTS:
            heading = QLabel(_(category))
            heading.setStyleSheet("font-weight: 600;")
            outer.addWidget(heading)
            grid = QGridLayout()
            grid.setContentsMargins(8, 0, 0, 0)
            grid.setHorizontalSpacing(18)
            grid.setVerticalSpacing(3)
            for row, (key, label) in enumerate(items):
                key_label = QLabel(key)
                key_label.setStyleSheet("color: palette(highlight);")
                grid.addWidget(key_label, row, 0)
                grid.addWidget(QLabel(_(label)), row, 1)
            grid.setColumnStretch(1, 1)
            outer.addLayout(grid)

        # ボタン直下に配置
        btn_pos = self.shortcuts_btn.mapToGlobal(
            self.shortcuts_btn.rect().bottomLeft())
        dialog.adjustSize()
        dialog.move(btn_pos.x() - dialog.width()
                    + self.shortcuts_btn.width(), btn_pos.y() + 4)
        dialog.show()

    def _on_theme_selected(self, theme_key: str) -> None:
        """設定メニューのテーマサブメニューから選択されたテーマを適用する。"""
        app = QApplication.instance()
        if not app:
            return
        applied = self.theme_manager.set_theme(app, theme_key)
        self.project_settings.set("theme", applied)  # プロジェクト範囲で永続化
        meta = THEME_META[applied]
        lang = self.theme_manager.get("language", "ja")
        label = meta["label_ja"] if lang == "ja" else meta["label_en"]
        self.statusBar().showMessage(label, 3000)
        self._refresh_theme_icons()

    def _refresh_theme_icons(self) -> None:
        """テーマ変更後にテーマ色依存の UI（アイコン・サイドバー）を再描画する。"""
        self.favorites.refresh()
        self.recent_sidebar.refresh()
        # 見出しのシェブロンは _update_chevron が __init__ と set_collapsed から
        # しか呼ばれず、set_collapsed は同値なら早期 return するため、テーマを
        # 切り替えても前テーマの色のまま残っていた。ボタンの有無に関わらず
        # 起きるので、4セクションすべてを描き直す。
        for section in (self.fav_section, self.recent_section,
                        self.places_section, self.tree_section):
            section.refresh_icons()
        self.project_menu_btn.setIcon(material_icon("menu"))
        self.settings_btn.setIcon(material_icon("settings"))
        self.shortcuts_btn.setIcon(material_icon("keyboard_command_key"))
        self.help_btn.setIcon(material_icon("help"))
        if self.search_panel is not None:
            self.search_panel.refresh_icons()

    def rename_single(self) -> None:
        """F2: 選択中1件をその場でリネーム（RenameExecutor 経由で Undo 可）。"""
        paths = self.selected_paths()
        if len(paths) != 1:
            if len(paths) > 1:
                self.open_rename_dialog()
            return
        old_name = Path(paths[0]).name
        new_name, ok = SingleRenameDialog.get_new_name(
            old_name, Path(paths[0]).is_dir(), self)
        new_name = new_name.strip()
        if not ok or not new_name or new_name == old_name:
            return
        if (Path(self.current_path) / new_name).exists():
            QMessageBox.warning(self, _("rename_title"),
                                _("dlg_rename_exists").format(name=new_name))
            return
        try:
            self.rename_executor.execute(
                self.current_path, [(old_name, new_name)])
            self.notify("completion",
                        _("single_rename_done").format(old=old_name, new=new_name))
        except OSError as e:
            QMessageBox.critical(self, _("dlg_rename_fail"), str(e))

    # ---- 検索 ----
    def _ensure_search_panel(self):
        """検索ドックを遅延生成（初回 Ctrl+F 時）。"""
        if self.search_panel is None:
            from app.gui.search_panel import SearchPanel
            self.search_panel = SearchPanel(settings=self.theme_manager)
            self.search_panel.workers_idle.connect(
                self._on_search_workers_idle)
            self.search_panel.file_selected.connect(
                self._on_search_file_selected)
            # リセット/暗黙リセットで IDLE に戻った直後、固定中に無視した
            # ナビゲーションぶんのルート追従を即時回復する
            self.search_panel.root_refresh_requested.connect(
                self._on_search_root_refresh)
            self.search_dock = QDockWidget(_("search_title"), self)
            self.search_dock.setWidget(self.search_panel)
            self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea,
                               self.search_dock)
            # ✕ボタンでの閉鎖を eventFilter で拾い暗黙リセットする
            self.search_dock.installEventFilter(self)
            self.search_dock.hide()
        return self.search_panel

    def _on_search_root_refresh(self) -> None:
        if self.search_panel is not None:
            self.search_panel.set_root(self.current_path)

    def toggle_search(self) -> None:
        self._ensure_search_panel()
        sp = self._main_splitter
        left_w = sp.sizes()[0]

        if self.search_dock.isVisible():
            # Ctrl+F トグルでの閉鎖 = 暗黙リセット（SEARCHING なら中断込み）
            self.search_panel.reset_results()
            self.search_dock.hide()
        else:
            self.search_panel.set_root(self.current_path)
            self.search_dock.show()
            self.search_panel.keyword_edit.setFocus()

        def _keep_left():
            total = sp.size().width()
            right_w = max(total - left_w - sp.handleWidth(), 1)
            sp.setSizes([left_w, right_w])
        QTimer.singleShot(0, self, _keep_left)

    def _restore_layout(self) -> None:
        layout = self.theme_manager.get("layout", {})
        if not isinstance(layout, dict):
            return
        if sizes := layout.get("main_splitter"):
            self._main_splitter.setSizes([int(s) for s in sizes])
        if sizes := layout.get("left_splitter"):
            self._left_splitter.setSizes([int(s) for s in sizes])
        if collapsed := layout.get("left_collapsed"):
            # zip は短い方に合わせて停止するため、旧 settings.json（3要素:
            # fav/recent/tree）でもエラーにならない。アップグレード直後の一度だけ
            # 旧3要素目が places に適用され tree が既定になるが、次回保存で4要素に
            # 是正される（クラッシュ回避を優先した許容挙動）。
            sections = (self.fav_section, self.recent_section,
                        self.places_section, self.tree_section)
            for sec, c in zip(sections, collapsed):
                sec.set_collapsed(bool(c))
        if sizes := layout.get("pane_splitter"):
            self.pane_splitter.setSizes([int(s) for s in sizes])
        if geo := layout.get("window"):
            try:
                self.setGeometry(*[int(v) for v in geo])
            except (TypeError, ValueError):
                pass

    def _align_section_headers(self) -> None:
        """サイドバー見出しの高さをタブ行の実高さに合わせる。"""
        h = self.tab_bar.sizeHint().height()
        if h <= 0:
            return
        for sec in (self.fav_section, self.recent_section,
                    self.places_section, self.tree_section):
            sec.set_header_height(h)

    def _save_layout(self) -> None:
        g = self.geometry()
        self.theme_manager.set("layout", {
            "main_splitter": self._main_splitter.sizes(),
            "left_splitter": self._left_splitter.sizes(),
            "pane_splitter": self.pane_splitter.sizes(),
            "left_collapsed": [
                self.fav_section.is_collapsed(),
                self.recent_section.is_collapsed(),
                self.places_section.is_collapsed(),
                self.tree_section.is_collapsed(),
            ],
            "window": [g.x(), g.y(), g.width(), g.height()],
        })

    def _save_tabs(self) -> None:
        """開いているタブ一覧をアクティブプロジェクトの設定へ保存する。"""
        self.project_settings.set(
            "tabs", [p.current_path for p in self._tabs if p.current_path])

    def _save_columns(self) -> None:
        state = self._current_primary().header.saveState()
        self.theme_manager.set("columns", state.toBase64().data().decode())

    def showEvent(self, event) -> None:  # noqa: N802 — Qt API
        """再表示のたびにアプリ全体のイベントフィルタを張り直す。

        closeEvent でフィルタを外すため、閉じた後に再び表示すると
        Ctrl+Tab / Ctrl+Shift+Tab がエラーも出さずに効かなくなる
        （handle_remote_open は非表示なら show() する）。今は閉じれば
        プロセスも終わるので到達しないが、トレイ常駐・複数ウィンドウなど
        「閉じても常駐する」選択肢を入れた瞬間に壊れ、壊れ方が静かなので
        1 行で先に塞いでおく。installEventFilter は同一オブジェクトの
        既存エントリを取り除いてから積み直すので、重ね掛けにはならない。
        """
        super().showEvent(event)
        app = QApplication.instance()
        if app:
            app.installEventFilter(self)

    def closeEvent(self, event) -> None:  # noqa: N802 — Qt API
        if self._op_thread is not None:
            event.ignore()
            if not self._op_close_pending:
                self._op_close_pending = True
                worker = self._op_worker
                if (self._op_cancellable and worker is not None
                        and hasattr(worker, "cancel")):
                    worker.cancel()
                self._op_thread.quit()
            return

        if (self.search_panel is not None
                and self.search_panel.has_workers):
            event.ignore()
            if not self._search_close_pending:
                self._search_close_pending = True
                self.search_panel.cancel_search()
            return

        # 走行中のワーカーからの通知を止める（結果は破棄されるウィンドウ宛）。
        self._jobs.stop_all()
        self._save_tabs()
        self._save_columns()
        self._save_layout()
        if self.search_panel is not None:
            self.search_panel.cancel_search()
        # __init__ でアプリ全体に張ったフィルタを外す。外さないとウィンドウが
        # 破棄されても QApplication がこのインスタンスを掴んだままになり、
        # 生存ウィンドウ数に比例してイベント処理が重くなる（O(N^2) 劣化）。
        app = QApplication.instance()
        if app:
            app.removeEventFilter(self)
        super().closeEvent(event)

    def _on_search_workers_idle(self) -> None:
        if self._search_close_pending:
            self._search_close_pending = False
            QTimer.singleShot(0, self.close)

    # ---- リネーム / Undo ----
    def open_rename_dialog(self) -> None:
        paths = self.selected_paths()
        if not paths:
            QMessageBox.information(
                self, _("dlg_rename_select"), _("dlg_rename_select_msg"))
            return
        directory = self.current_path
        selected = [Path(p).name for p in paths]
        try:
            existing = {e.name for e in os.scandir(directory)}
        except OSError:
            existing = set(selected)
        from app.gui.rename_dialog import RenameDialog
        dialog = RenameDialog(directory, selected, existing,
                              self.rename_executor, self,
                              preset_store=self.preset_store)
        if dialog.exec():
            self.notify("completion", _("rename_done"))

    def undo_last(self) -> None:
        if self.rename_executor.can_undo:
            try:
                record = self.rename_executor.undo()
                self.notify("completion",
                            _("undo_rename_done").format(n=len(record.mapping)))
            except (OSError, RuntimeError) as e:
                QMessageBox.critical(self, _("undo_failed"), str(e))
        elif self.file_ops.can_undo:
            # 大きな移動/コピーの取り消しは進めるときと同じだけ時間がかかる
            # ため、ワーカースレッドで実行する（履歴からの除去は成功後）。
            if self._op_thread is not None:
                self.notify("warning", _("copy_busy"))
                return
            record = self.file_ops.peek_undo()
            if record is None:
                self.notify("status", _("undo_none"))
                return
            from app.gui.op_workers import UndoWorker
            self._start_op_worker(UndoWorker(record), "undo_progress",
                                  self._on_undo_finished, cancellable=False)
        else:
            self.notify("status", _("undo_none"))

    def _on_undo_finished(self, record, error) -> None:
        self._finish_op_thread()
        if error:
            # 失敗時は履歴に残す（部分的に戻っていても再試行の余地を残す）
            QMessageBox.critical(self, _("undo_failed"), str(error))
            return
        self.file_ops.discard_record(record)
        kind = _("kind_move" if record.kind == "move" else "kind_copy")
        self.notify("completion",
                    _("undo_move_done").format(kind=kind, n=len(record.pairs)))
