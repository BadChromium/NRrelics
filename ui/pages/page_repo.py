"""
仓库清理页面 - 完整实现
包含预设管理、清理控制、日志显示和统计仪表盘
"""

from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel,
                               QPushButton, QComboBox, QTabWidget,
                               QScrollArea, QFrame, QSplitter, QGroupBox, QCheckBox, QLineEdit,
                               QTreeWidget, QTreeWidgetItem, QDialog, QApplication)
from PySide6.QtCore import Qt, Signal, QThread, QMimeData, QPoint, QTimer
from PySide6.QtGui import QFont, QIntValidator, QDrag, QPixmap
import win32api
import win32gui
import pywintypes
from qfluentwidgets import (CardWidget, PrimaryPushButton, PushButton,
                           ComboBox, MessageBox, InfoBar, InfoBarPosition,
                           isDarkTheme, BodyLabel)

from core.utils.storage import write_json
from ui.task_guard import can_start, page_settings, set_task_ready, task_settings, write_failed, writes_data
from core.preset_manager import commit_dedicated, set_all_active, PresetManager, PRESET_TYPE_NORMAL_WHITELIST, PRESET_TYPE_DEEPNIGHT_WHITELIST
from core.relic_scoring import normalize_scoring
from ui.components.logger_widget import LoggerWidget
from core.utils import get_user_data_path
import json
import os
from datetime import datetime

SCREENING_NOTICE = "自动筛选按原生正面词条数、必须组和黑名单例外判定，不按分数保留遗物。"

# 持久化数据文件路径
SOLD_RELICS_FILE = get_user_data_path("data/repo_sold_relics.json")
FAVORITED_RELICS_FILE = get_user_data_path("data/repo_favorited_relics.json")


def show_grades(page, settings):
    manager = getattr(page, 'preset_manager', None)
    return (getattr(manager, 'screening_only', False) is not True
            and normalize_scoring(settings.get('scoring'))['enabled'])


class DragDropContainer(QWidget):
    """支持拖放排序的容器"""
    reorder_requested = Signal(str, str)  # (source_id, target_id)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(8)

    def add_card(self, card, index=None):
        """添加卡片"""
        if card.is_general:
            # 通用预设不支持拖放
            self.layout.addWidget(card)
            return

        card.setAcceptDrops(True)

        # 使用闭包保存卡片引用
        def make_mouse_press(c):
            def handler(event):
                if event.button() == Qt.LeftButton:
                    c._drag_start_pos = event.pos()
                CardWidget.mousePressEvent(c, event)
            return handler

        def make_mouse_move(c):
            def handler(event):
                if (hasattr(c, '_drag_start_pos') and
                    event.buttons() == Qt.LeftButton):
                    distance = (event.pos() - c._drag_start_pos).manhattanLength()
                    if distance > 20:
                        mime_data = QMimeData()
                        mime_data.setText(c.preset_data["id"])
                        drag = QDrag(c)
                        drag.setMimeData(mime_data)
                        drag.exec(Qt.MoveAction)
                CardWidget.mouseMoveEvent(c, event)
            return handler

        def make_drag_enter(c):
            def handler(event):
                if event.mimeData().hasText():
                    event.acceptProposedAction()
                else:
                    event.ignore()
            return handler

        def make_drop(c):
            def handler(event):
                if event.mimeData().hasText():
                    source_id = event.mimeData().text()
                    target_id = c.preset_data["id"]
                    if source_id != target_id:
                        self.reorder_requested.emit(source_id, target_id)
                    event.acceptProposedAction()
                else:
                    event.ignore()
            return handler

        card.mousePressEvent = make_mouse_press(card)
        card.mouseMoveEvent = make_mouse_move(card)
        card.dragEnterEvent = make_drag_enter(card)
        card.dropEvent = make_drop(card)

        if index is None:
            self.layout.addWidget(card)
        else:
            self.layout.insertWidget(index, card)

    def replace_card(self, preset_id, card):
        for index in range(self.layout.count()):
            old = self.layout.itemAt(index).widget()
            if old and old.preset_data.get('id') == preset_id:
                self.layout.removeWidget(old)
                old.deleteLater()
                self.add_card(card, index)
                return True
        return False

    def remove_card(self, preset_id):
        for index in range(self.layout.count()):
            card = self.layout.itemAt(index).widget()
            if card and card.preset_data.get('id') == preset_id:
                self.layout.removeWidget(card)
                card.deleteLater()
                return True
        return False


class CleaningThread(QThread):
    """清理线程"""
    log_signal = Signal(str, str)  # (message, level)
    qualified_relic_signal = Signal(dict)  # 合格遗物信息
    result_signal = Signal(dict)
    pause_signal = Signal(str, str)

    def __init__(self, cleaner, mode, cleaning_mode, max_relics, allow_favorited, require_double):
        super().__init__()
        self.cleaner = cleaner
        self.mode = mode
        self.cleaning_mode = cleaning_mode
        self.max_relics = max_relics
        self.allow_favorited = allow_favorited
        self.require_double = require_double

    def run(self):
        """运行清理"""
        try:
            self.cleaner.start_cleaning(
                self.mode,
                self.cleaning_mode,
                self.max_relics,
                self.allow_favorited,
                self.require_double,
                log_callback=self.log_signal.emit,
                result_callback=self.result_signal.emit,
                pause_callback=self.pause_signal.emit,
                cancelled=self.isInterruptionRequested,
            )

            failure = getattr(self.cleaner, 'write_error', None)
            if isinstance(failure, str) and failure:
                return
            # 清理完成后，发送所有合格遗物信息
            for relic_info in self.cleaner.qualified_relics:
                self.qualified_relic_signal.emit(relic_info)

        except Exception as e:
            self.log_signal.emit(f"清理过程出错: {e}", "ERROR")
            self.cleaner.stop_reason = "error"


class PresetCard(CardWidget):
    """预设卡片（带词条展开功能）"""
    edit_clicked = Signal(str)  # preset_id
    delete_clicked = Signal(str)  # preset_id
    toggle_clicked = Signal(str)  # preset_id

    def __init__(self, preset_data: dict, is_general: bool = False, parent=None,
                 inherited_affixes=None, score_enabled=False):
        super().__init__(parent)
        self.preset_data = preset_data
        self.is_general = is_general
        self.inherited_affixes = (set(inherited_affixes or []) - set(preset_data.get('affixes', []))
                                  - set(preset_data.get('excluded_affixes', [])))
        self.score_enabled = score_enabled
        self.is_expanded = False

        self._init_ui()

    def _required_groups(self):
        from core.relic_matcher import _required_groups
        groups, _, valid = _required_groups(self.preset_data)
        if not valid:
            return ["无效必须词条组，请编辑修正"]
        return [
            [member + "（通用）" if member in self.inherited_affixes else member
             for member in group]
            for group in groups
        ]

    def _graded_affix(self, affix):
        if not self.score_enabled or self.preset_data.get("type") == "deepnight_blacklist":
            return affix
        tier = self.preset_data.get("affix_tiers", {}).get(affix, "secondary")
        label = {"core": "重要", "secondary": "次要", "bonus": "锦上添花",
                 "unacceptable": "不可接受", "harmful": "很伤", "negligible": "几乎无负面"}.get(tier, "次要")
        return f"【{label}】{affix}"

    @staticmethod
    def _group_summary(groups):
        rendered = []
        for group in groups:
            if isinstance(group, list):
                rendered.append("(" + " 或 ".join(str(member) for member in group) + ")")
            else:
                rendered.append("(" + str(group) + ")")
        return "；".join(rendered)

    def _init_ui(self):
        """初始化UI"""
        # 存储需要动态颜色的标签，用于主题切换时刷新
        self._theme_labels = []

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(12, 10, 12, 10)
        main_layout.setSpacing(8)

        # 顶部：预设信息和按钮
        top_layout = QHBoxLayout()
        top_layout.setSpacing(8)

        # 展开/折叠按钮
        self.expand_btn = QPushButton("▶" if not self.is_expanded else "▼")
        self.expand_btn.setFixedSize(20, 20)
        self.expand_btn.clicked.connect(self._toggle_expand)
        top_layout.addWidget(self.expand_btn)

        # 预设信息
        info_layout = QVBoxLayout()
        info_layout.setSpacing(2)

        # 名称
        groups = self._required_groups()
        name_label = QLabel(("★ " if groups else "")
                            + self.preset_data["name"])
        name_font = QFont("", 10)  # 指定字号避免-1错误
        name_font.setBold(True)
        name_label.setFont(name_font)
        name_label.setTextFormat(Qt.PlainText)
        info_layout.addWidget(name_label)

        # 词条数量
        kind = "黑名单" if self.preset_data.get("type") == "deepnight_blacklist" else "正面"
        count_text = f"{len(self.preset_data['affixes'])} 条{kind}词条"
        if self.score_enabled and self.preset_data.get("negative_tiers"):
            count_text += f" · {len(self.preset_data['negative_tiers'])} 条负面调整"
        self._count_label = QLabel(count_text)
        self._count_label.setStyleSheet("color: #888; font-size: 10pt;")
        self._theme_labels.append(self._count_label)
        info_layout.addWidget(self._count_label)
        rules = ["必须：" + self._group_summary(groups)] if groups else []
        if self.preset_data.get('blacklist_exceptions'):
            rules.append("黑名单例外：" + "、".join(self.preset_data['blacklist_exceptions']))
        if rules:
            self._requirements_label = QLabel("\n".join(rules))
            self._requirements_label.setWordWrap(True)
            self._requirements_label.setTextFormat(Qt.PlainText)
            self._requirements_label.setStyleSheet("color: #b06a00; font-size: 9pt;")
            info_layout.addWidget(self._requirements_label)

        top_layout.addLayout(info_layout)
        top_layout.addStretch()

        # 按钮
        if not self.is_general:
            # 启用/禁用复选框
            self.active_checkbox = QCheckBox("启用")
            self.active_checkbox.setChecked(self.preset_data.get("is_active", True))
            self.active_checkbox.stateChanged.connect(
                lambda: self.toggle_clicked.emit(self.preset_data["id"])
            )
            top_layout.addWidget(self.active_checkbox)

        # 编辑按钮
        edit_btn = PushButton("编辑")
        edit_btn.setFixedWidth(60)
        edit_btn.clicked.connect(lambda: self.edit_clicked.emit(self.preset_data["id"]))
        top_layout.addWidget(edit_btn)

        # 删除按钮（仅专用预设）
        if not self.is_general:
            delete_btn = PushButton("删除")
            delete_btn.setFixedWidth(60)
            delete_btn.clicked.connect(lambda: self.delete_clicked.emit(self.preset_data["id"]))
            top_layout.addWidget(delete_btn)

        main_layout.addLayout(top_layout)

        # 词条列表（可展开）
        self.affixes_widget = QWidget()
        self._affixes_layout = QVBoxLayout(self.affixes_widget)
        self._affixes_layout.setContentsMargins(24, 4, 4, 4)
        self._affixes_layout.setSpacing(2)
        self._affix_labels = []
        self._more_label = None
        self._affixes_populated = False
        self.affixes_widget.setVisible(False)
        main_layout.addWidget(self.affixes_widget)

        # 应用初始主题颜色
        self._apply_theme_colors()

    def _populate_affixes(self):
        """Create the hidden affix labels only when this card is opened."""
        self._affixes_populated = True
        groups = self._required_groups()
        group_by_affix = {}
        for index, group in enumerate(groups, 1):
            if isinstance(group, list):
                for affix in group:
                    if isinstance(affix, str):
                        group_by_affix.setdefault(affix, []).append(index)
        for affix in self.preset_data["affixes"][:20]:
            marker = (
                " ★" + "、".join(f"组{index}" for index in group_by_affix[affix])
                if affix in group_by_affix else ""
            )
            affix_label = QLabel(f"• {self._graded_affix(affix)}{marker}")
            affix_label.setFont(QFont("Segoe UI", 9))
            affix_label.setStyleSheet("color: #555;")
            affix_label.setWordWrap(True)
            self._affix_labels.append(affix_label)
            self._theme_labels.append(affix_label)
            self._affixes_layout.addWidget(affix_label)

        if len(self.preset_data["affixes"]) > 20:
            self._more_label = QLabel(f"... 还有 {len(self.preset_data['affixes']) - 20} 条")
            self._more_label.setFont(QFont("Segoe UI", 9))
            self._more_label.setStyleSheet("color: #999; font-style: italic;")
            self._theme_labels.append(self._more_label)
            self._affixes_layout.addWidget(self._more_label)
        for affix in self.preset_data["affixes"][20:]:
            if affix in group_by_affix:
                marker = " ★" + "、".join(
                    f"组{index}" for index in group_by_affix[affix]
                )
                label = QLabel(f"• {self._graded_affix(affix)}{marker}")
                label.setFont(QFont("Segoe UI", 9))
                label.setStyleSheet("color: #555;")
                label.setWordWrap(True)
                self._affix_labels.append(label)
                self._theme_labels.append(label)
                self._affixes_layout.addWidget(label)

        if self.score_enabled:
            tier_names = {"core": "重要", "secondary": "次要", "bonus": "锦上添花",
                          "unacceptable": "不可接受", "harmful": "很伤",
                          "negligible": "几乎无负面"}
            for affix, tier in self.preset_data.get("negative_tiers", {}).items():
                label = QLabel(f"• 【{tier_names.get(tier, tier)}】{affix}")
                label.setWordWrap(True)
                self._affix_labels.append(label)
                self._theme_labels.append(label)
                self._affixes_layout.addWidget(label)

        for affix in self.preset_data.get("excluded_affixes", []):
            label = QLabel(f"• 【排除通用】{affix}")
            label.setWordWrap(True)
            self._affix_labels.append(label)
            self._theme_labels.append(label)
            self._affixes_layout.addWidget(label)

        self._apply_theme_colors()

    def _apply_theme_colors(self):
        """根据当前主题更新颜色"""
        dark = isDarkTheme()

        # 展开按钮
        btn_hover_bg = "#3d3d3d" if dark else "#f0f0f0"
        btn_color = "#e0e0e0" if dark else "#333"
        self.expand_btn.setStyleSheet(f"""
            QPushButton {{
                border: none;
                background: transparent;
                font-size: 10pt;
                color: {btn_color};
            }}
            QPushButton:hover {{
                background: {btn_hover_bg};
                border-radius: 3px;
            }}
        """)

        # 词条数量标签
        count_color = "#aaaaaa" if dark else "#888"
        self._count_label.setStyleSheet(f"color: {count_color}; font-size: 10pt;")

        # 词条列表项
        affix_color = "#cccccc" if dark else "#555"
        for label in self._affix_labels:
            label.setStyleSheet(f"color: {affix_color};")

        # "...还有 N 条"
        if self._more_label is not None:
            more_color = "#888888" if dark else "#999"
            self._more_label.setStyleSheet(f"color: {more_color}; font-style: italic;")

    def _toggle_expand(self):
        """切换展开/折叠"""
        self.is_expanded = not self.is_expanded
        if self.is_expanded and not self._affixes_populated:
            self._populate_affixes()
        self.expand_btn.setText("▼" if self.is_expanded else "▶")
        self.affixes_widget.setVisible(self.is_expanded)

def sync_preset_activation(page, mode):
    """Update existing checkboxes without rebuilding cards or emitting toggles."""
    if ('normal' if page.mode_combo.currentIndex() == 0 else 'deepnight') != mode:
        return
    presets = page.preset_manager.get_dedicated_presets(mode)
    for card in page.findChildren(PresetCard):
        preset = presets.get(card.preset_data.get('id'))
        checkbox = getattr(card, 'active_checkbox', None)
        if preset is not None and checkbox is not None:
            was_blocked = checkbox.blockSignals(True)
            checkbox.setChecked(preset.get('is_active', True))
            checkbox.blockSignals(was_blocked)


def refresh_one_preset_card(page, mode, preset_id, score_enabled):
    """Replace only the edited dedicated card in the currently displayed mode."""
    if not getattr(page, '_presets_loaded', False):
        return
    shown_mode = 'normal' if page.mode_combo.currentIndex() == 0 else 'deepnight'
    if shown_mode != mode:
        return
    container = getattr(page, 'preset_container', None)
    preset = page.preset_manager.get_dedicated_presets(mode).get(preset_id)
    if container is None or preset is None:
        page._refresh_presets()
        return
    card = make_dedicated_card(page, mode, preset, score_enabled)
    if not container.replace_card(preset_id, card):
        card.deleteLater()
        page._refresh_presets()


def make_dedicated_card(page, mode, preset, score_enabled):
    general = page.preset_manager.get_general_preset(mode)
    card = PresetCard(
        preset, is_general=False,
        inherited_affixes=general.get('affixes', [])
        if general and general.get('is_active', True) else [],
        score_enabled=score_enabled and getattr(page.preset_manager, "screening_only", False) is not True)
    card.edit_clicked.connect(page._edit_dedicated_preset)
    card.delete_clicked.connect(page._delete_preset)
    card.toggle_clicked.connect(page._toggle_preset)
    return card


def add_one_preset_card(page, mode, preset_id, score_enabled):
    if not getattr(page, '_presets_loaded', False):
        return
    shown_mode = 'normal' if page.mode_combo.currentIndex() == 0 else 'deepnight'
    if shown_mode != mode:
        return
    container = getattr(page, 'preset_container', None)
    preset = page.preset_manager.get_dedicated_presets(mode).get(preset_id)
    if not preset:
        return
    if container is None:
        container = DragDropContainer()
        container.reorder_requested.connect(page._handle_preset_reorder)
        page.preset_container = container
        general = page.preset_manager.get_general_preset(mode)
        page.preset_layout.insertWidget(1 if general else 0, container)
    container.add_card(make_dedicated_card(page, mode, preset, score_enabled))


def remove_one_preset_card(page, mode, preset_id):
    if not getattr(page, '_presets_loaded', False):
        return
    shown_mode = 'normal' if page.mode_combo.currentIndex() == 0 else 'deepnight'
    if shown_mode == mode:
        container = getattr(page, 'preset_container', None)
        if container:
            container.remove_card(preset_id)


class RepoPage(QWidget):
    """仓库清理页面"""

    # 预设修改信号
    preset_activation_changed = Signal(str)
    presets_modified = Signal()
    preset_updated = Signal(str, str)
    preset_list_changed = Signal(str, str, str)
    cleaning_finished = Signal()

    def __init__(self, log_manager=None, preset_manager=None):
        super().__init__()
        self.setObjectName("RepoPage")

        # 初始化组件
        self.preset_manager = preset_manager if preset_manager else PresetManager(scope="repo")
        self.ocr_engine = None  # 延迟加载，初始为 None
        self.relic_detector = None  # 延迟加载
        self.repo_cleaner = None  # 延迟加载

        # 清理线程
        self.cleaning_thread = None
        self._awaiting_result = False
        self.pause_dialog = None
        self.resume_timer = QTimer(self)
        self.resume_timer.setInterval(1000)
        self.resume_timer.setTimerType(Qt.PreciseTimer)
        self.resume_timer.timeout.connect(self._tick_resume)
        self.resume_seconds = 0

        # 当前模式
        self.current_mode = "normal"

        # 加载设置
        self.settings = self._load_settings()

        # 日志管理器
        self.log_manager = log_manager

        # 加载持久化的售出和收藏遗物
        self.sold_relics = self._load_sold_relics()
        self.favorited_relics = self._load_favorited_relics()

        # 标记是否手动停止
        self.is_manual_stop = False

        self._presets_loaded = False
        self._init_ui()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._presets_loaded:
            QTimer.singleShot(50, self._load_presets_when_visible)

    def _load_presets_when_visible(self):
        if self.isVisible() and not self._presets_loaded:
            self._refresh_presets()

    def _init_ui(self):
        """初始化UI"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 8, 16, 16)
        layout.setSpacing(6)

        # 标题
        title = QLabel("仓库清理")
        title.setStyleSheet("font-size: 24pt; font-weight: bold;")
        layout.addWidget(title)

        self.stop_retry_btn = PushButton("F11 停止键不可用，已禁止启动。释放 F11 后点此重新注册")
        self.stop_retry_btn.hide()
        layout.addWidget(self.stop_retry_btn)
        # 顶部工具栏（紧凑版）
        toolbar = self._create_toolbar()
        layout.addWidget(toolbar)

        # 主内容区域（分割器）
        splitter = QSplitter(Qt.Horizontal)

        # 左侧：预设面板
        preset_panel = self._create_preset_panel()
        splitter.addWidget(preset_panel)

        # 右侧：日志和仪表盘
        right_panel = self._create_right_panel()
        splitter.addWidget(right_panel)

        # 调整比例：预设面板更大
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)

        # 设置初始尺寸（确保2:3比例）
        splitter.setSizes([400, 600])

        layout.addWidget(splitter, 1)


    def _create_toolbar(self) -> CardWidget:
        """创建顶部工具栏（紧凑版）"""
        card = CardWidget()
        card.setFixedHeight(60)
        layout = QHBoxLayout(card)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(6)

        # 模式选择
        mode_label = QLabel("模式:")
        layout.addWidget(mode_label)

        self.mode_combo = ComboBox()
        self.mode_combo.addItems(["普通", "深夜"])
        self.mode_combo.setFixedWidth(88)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        layout.addWidget(self.mode_combo)

        # 清理模式
        clean_mode_label = QLabel("清理:")
        layout.addWidget(clean_mode_label)

        self.clean_mode_combo = ComboBox()
        self.clean_mode_combo.addItems(["售出", "收藏"])
        self.clean_mode_combo.setFixedWidth(88)
        self.clean_mode_combo.currentIndexChanged.connect(self._on_clean_mode_changed)
        layout.addWidget(self.clean_mode_combo)

        # 清理数量
        max_label = QLabel("数量:")
        layout.addWidget(max_label)

        self.max_input = QLineEdit()
        self.max_input.setText("100")
        self.max_input.setFixedWidth(64)
        self.max_input.setFixedHeight(33)  # 匹配ComboBox高度
        # 设置验证器：只允许输入1-2000的整数
        validator = QIntValidator(1, 2000, self)
        self.max_input.setValidator(validator)
        self.max_input.setPlaceholderText("1-2000")
        self.max_input.setVisible(False)  # 默认隐藏输入框
        layout.addWidget(self.max_input)

        # 自动检测复选框
        self.auto_detect_checkbox = QCheckBox("自动检测")
        self.auto_detect_checkbox.setChecked(True)  # 默认启用自动检测
        self.auto_detect_checkbox.stateChanged.connect(self._on_auto_detect_changed)
        layout.addWidget(self.auto_detect_checkbox)

        layout.addStretch()

        # 开始/停止按钮
        self.start_btn = PrimaryPushButton("初始化OCR...")
        self.start_btn.setFixedHeight(36)
        self.start_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._start_or_resume)
        layout.addWidget(self.start_btn)

        self.stop_btn = PushButton("停止 (F11)")
        self.stop_btn.setFixedHeight(36)
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_cleaning)
        layout.addWidget(self.stop_btn)

        return card

    def _create_preset_panel(self) -> QWidget:
        """创建预设面板"""
        panel = QWidget()
        panel.setMinimumWidth(400)  # 设置最小宽度
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # 标题（紧凑版）
        title = QLabel("预设管理")
        title.setStyleSheet("font-size: 13pt; font-weight: bold; padding: 4px 0;")
        header = QHBoxLayout()
        header.addWidget(title)
        header.addStretch()
        for label, active in (('全部启用', True), ('全部停用', False)):
            button = PushButton(label)
            button.setToolTip('设置当前普通／深夜模式下的全部专属流派，不更改通用预设和黑名单')
            button.clicked.connect(lambda checked=False, value=active: self._set_all_presets_active(value))
            header.addWidget(button)
        restore = PushButton('恢复默认预设')
        restore.clicked.connect(self._restore_default_presets)
        header.addWidget(restore)
        layout.addLayout(header)
        notice = QLabel(SCREENING_NOTICE)
        notice.setWordWrap(True)
        layout.addWidget(notice)

        # 滚动区域
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        scroll_content = QWidget()
        self.preset_layout = QVBoxLayout(scroll_content)
        self.preset_layout.setSpacing(8)
        self.preset_layout.addWidget(QLabel('正在加载预设…'))

        scroll.setWidget(scroll_content)
        layout.addWidget(scroll)

        return panel

    @writes_data
    def _restore_default_presets(self):
        source = self.preset_manager.default_label
        prompt = MessageBox('确认恢复默认预设',
                            f'这会将当前用途的普通、深夜预设恢复为{source}。确定继续吗？', self)
        if prompt.exec() != MessageBox.Accepted:
            return
        self.preset_manager.restore_bundled_defaults()
        self._refresh_presets()
        self.presets_modified.emit()
        InfoBar.success('已恢复默认预设', f'普通与深夜预设已恢复为{source}', parent=self)

    def _create_right_panel(self) -> QWidget:
        """创建右侧面板"""
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        # Tab Widget
        tab_widget = QTabWidget()

        # 日志面板
        self.logger = LoggerWidget()
        if self.log_manager:
            self.log_manager.subscribe(self.logger)
        tab_widget.addTab(self.logger, "日志")

        # 仪表盘
        dashboard = self._create_dashboard()
        tab_widget.addTab(dashboard, "仪表盘")

        layout.addWidget(tab_widget)

        return panel

    def _create_dashboard(self) -> QWidget:
        """创建仪表盘（紧凑版）"""
        dashboard = QWidget()
        layout = QVBoxLayout(dashboard)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        # 统计卡片
        stats_layout = QHBoxLayout()

        # 存储value_label引用以便更新
        self.stat_value_labels = {}

        total_card, total_value = self._create_stat_card("总检测", "0", "#2196F3")
        self.stat_value_labels["total_detected"] = total_value
        stats_layout.addWidget(total_card)

        qualified_card, qualified_value = self._create_stat_card("合格", "0", "#4CAF50")
        self.stat_value_labels["qualified"] = qualified_value
        stats_layout.addWidget(qualified_card)

        unqualified_card, unqualified_value = self._create_stat_card("不合格", "0", "#FF9800")
        self.stat_value_labels["unqualified"] = unqualified_value
        stats_layout.addWidget(unqualified_card)

        skipped_card, skipped_value = self._create_stat_card("跳过", "0", "#9E9E9E")
        self.stat_value_labels["skipped"] = skipped_value
        stats_layout.addWidget(skipped_card)

        layout.addLayout(stats_layout)

        results_group = QGroupBox('最近筛选结果')
        results_layout = QVBoxLayout(results_group)
        self.result_filter = QComboBox()
        self.result_filter.addItems(['全部', '保留', '淘汰', '无法确认'])
        self.result_filter.currentTextChanged.connect(self._filter_results)
        results_layout.addWidget(self.result_filter)
        self.results_tree = QTreeWidget()
        self.result_items = {}
        self.results_tree.setHeaderLabels(['遗物', '有效数', '判定', '操作', '最佳预设'])
        self.results_tree.setMinimumHeight(230)
        results_layout.addWidget(self.results_tree)
        layout.addWidget(results_group)

        # 合格遗物列表（动态标题）
        cleaning_mode = "sell" if self.clean_mode_combo.currentIndex() == 0 else "favorite"
        if cleaning_mode == "sell":
            title_text = "已售出遗物词条"
        else:
            title_text = "已收藏遗物词条"

        self.relics_group = QGroupBox(title_text)
        relics_layout = QVBoxLayout(self.relics_group)
        relics_layout.setContentsMargins(8, 8, 8, 8)
        relics_layout.setSpacing(4)

        # 清空按钮
        self.clear_records_btn = PushButton("清空记录")
        self.clear_records_btn.clicked.connect(self._clear_relics_records)
        relics_layout.addWidget(self.clear_records_btn)

        # 滚动区域
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        scroll_content = QWidget()
        self.relics_layout = QVBoxLayout(scroll_content)
        self.relics_layout.setSpacing(6)
        self.relics_layout.addStretch()

        scroll.setWidget(scroll_content)
        relics_layout.addWidget(scroll)

        layout.addWidget(self.relics_group, 1)

        # 加载持久化的遗物到UI
        self._load_relics_ui()

        return dashboard

    def _create_stat_card(self, title: str, value: str, color: str) -> tuple:
        """创建统计卡片（紧凑版），返回(card, value_label)"""
        card = CardWidget()
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 10, 12, 10)
        card_layout.setSpacing(4)

        title_label = QLabel(title)
        title_label.setStyleSheet(f"color: {color}; font-size: 11pt;")
        card_layout.addWidget(title_label)

        value_label = QLabel(value)
        value_label.setStyleSheet(f"color: {color}; font-size: 20pt; font-weight: bold;")
        card_layout.addWidget(value_label)

        return card, value_label

    def _refresh_presets(self):
        """刷新预设列表"""
        self._presets_loaded = True
        self.preset_container = None
        # 清空现有预设
        while self.preset_layout.count():
            item = self.preset_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        score_enabled = show_grades(self, self._load_settings())

        self._displayed_score_enabled = score_enabled

        # 通用预设
        general_preset = self.preset_manager.get_general_preset(mode)
        if general_preset:
            card = PresetCard(general_preset, is_general=True, score_enabled=score_enabled)
            card.edit_clicked.connect(self._edit_general_preset)
            self.preset_layout.addWidget(card)

        # 创建拖放容器用于专用预设
        dedicated_presets = self.preset_manager.get_dedicated_presets(mode)
        if dedicated_presets:
            drag_drop_container = DragDropContainer()
            self.preset_container = drag_drop_container
            drag_drop_container.reorder_requested.connect(self._handle_preset_reorder)

            for preset in dedicated_presets.values():
                drag_drop_container.add_card(
                    make_dedicated_card(self, mode, preset, score_enabled))

            self.preset_layout.addWidget(drag_drop_container)

        # 添加按钮（紧凑版）
        add_btn = PrimaryPushButton("+ 创建专用预设")
        add_btn.setFixedHeight(32)
        add_btn.clicked.connect(self._create_dedicated_preset)
        self.preset_layout.addWidget(add_btn)

        # 深夜模式：黑名单
        if mode == "deepnight":
            blacklist = self.preset_manager.get_blacklist_preset()
            if blacklist:
                card = PresetCard(blacklist, is_general=True, score_enabled=score_enabled)
                card.edit_clicked.connect(self._edit_blacklist_preset)
                self.preset_layout.addWidget(card)

        self.preset_layout.addStretch()

    @writes_data
    def _handle_preset_reorder(self, source_id: str, target_id: str):
        """处理预设拖放排序"""
        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        presets = self.preset_manager.get_dedicated_presets(mode)

        preset_ids = list(presets.keys())
        try:
            source_index = preset_ids.index(source_id)
            target_index = preset_ids.index(target_id)
        except ValueError:
            return

        # 交换位置
        preset_ids[source_index], preset_ids[target_index] = preset_ids[target_index], preset_ids[source_index]

        commit_dedicated(self.preset_manager, mode, {pid: presets[pid] for pid in preset_ids})
        self._refresh_presets()
        self.presets_modified.emit()

    def update_settings(self, settings):
        self.settings = settings
        if self.cleaning_thread is None:
            self._set_task_active(False)
        self.refresh_scoring_display(settings)

    def refresh_scoring_display(self, settings):
        enabled = show_grades(self, settings)
        if getattr(self, '_presets_loaded', False) and enabled != self._displayed_score_enabled:
            self._refresh_presets()

    def refresh_presets_ui(self):
        """外部调用：刷新预设UI（当其他页面修改预设时）"""
        if self.isVisible():
            self._refresh_presets()
        else:
            self._presets_loaded = False

    def _on_mode_changed(self):
        """模式切换"""
        self.current_mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        self._refresh_presets()

    def _on_clean_mode_changed(self):
        """清理模式切换"""
        self._update_relics_display()

    def _edit_general_preset(self, preset_id: str):
        """编辑通用预设"""
        from ui.dialogs.preset_edit_dialog import PresetEditDialog

        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        preset = self.preset_manager.get_general_preset(mode)
        vocab = self.preset_manager.load_vocabulary(
            PRESET_TYPE_NORMAL_WHITELIST if mode == "normal" else PRESET_TYPE_DEEPNIGHT_WHITELIST,
            for_editing=True  # 编辑模式：只加载常规词条
        )

        dialog = PresetEditDialog(vocab, preset, is_general=True, parent=self, mode=mode,
                                  exception_vocabulary=self.preset_manager.load_vocabulary("deepnight_blacklist")
                                  if mode == "deepnight" else [],
                                  default_negative_tiers=normalize_scoring(
                                      self._load_settings().get("scoring"))["negative_tiers"])
        dialog.graded_saved.connect(lambda pid, name, affixes, tiers, negative, excluded, official:
                                    self._save_general_preset(mode, affixes, tiers, negative, official))
        dialog.exec()

    @writes_data
    def _save_general_preset(self, mode: str, affixes: list, tiers=None, negative=None, official=None):
        """保存通用预设"""
        self.preset_manager.update_general_preset(mode, affixes, tiers, negative, official)
        self._refresh_presets()
        self.presets_modified.emit()  # 发出预设修改信号
        InfoBar.success("保存成功", "通用预设已更新", parent=self)

    def _create_dedicated_preset(self):
        """创建专用预设"""
        from ui.dialogs.preset_edit_dialog import PresetEditDialog
        from ui.dialogs.preset_character_dialog import PresetCharacterDialog, next_preset_title

        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"

        # 检查数量限制
        dedicated_presets = self.preset_manager.get_dedicated_presets(mode)
        if len(dedicated_presets) >= 500:
            MessageBox("错误", "专用预设数量已达上限（500个）", self).exec()
            return

        character = None
        if not self.preset_manager.screening_only:
            character_dialog = PresetCharacterDialog(self)
            if character_dialog.exec() != PresetCharacterDialog.Accepted:
                return
            character = character_dialog.selected_character()

        vocab = self.preset_manager.load_vocabulary(
            PRESET_TYPE_NORMAL_WHITELIST if mode == "normal" else PRESET_TYPE_DEEPNIGHT_WHITELIST,
            for_editing=True  # 编辑模式：只加载常规词条
        )

        general = self.preset_manager.get_general_preset(mode)
        dialog = PresetEditDialog(
                                  vocab, parent=self, mode=mode,
                                  new_character=character,
                                  suggested_name=next_preset_title(character, dedicated_presets) if character else '',
                                  inherited_vocabulary=general.get("affixes", [])
                                  if general and general.get("is_active", True) else [],
                                  inherited_tiers=general.get("affix_tiers", {}) if general else {},
                                  inherited_negative_tiers=general.get("negative_tiers", {}) if general else {},
                                  default_negative_tiers=normalize_scoring(
                                      self._load_settings().get("scoring"))["negative_tiers"],
                                  exception_vocabulary=self.preset_manager.load_vocabulary("deepnight_blacklist")
                                  if mode == "deepnight" else [])
        dialog.graded_saved.connect(lambda pid, name, affixes, tiers, negative, excluded, official:
                                    self._save_new_preset(mode, name, affixes, tiers, negative, excluded, official,
                                        **dialog.rule_options()))
        dialog.exec()

    @writes_data
    def _save_new_preset(self, mode: str, name: str, affixes: list, tiers=None, negative=None, excluded=None, official=None,
                                *, required_affix_groups=None, blacklist_exceptions=None):
        """保存新预设"""
        preset_id = self.preset_manager.create_dedicated_preset(mode, name, affixes,
                                                    blacklist_exceptions=blacklist_exceptions,
                                                    required_affix_groups=required_affix_groups,
                                                    affix_tiers=tiers, negative_tiers=negative,
                                                    excluded_affixes=excluded,
                                                    official_scores=official if mode == 'normal' else None)
        add_one_preset_card(self, mode, preset_id,
                            normalize_scoring(self._load_settings().get('scoring'))['enabled'])
        self.preset_list_changed.emit(mode, preset_id, 'create')
        InfoBar.success("创建成功", f"预设 '{name}' 已创建", parent=self)

    def _edit_dedicated_preset(self, preset_id: str):
        """编辑专用预设"""
        from ui.dialogs.preset_edit_dialog import PresetEditDialog

        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        presets = self.preset_manager.get_dedicated_presets(mode)
        preset = presets.get(preset_id)

        if not preset:
            return

        vocab = self.preset_manager.load_vocabulary(
            PRESET_TYPE_NORMAL_WHITELIST if mode == "normal" else PRESET_TYPE_DEEPNIGHT_WHITELIST,
            for_editing=True  # 编辑模式：只加载常规词条
        )

        general = self.preset_manager.get_general_preset(mode)
        dialog = PresetEditDialog(
                                  vocab, preset, parent=self, mode=mode,
                                  inherited_vocabulary=general.get("affixes", [])
                                  if general and general.get("is_active", True) else [],
                                  inherited_tiers=general.get("affix_tiers", {}) if general else {},
                                  inherited_negative_tiers=general.get("negative_tiers", {}) if general else {},
                                  default_negative_tiers=normalize_scoring(
                                      self._load_settings().get("scoring"))["negative_tiers"],
                                  exception_vocabulary=self.preset_manager.load_vocabulary("deepnight_blacklist")
                                  if mode == "deepnight" else [])
        dialog.graded_saved.connect(lambda pid, name, affixes, tiers, negative, excluded, official:
                                    self._update_preset(mode, preset_id, name, affixes, tiers, negative, excluded, official,
                                        **dialog.rule_options()))
        dialog.exec()

    @writes_data
    def _update_preset(self, mode: str, preset_id: str, name: str, affixes: list, tiers=None, negative=None, excluded=None, official=None,
                                *, required_affix_groups=None, blacklist_exceptions=None):
        """更新预设"""
        try:
            self.preset_manager.update_dedicated_preset(
                mode, preset_id, name, affixes,
                blacklist_exceptions=blacklist_exceptions,
                required_affix_groups=required_affix_groups, affix_tiers=tiers,
                negative_tiers=negative, excluded_affixes=excluded,
                official_scores=official if mode == 'normal' else None)
        except ValueError as e:
            MessageBox("错误", f"保存预设失败: {e}", self).exec()
            return
        refresh_one_preset_card(self, mode, preset_id,
                                normalize_scoring(self._load_settings().get('scoring'))['enabled'])
        self.preset_updated.emit(mode, preset_id)
        InfoBar.success("保存成功", f"预设 '{name}' 已更新", parent=self)

    @writes_data
    def _delete_preset(self, preset_id: str):
        """删除预设"""
        # 显示确认对话框
        msg_box = MessageBox("确认删除", "确定要删除这个预设吗？删除后无法恢复。", self)
        if msg_box.exec() != MessageBox.Accepted:
            return

        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        self.preset_manager.delete_dedicated_preset(mode, preset_id)
        remove_one_preset_card(self, mode, preset_id)
        self.preset_list_changed.emit(mode, preset_id, 'delete')
        InfoBar.success("删除成功", "预设已删除", parent=self)

    @writes_data
    def _toggle_preset(self, preset_id: str):
        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        self.preset_manager.toggle_preset_active(mode, preset_id)
        self.preset_activation_changed.emit(mode)

    @writes_data
    def _set_all_presets_active(self, active):
        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        if not set_all_active(self.preset_manager, mode, active):
            return
        from ui.pages.page_repo import sync_preset_activation
        sync_preset_activation(self, mode)
        self.preset_activation_changed.emit(mode)

    def _edit_blacklist_preset(self, preset_id: str):
        """编辑黑名单预设"""
        from ui.dialogs.preset_edit_dialog import PresetEditDialog

        preset = self.preset_manager.get_blacklist_preset()
        vocab = self.preset_manager.load_vocabulary("deepnight_blacklist", for_editing=True)

        dialog = PresetEditDialog(vocab, preset, is_general=True, parent=self)
        dialog.preset_saved.connect(lambda pid, name, affixes: self._save_blacklist(affixes))
        dialog.exec()

    @writes_data
    def _save_blacklist(self, affixes: list):
        """保存黑名单"""
        self.preset_manager.update_blacklist_preset(affixes)
        self._refresh_presets()
        self.presets_modified.emit()
        InfoBar.success("保存成功", "黑名单已更新", parent=self)

    def _on_auto_detect_changed(self):
        """自动检测复选框状态改变"""
        # 使用 isChecked() 更可靠
        if self.auto_detect_checkbox.isChecked():
            # 勾选自动检测，隐藏输入框
            self.max_input.setVisible(False)
        else:
            # 取消勾选，显示输入框
            self.max_input.setVisible(True)

    def _start_or_resume(self):
        if self.pause_dialog is None:
            self._start_cleaning()
        elif self.repo_cleaner.is_paused and not self.resume_timer.isActive():
            self.pause_dialog.hide()
            self.resume_seconds = 5
            self.start_btn.setText("5 秒后检测")
            self.start_btn.setEnabled(False)
            self.resume_timer.start()

    def _tick_resume(self):
        self.resume_seconds -= 1
        if self.resume_seconds > 0:
            self.start_btn.setText(f"{self.resume_seconds} 秒后检测")
            return
        self.resume_timer.stop()
        self._resume_from_game()

    def _start_cleaning(self):
        if not can_start(self):
            return
        if self.cleaning_thread is not None or self.repo_cleaner is None or self.ocr_engine is None:
            return
        shop = getattr(self.window(), 'shop_page', None)
        if shop and shop.shop_thread is not None:
            self._on_log("商店筛选仍在运行，请先停止购买。", "WARNING")
            return
        mode = "normal" if self.mode_combo.currentIndex() == 0 else "deepnight"
        cleaning_mode = "sell" if self.clean_mode_combo.currentIndex() == 0 else "favorite"
        max_relics = 0
        if not self.auto_detect_checkbox.isChecked():
            if not self.max_input.hasAcceptableInput():
                self._on_log("请输入 1 到 2000 之间的清理数量。", "WARNING")
                return
            max_relics = int(self.max_input.text())
        settings = task_settings(self)
        if settings is None:
            return
        if (win32gui.GetForegroundWindow() != int(self.window().winId())
                and not self.repo_cleaner.game_in_foreground()):
            self._on_log("请从本工具或游戏启动仓库任务。", "WARNING")
            return
        self.settings = settings
        self.repo_cleaner.settings = self.settings
        self.is_manual_stop = False
        self._awaiting_result = True
        self.active_cleaning_mode = cleaning_mode
        if self.log_manager:
            self.log_manager.clear_all()
        else:
            self.logger.clear()
        self._on_log("开始清理...", "INFO")
        if normalize_scoring(self.settings.get('scoring'))['enabled']:
            self._on_log(SCREENING_NOTICE, "WARNING")
        self._set_task_active(True)
        self.cleaning_thread = CleaningThread(
            self.repo_cleaner, mode, cleaning_mode, max_relics,
            self.settings.get("allow_operate_favorited", False),
            self.settings.get("require_double_valid", True))
        self.cleaning_thread.log_signal.connect(self._on_log)
        self.cleaning_thread.pause_signal.connect(self._show_pause_prompt)
        self.cleaning_thread.qualified_relic_signal.connect(self._add_qualified_relic)
        self.cleaning_thread.result_signal.connect(self._on_result)
        self.cleaning_thread.finished.connect(self._on_cleaning_finished)
        self.cleaning_thread.finished.connect(self.cleaning_thread.deleteLater)
        self.cleaning_thread.start()

    def _set_task_active(self, active):
        self.clear_records_btn.setEnabled(not active)
        for widget in (self.mode_combo, self.clean_mode_combo, self.max_input, self.auto_detect_checkbox):
            widget.setEnabled(not active)
        set_task_ready(self, not active and self.ocr_engine is not None and self.stop_retry_btn.isHidden())
        self.stop_btn.setEnabled(active)

    def _on_log(self, message: str, level: str):
        """处理日志信号"""
        if self.log_manager:
            self.log_manager.log(message, level)
        else:
            self.logger.log(message, level)

    def _on_result(self, result: dict):
        if self._awaiting_result:
            self._awaiting_result = False
            self._clear_record_widgets()
            records = self.sold_relics if self.active_cleaning_mode == 'sell' else self.favorited_relics
            records.clear()
            self.results_tree.clear()
            self.result_items.clear()
        old = self.result_items.pop(result['index'], None)
        if old is not None:
            position = self.results_tree.indexOfTopLevelItem(old)
            if position >= 0:
                self.results_tree.takeTopLevelItem(position)
        count = str(result['effective_count']) if result['preset_name'] else '—'
        item = QTreeWidgetItem([f"#{result['index']}", count,
                                result['decision'], result['action'], result['preset_name'] or '无'])
        item.setData(0, Qt.UserRole, result['decision'])
        for affix in result['affix_scores']:
            item.addChild(QTreeWidgetItem([affix['name']]))
        if result['reason']:
            item.addChild(QTreeWidgetItem(['原因：' + result['reason']]))
        self.results_tree.insertTopLevelItem(0, item)
        self.result_items[result['index']] = item
        if self.results_tree.topLevelItemCount() > 200:
            removed = self.results_tree.takeTopLevelItem(200)
            for key, value in list(self.result_items.items()):
                if value is removed:
                    del self.result_items[key]
        self._filter_results(self.result_filter.currentText())
        self._update_dashboard(self.repo_cleaner.stats)

    def _filter_results(self, choice):
        for index in range(self.results_tree.topLevelItemCount()):
            item = self.results_tree.topLevelItem(index)
            item.setHidden(choice != '全部' and item.data(0, Qt.UserRole) != choice)

    def _stop_cleaning(self):
        """停止清理"""
        if self.cleaning_thread is not None:
            self.cleaning_thread.requestInterruption()
            self._dismiss_pause_prompt()
            self.start_btn.setEnabled(False)
            self.is_manual_stop = True
            self.repo_cleaner.stop_cleaning()
            if self.log_manager:
                self.log_manager.log("正在停止清理...", "WARNING")
            else:
                self.logger.log("正在停止清理...", "WARNING")

    def _on_cleaning_finished(self):
        """清理完成"""
        self._dismiss_pause_prompt()
        self.cleaning_thread = None
        self.start_btn.setText("清理 (F10)")
        self._set_task_active(False)
        self.cleaning_finished.emit()
        reason = self.repo_cleaner.stop_reason
        failure = getattr(self.repo_cleaner, 'write_error', None)
        if isinstance(failure, str) and failure:
            write_failed(self, failure)
            return
        if getattr(self.window(), '_write_blocked', False):
            self.start_btn.setEnabled(False)
            return
        messages = {
            "manual": ("清理已手动停止", "WARNING"),
            "completed": ("清理已完成", "SUCCESS"),
            "error": ("清理异常停止，请检查日志", "ERROR"),
        }
        self.is_manual_stop = False

        if self._awaiting_result:
            self._awaiting_result = False
            self._on_log(*messages.get(reason, messages["error"]))
            return
        # 更新统计
        stats = self.repo_cleaner.stats
        self._update_dashboard(stats)

        # 保存售出/收藏遗物到持久化存储
        cleaning_mode = getattr(self, 'active_cleaning_mode', 'sell')
        if cleaning_mode == "sell":
            self._save_sold_relics()
        elif cleaning_mode == "favorite":
            self._save_favorited_relics()
        if not getattr(self.window(), '_write_blocked', False):
            self._on_log(*messages.get(reason, messages["error"]))

    def _update_dashboard(self, stats: dict):
        """更新仪表盘"""
        # 更新统计卡片的值
        for key, value_label in self.stat_value_labels.items():
            if key in stats:
                value_label.setText(str(stats[key]))

    @writes_data
    def _clear_relics_records(self):
        """只删除当前动作的仪表盘记录，不触及匹配历史、另一动作或游戏库存。"""
        if self.cleaning_thread is not None:
            return
        selling = self.clean_mode_combo.currentIndex() == 0
        records = self.sold_relics if selling else self.favorited_relics
        label = '售出' if selling else '收藏'
        if not records or MessageBox('清空记录', f'仅清空已{label}记录？不改变游戏库存。', self).exec() != MessageBox.Accepted:
            return
        if self.cleaning_thread is not None or selling != (self.clean_mode_combo.currentIndex() == 0):
            return
        write_json(SOLD_RELICS_FILE if selling else FAVORITED_RELICS_FILE, [])
        records.clear()
        self._clear_record_widgets()

    def _clear_record_widgets(self):
        while self.relics_layout.count() > 1:  # 保留最后的stretch
            item = self.relics_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _add_qualified_relic(self, relic_info: dict):
        """添加合格遗物到仪表盘"""
        # 创建遗物卡片
        card = CardWidget()
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(8, 6, 8, 6)
        card_layout.setSpacing(4)

        # 标题（只显示编号）
        title = QLabel(f"#{relic_info['index']}")
        title.setStyleSheet("font-size: 10pt; font-weight: bold; color: #4CAF50;")
        card_layout.addWidget(title)

        # 词条列表
        for affix in relic_info['affixes']:
            affix_type = "正面" if affix["is_positive"] else "负面"
            color = "#4CAF50" if affix["is_positive"] else "#FF5722"
            affix_label = QLabel(f"[{affix_type}] {affix['cleaned_text']}")
            affix_label.setFont(QFont("Segoe UI", 9))
            affix_label.setStyleSheet(f"color: {color};")
            affix_label.setWordWrap(True)
            card_layout.addWidget(affix_label)

        # 插入到stretch之前
        self.relics_layout.insertWidget(self.relics_layout.count() - 1, card)

        # 写入任务启动时选定的历史记录。
        cleaning_mode = self.active_cleaning_mode
        relic_record = {
            "timestamp": datetime.now().isoformat(),
            "index": relic_info["index"],
            "affixes": relic_info["affixes"]
        }

        if cleaning_mode == "sell":
            self.sold_relics.append(relic_record)
        else:
            self.favorited_relics.append(relic_record)

    def _load_settings(self) -> dict:
        return page_settings(self, get_user_data_path('data/settings.json'))

    def _load_sold_relics(self) -> list:
        """从文件加载售出遗物"""
        if os.path.exists(SOLD_RELICS_FILE):
            try:
                with open(SOLD_RELICS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                print(f"加载售出遗物失败: {e}")
                return []
        return []

    def _load_favorited_relics(self) -> list:
        """从文件加载收藏遗物"""
        if os.path.exists(FAVORITED_RELICS_FILE):
            try:
                with open(FAVORITED_RELICS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                print(f"加载收藏遗物失败: {e}")
                return []
        return []

    @writes_data
    def _save_sold_relics(self):
        write_json(SOLD_RELICS_FILE, self.sold_relics)

    @writes_data
    def _save_favorited_relics(self):
        write_json(FAVORITED_RELICS_FILE, self.favorited_relics)

    def _load_relics_ui(self):
        """加载遗物到UI"""
        cleaning_mode = "sell" if self.clean_mode_combo.currentIndex() == 0 else "favorite"
        relics = self.sold_relics if cleaning_mode == "sell" else self.favorited_relics

        for relic_info in relics:
            self._add_relic_ui(relic_info)

    def _add_relic_ui(self, relic_info: dict):
        """添加遗物到UI"""
        card = CardWidget()
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(8, 6, 8, 6)
        card_layout.setSpacing(4)

        # 标题（只显示编号）
        title = QLabel(f"#{relic_info['index']}")
        title.setStyleSheet("font-size: 10pt; font-weight: bold; color: #4CAF50;")
        card_layout.addWidget(title)

        # 时间戳
        timestamp = relic_info.get("timestamp", "")
        if timestamp:
            time_label = QLabel(timestamp)
            time_label.setFont(QFont("Segoe UI", 8))
            time_label.setStyleSheet("color: gray;")
            card_layout.addWidget(time_label)

        # 词条列表
        for affix in relic_info.get("affixes", []):
            affix_type = "正面" if affix["is_positive"] else "负面"
            color = "#4CAF50" if affix["is_positive"] else "#FF5722"
            affix_label = QLabel(f"[{affix_type}] {affix['cleaned_text']}")
            affix_label.setFont(QFont("Segoe UI", 9))
            affix_label.setStyleSheet(f"color: {color};")
            affix_label.setWordWrap(True)
            card_layout.addWidget(affix_label)

        # 插入到stretch之前
        self.relics_layout.insertWidget(self.relics_layout.count() - 1, card)

    def _update_relics_display(self):
        """更新遗物显示（根据清理模式切换）"""
        # 清空现有遗物
        self._clear_record_widgets()

        # 更新标题
        cleaning_mode = "sell" if self.clean_mode_combo.currentIndex() == 0 else "favorite"
        if cleaning_mode == "sell":
            self.relics_group.setTitle("已售出遗物词条")
        else:
            self.relics_group.setTitle("已收藏遗物词条")

        # 加载对应模式的遗物
        self._load_relics_ui()

    def set_ocr_engine(self, engine):
        """设置 OCR 引擎（异步加载完成后调用）"""
        # 在这里才真正导入重型模块，此时界面已经显示出来了
        from core.relic_detector import RelicDetector
        from core.repo_cleaner import RepoCleaner

        self.ocr_engine = engine

        # 初始化 relic_detector 和 repo_cleaner
        if self.relic_detector is None:
            self.relic_detector = RelicDetector()

        if self.repo_cleaner is None:
            self.repo_cleaner = RepoCleaner(self.preset_manager, engine, self.relic_detector, self.settings)
        else:
            # 如果已经初始化，只更新引擎
            self.repo_cleaner.ocr_engine = engine
            self.repo_cleaner.repository_filter.ocr_engine = engine

        if self.cleaning_thread is None:
            self._set_task_active(False)
            self.start_btn.setText("清理 (F10)")
        # 输出成功日志
        if self.log_manager:
            self.log_manager.log("OCR 引擎异步加载完成", "SUCCESS")
        else:
            self.logger.log("OCR 引擎异步加载完成", "SUCCESS")

    def _on_start_shortcut(self):
        if self.start_btn.isEnabled():
            if self.pause_dialog is None:
                self._start_cleaning()
            else:
                self._resume_from_game()

    def _dismiss_pause_prompt(self):
        self.resume_timer.stop()
        if self.pause_dialog is not None:
            self.pause_dialog.hide()
            self.pause_dialog.deleteLater()
            self.pause_dialog = None

    def _show_pause_prompt(self, reason, stage):
        if not self.repo_cleaner.is_running or not self.repo_cleaner.is_paused:
            return
        self._dismiss_pause_prompt()
        self.start_btn.setText("继续清理")
        self.start_btn.setEnabled(True)
        # 单独列入 Alt+Tab；游戏独占屏幕或主窗口最小化时仍可切换查看。
        dialog = QDialog(None, Qt.Window | Qt.WindowStaysOnTopHint)
        self.pause_dialog = dialog
        title = "仓库清理已暂停" if stage == "item" else "仓库清理尚未开始"
        dialog.setWindowTitle(title)
        dialog.setStyleSheet("QDialog { background: " + ("#242424" if isDarkTheme() else "#f7f8fa") + "; }")
        instructions = {
            "item": "点击「隐藏提示」，切回游戏，用方向键将高亮框移到下一件尚未勾选、要检查的遗物上。只移动光标，不要按 F。",
            "window": "点击「隐藏提示」，打开或恢复游戏窗口，进入遗物仪式界面。",
            "resolution": "点击「隐藏提示」，切回游戏，将画面设为 16∶9（例如 1920 × 1080），返回遗物仪式界面。",
        }
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)
        for message in (reason, instructions[stage],
                        "在游戏中按 F10 可立即继续。也可以切回程序，点击仓库清理页的「继续清理」，再切回游戏。程序会在 5 秒后开始检测。",
                        "15 秒内未继续会自动停止，不会确认售出。按 F11 可立即停止。"):
            label = BodyLabel(message, dialog)
            label.setWordWrap(True)
            layout.addWidget(label)
        buttons = QHBoxLayout()
        buttons.addStretch()
        hide = PrimaryPushButton("隐藏提示", dialog)
        hide.clicked.connect(dialog.hide)
        stop = PushButton("结束本次清理", dialog)
        stop.clicked.connect(self._stop_cleaning)
        buttons.addWidget(stop)
        buttons.addWidget(hide)
        layout.addLayout(buttons)
        dialog.setFixedWidth(440)
        dialog.adjustSize()
        window = self.repo_cleaner.game_window
        screen = self.screen()
        if window:
            try:
                monitor = win32api.MonitorFromWindow(window._hWnd, 2)
                device = win32api.GetMonitorInfo(monitor)["Device"]
                screen = next((s for s in QApplication.screens() if s.name() == device), screen)
            except pywintypes.error:
                pass  # 游戏可能在暂停时关闭，提示仍在程序所在屏幕显示。
        if screen:
            dialog.move(screen.availableGeometry().center() - dialog.rect().center())
        dialog.show()
        dialog.raise_()
        QApplication.alert(dialog)
        QApplication.beep()

    def _resume_from_game(self):
        if not can_start(self):
            return
        if not self.repo_cleaner.is_paused or self.pause_dialog is None:
            return
        if self.pause_dialog.isVisible() or not self.repo_cleaner.game_in_foreground():
            self.start_btn.setText("继续清理")
            self.start_btn.setEnabled(True)
            self.pause_dialog.setWindowTitle("请隐藏提示并切回游戏" if self.pause_dialog.isVisible()
                                            else "游戏不在前台，清理已暂停")
            self.pause_dialog.show()
            self.pause_dialog.raise_()
            return
        self._dismiss_pause_prompt()
        self.start_btn.setText("清理中")
        self.start_btn.setEnabled(False)
        self.repo_cleaner.resume_cleaning()
