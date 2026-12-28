"""
使用须知对话框
首次启动时显示
"""

from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QCheckBox
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from qfluentwidgets import PrimaryPushButton, CardWidget


class WelcomeDialog(QDialog):
    """使用须知对话框（首次启动显示）"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("使用须知")
        self.setFixedWidth(520)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 20, 20, 20)

        # 标题
        title = QLabel("使用须知")
        title.setFont(QFont("Segoe UI", 22, QFont.Bold))
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet("font-size: 22pt; font-weight: bold;")
        layout.addWidget(title)

        # 须知条目
        notices = [
            (
                "1. 游戏亮度设置",
                "仓库清理建议将游戏「显示设置」中的亮度调为 5。启动时会读取最新存档检查亮度，读取失败时提示手动确认。"
            ),
            (
                "2. 分辨率要求",
                "游戏画面须为 16:9。仓库支持 1280×720 及以上，包括 3840×2160 无边框。可用副屏，请保持游戏在前台且无遮挡。"
            ),
            (
                "3. 前台操作（简体中文、默认按键）",
                "仅限脱机使用，请先备份存档。F10 会连接或启动游戏，直接执行当前页的清理或购买。F11 可停止，不能撤销已完成的交易。"
            ),
        ]

        for title_text, body_text in notices:
            card = CardWidget()
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 10, 14, 10)
            card_layout.setSpacing(4)

            t = QLabel(title_text)
            t.setFont(QFont("Segoe UI", 10, QFont.Bold))
            t.setStyleSheet("font-size: 10pt; font-weight: bold;")
            card_layout.addWidget(t)

            b = QLabel(body_text)
            b.setFont(QFont("Segoe UI", 9))
            b.setWordWrap(True)
            b.setStyleSheet("color: palette(text);")
            # 对话框固定宽度，不能让卡片把中文换行提示压成一行。
            b.ensurePolished()
            available = self.width()
            for margins in (layout.contentsMargins(), card_layout.contentsMargins()):
                available -= margins.left() + margins.right()
            b.setMinimumHeight(b.heightForWidth(available))
            card_layout.addWidget(b)

            layout.addWidget(card)

        layout.addSpacing(4)

        # 底部：不再提示 + 确认按钮
        bottom = QHBoxLayout()
        self.no_more_check = QCheckBox("不再提示")
        self.no_more_check.setFont(QFont("Segoe UI", 9))
        bottom.addWidget(self.no_more_check)
        bottom.addStretch()

        ok_btn = PrimaryPushButton("我知道了")
        ok_btn.setFixedWidth(100)
        ok_btn.clicked.connect(self.accept)
        bottom.addWidget(ok_btn)

        layout.addLayout(bottom)

    def should_hide_forever(self) -> bool:
        """用户是否勾选了「不再提示」"""
        return self.no_more_check.isChecked()
