"""主窗口 - Fluent Design 简洁框架"""
from ctypes.wintypes import MSG
import pywintypes
import win32con
import win32gui

from qfluentwidgets import FluentWindow, NavigationItemPosition, FluentIcon, setTheme, Theme
from PySide6.QtCore import QSize, Signal, QTimer
from PySide6.QtWidgets import QApplication
from ui.task_guard import can_start, set_task_ready
from .config import APP_NAME, APP_VERSION, NAVIGATION_CONFIG, WINDOW_CONFIG, THEME_CONFIG
from ui.components.log_manager import LogManager
from core.preset_manager import PresetManager


class MainWindow(FluentWindow):
    """主窗口 - Fluent Design"""

    # 预设变更信号
    presets_changed = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")

        # 应用窗口配置
        self.resize(WINDOW_CONFIG["width"], WINDOW_CONFIG["height"])
        self.setMinimumSize(WINDOW_CONFIG["min_width"], WINDOW_CONFIG["min_height"])

        # 设置主题
        theme = Theme.LIGHT if THEME_CONFIG["theme"] == "light" else Theme.DARK
        setTheme(theme)
        # Native Qt dialogs and tables must use the same palette as Fluent widgets.
        from PySide6.QtGui import QPalette, QColor
        app = QApplication.instance()
        palette = app.style().standardPalette()
        if theme == Theme.DARK:
            colors = {"Window": "#202020", "WindowText": "#eeeeee",
                      "Base": "#2b2b2b", "AlternateBase": "#323232",
                      "Text": "#eeeeee", "Button": "#333333", "ButtonText": "#eeeeee",
                      "Mid": "#555555", "Highlight": "#285361", "HighlightedText": "#ffffff",
                      "ToolTipBase": "#333333", "ToolTipText": "#eeeeee",
                      "Link": "#66c5dd", "PlaceholderText": "#aaaaaa"}
            for role, color in colors.items():
                palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
            for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
                palette.setColor(QPalette.Disabled, role, QColor("#999999"))
        else:
            # Windows standardPalette may use a beige system background rather
            # than the light Fluent surface used by the rest of the application.
            colors = {"Window": "#f5f5f5", "WindowText": "#202020",
                      "Base": "#ffffff", "AlternateBase": "#f5f5f5",
                      "Text": "#202020", "Button": "#fafafa", "ButtonText": "#202020",
                      "Mid": "#d8d8d8", "Highlight": "#dceffc", "HighlightedText": "#202020",
                      "ToolTipBase": "#ffffff", "ToolTipText": "#202020",
                      "Link": "#176b8b", "PlaceholderText": "#777777"}
            for role, color in colors.items():
                palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
            for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
                palette.setColor(QPalette.Disabled, role, QColor("#888888"))
        app.setPalette(palette)
        app.setStyleSheet(app.styleSheet() + "\nQDialog, QMessageBox { color: palette(window-text); background: palette(window); }\n"
                          "QTableWidget, QTreeWidget, QListWidget, QTextBrowser { color: palette(text); background: palette(base); }\n"
                          "QHeaderView::section { color: palette(button-text); background: palette(button); }\n")

        # 通过 Fluent 的开关禁用云母，避免背景仍透明、showEvent 再次启用系统背景。
        self.setMicaEffectEnabled(False)

        # 创建中央日志管理器
        self.log_manager = LogManager()

        # 优化导航栏
        self._optimize_navigation()

        # 初始化页面
        self._registered_hotkeys = set()
        self._closing = False
        self._write_blocked = False
        self._init_pages()

    def _hotkey_page(self):
        # 后台任务优先于当前页面，切页后仍能停止或恢复原任务。
        if self.repo_page.cleaning_thread is not None or self.repo_page.stop_btn.isEnabled():
            return self.repo_page
        if self.shop_page.shop_thread is not None or self.shop_page.stop_btn.isEnabled():
            return self.shop_page
        page = self.stackedWidget.currentWidget()
        return page if page in (self.shop_page, self.repo_page) else None

    @property
    def _repo_hotkeys(self):
        """当前路由至仓库的快捷键。"""
        return self._registered_hotkeys if self._hotkey_page() is self.repo_page else frozenset()

    def _sync_repo_hotkeys(self):
        page = self._hotkey_page()
        hwnd = int(self.winId())
        for key in (win32con.VK_F11, win32con.VK_F10):
            needed = page is not None
            if key != win32con.VK_F11:
                needed = needed and win32con.VK_F11 in self._registered_hotkeys and not self._write_blocked
            if needed and key not in self._registered_hotkeys:
                try:
                    win32gui.RegisterHotKey(hwnd, key, 0x4000, key)  # MOD_NOREPEAT
                    self._registered_hotkeys.add(key)
                except pywintypes.error:
                    label = f"F{key - win32con.VK_F1 + 1}"
                    if key == win32con.VK_F11:
                        page._on_log("F11 注册失败，已禁止自动化。释放该快捷键后点击重试。", "ERROR")
                    else:
                        page._on_log(f"{label} 全局快捷键注册失败，请使用页面按钮。", "WARNING")
            elif not needed and key in self._registered_hotkeys:
                self._unregister_hotkey(key)

        if page is not None:
            missing = win32con.VK_F11 not in self._registered_hotkeys
            retry = page.stop_retry_btn
            if missing:
                if self.shop_page.shop_thread is not None:
                    self.shop_page._stop_shopping()
                if self.repo_page.cleaning_thread is not None:
                    self.repo_page._stop_cleaning()
                set_task_ready(page, False)
            elif not retry.isHidden() and can_start(page) and not page.stop_btn.isEnabled():
                set_task_ready(page, page.ocr_engine is not None)
            retry.setVisible(missing)

    def _unregister_hotkey(self, key):
        try:
            win32gui.UnregisterHotKey(int(self.winId()), key)
        except pywintypes.error:
            self.log_manager.log("快捷键注销失败，请检查系统快捷键。", "WARNING")
        self._registered_hotkeys.discard(key)

    def nativeEvent(self, event_type, message):
        msg = MSG.from_address(int(message))
        if msg.message == win32con.WM_HOTKEY and msg.wParam in getattr(self, "_registered_hotkeys", ()):
            page = self._hotkey_page()
            if page is None:
                return True, 0
            if msg.wParam == win32con.VK_F11:
                if page is self.shop_page:
                    page._on_stop_shortcut()
                elif page.stop_btn.isEnabled():
                    page._stop_cleaning()
            elif not can_start(page) or QApplication.activeModalWidget() is not None:
                return True, 0
            elif msg.wParam == win32con.VK_F10:
                page._on_start_shortcut()
            return True, 0
        return super().nativeEvent(event_type, message)

    def _optimize_navigation(self):
        """优化导航栏配置"""
        # 禁用毛玻璃效果，防止跟随系统主题变化
        self.navigationInterface.setAcrylicEnabled(False)

    def _init_pages(self):
        """初始化页面"""
        from .pages import ShopPage, RepoPage, SavePage, SettingsPage, AboutPage

        # 首次运行保留共享模式；旧版筛选不含分级，配装使用独立评分库。
        self.shop_preset_manager, self.repo_preset_manager = PresetManager.for_pages()
        self.preset_manager = self.repo_preset_manager
        self.loadout_preset_manager = PresetManager.for_loadout(
            self.shop_preset_manager, self.repo_preset_manager)

        # 商店筛选
        self.shop_page = ShopPage(log_manager=self.log_manager, preset_manager=self.shop_preset_manager)
        self.addSubInterface(
            self.shop_page,
            FluentIcon.SHOPPING_CART,
            "商店筛选",
            NavigationItemPosition.TOP
        )

        # 仓库清理
        self.repo_page = RepoPage(log_manager=self.log_manager, preset_manager=self.repo_preset_manager)
        self.addSubInterface(
            self.repo_page,
            FluentIcon.FOLDER,
            "仓库清理",
            NavigationItemPosition.TOP
        )

        from .pages.page_relics import RelicPage
        self.relic_page = RelicPage(self.preset_manager, 'inventory')
        self.addSubInterface(self.relic_page, FluentIcon.TILES, "遗物管理",
                             NavigationItemPosition.TOP)
        self.loadout_page = RelicPage(self.loadout_preset_manager, 'optimizer')
        self.addSubInterface(self.loadout_page, FluentIcon.ROBOT, "配装优化",
                             NavigationItemPosition.TOP)

        # 存档管理
        self.save_page = SavePage()
        self.addSubInterface(
            self.save_page,
            FluentIcon.SAVE,
            "存档管理",
            NavigationItemPosition.TOP
        )

        # 设置
        self.settings_page = SettingsPage()
        self._set_preset_targets()
        self.addSubInterface(
            self.settings_page,
            FluentIcon.SETTING,
            "设置",
            NavigationItemPosition.BOTTOM
        )

        # 关于
        self.about_page = AboutPage()
        self.addSubInterface(
            self.about_page,
            FluentIcon.INFO,
            "关于",
            NavigationItemPosition.BOTTOM
        )

        # 连接Steam路径变更信号
        self.settings_page.steam_path_changed.connect(self.save_page.update_steam_path)
        self.save_page.steam_path_selected.connect(self.settings_page.set_steam_path)

        # 连接设置变更信号 → 商店页面更新设置
        self.settings_page.settings_changed.connect(self.shop_page.update_settings)
        self.settings_page.settings_changed.connect(self.repo_page.update_settings)

        # 共享时跨页增量刷新，拆分后只更新发出信号的页面。
        self.shop_page.preset_activation_changed.connect(
            lambda mode: self._sync_activation(self.repo_page, mode))
        self.repo_page.preset_activation_changed.connect(
            lambda mode: self._sync_activation(self.shop_page, mode))
        self.shop_page.presets_modified.connect(self._on_presets_changed)
        self.repo_page.presets_modified.connect(self._on_presets_changed)
        self.shop_page.preset_updated.connect(
            lambda mode, pid: self._on_one_preset_updated(self.repo_page, mode, pid))
        self.repo_page.preset_updated.connect(
            lambda mode, pid: self._on_one_preset_updated(self.shop_page, mode, pid))
        self.shop_page.preset_list_changed.connect(
            lambda mode, pid, action: self._on_preset_list_changed(
                self.repo_page, mode, pid, action))
        self.repo_page.preset_list_changed.connect(
            lambda mode, pid, action: self._on_preset_list_changed(
                self.shop_page, mode, pid, action))

        for page in (self.repo_page, self.shop_page):
            page.stop_retry_btn.clicked.connect(self._sync_repo_hotkeys)
        self.stackedWidget.currentChanged.connect(self._sync_repo_hotkeys)
        self.repo_page.cleaning_finished.connect(self._sync_repo_hotkeys)
        self.shop_page.shopping_finished.connect(self._sync_repo_hotkeys)
        self._sync_repo_hotkeys()

    def _split_presets(self):
        if self.shop_preset_manager is not self.repo_preset_manager:
            return
        if self.repo_page.cleaning_thread is not None or self.shop_page.shop_thread is not None:
            raise ValueError("请先停止商店和仓库任务")
        shop, repo = PresetManager.for_pages(self.preset_manager.data_dir, separate=True)
        self.shop_page.preset_manager = self.shop_preset_manager = shop
        self.repo_page.preset_manager = self.repo_preset_manager = self.preset_manager = repo
        self.relic_page.presets = repo
        if self.loadout_preset_manager.scope != 'loadout':
            self.loadout_page.presets = self.loadout_preset_manager = repo
        if self.shop_page.shop_automation:
            self.shop_page.shop_automation.preset_manager = shop
        if self.repo_page.repo_cleaner:
            self.repo_page.repo_cleaner.preset_manager = repo
        self._set_preset_targets()
        self._on_presets_changed()

    def _sync_activation(self, page, mode):
        if self.shop_preset_manager is self.repo_preset_manager:
            from ui.pages.page_repo import sync_preset_activation
            sync_preset_activation(page, mode)

    def _set_preset_targets(self):
        self.settings_page.set_separate_presets(
            self.shop_preset_manager is not self.repo_preset_manager,
            independent_loadout=self.loadout_preset_manager.scope == 'loadout')

    def _on_presets_changed(self, scope=None):
        if self.loadout_preset_manager.scope != 'loadout' and (
                self.repo_preset_manager.screening_only or self.shop_preset_manager.screening_only):
            self.loadout_preset_manager = PresetManager.for_loadout(
                self.shop_preset_manager, self.repo_preset_manager)
            self.loadout_page.presets = self.loadout_preset_manager
            self._set_preset_targets()
            self.loadout_page.refresh_scoring_presets()
        if scope == 'loadout':
            self.loadout_page.refresh_scoring_presets()
            return
        source = self.sender()
        manager = getattr(source, 'preset_manager', None)
        for page in (self.shop_page, self.repo_page):
            if page is source or (manager is not None and manager is not page.preset_manager):
                continue
            if scope in (None, 'shared', page.preset_manager.scope):
                page.refresh_presets_ui()

    def _on_one_preset_updated(self, page, mode, preset_id):
        if self.shop_preset_manager is not self.repo_preset_manager:
            return
        from ui.pages.page_repo import refresh_one_preset_card
        from core.relic_scoring import normalize_scoring
        settings = (page.settings if page is self.shop_page else page._load_settings())
        refresh_one_preset_card(page, mode, preset_id,
                                normalize_scoring(settings.get('scoring'))['enabled'])

    def _on_preset_list_changed(self, page, mode, preset_id, action):
        if self.shop_preset_manager is not self.repo_preset_manager:
            return
        from ui.pages.page_repo import add_one_preset_card, remove_one_preset_card
        from core.relic_scoring import normalize_scoring
        if action == 'create':
            settings = page.settings if page is self.shop_page else page._load_settings()
            add_one_preset_card(page, mode, preset_id,
                                normalize_scoring(settings.get('scoring'))['enabled'])
        elif action == 'delete':
            remove_one_preset_card(page, mode, preset_id)

    def init_ocr_dependencies(self, engine):
        """初始化 OCR 依赖（异步加载完成后调用）"""
        if self.repo_page:
            self.repo_page.set_ocr_engine(engine)
        if self.shop_page:
            self.shop_page.set_ocr_engine(engine)

    def closeEvent(self, event):
        self._closing = True
        shop = getattr(self, "shop_page", None)
        if shop and shop.shop_thread is not None:
            event.ignore()
            shop._stop_shopping()
            QTimer.singleShot(250, self.close)
            return
        repo = getattr(self, "repo_page", None)
        if repo and repo.cleaning_thread is not None:
            event.ignore()
            repo._stop_cleaning()
            QTimer.singleShot(250, self.close)
            return
        page = getattr(self, 'loadout_page', None)
        if page is not None and page.worker is not None:
            event.ignore()
            page._stop_deep_search()
            QTimer.singleShot(250, self.close)
            return
        if page is not None:
            page.release_results()
        for key in tuple(self._registered_hotkeys):
            self._unregister_hotkey(key)
        super().closeEvent(event)
