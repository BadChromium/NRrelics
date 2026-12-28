"""关于页面"""

from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QScrollArea
from PySide6.QtGui import QFont
from qfluentwidgets import CardWidget

from ui.config import APP_NAME, APP_VERSION


class AboutPage(QWidget):
    """关于页面"""

    def __init__(self):
        super().__init__()
        self.setObjectName("AboutPage")
        self._init_ui()

    def _init_ui(self):
        """初始化UI"""
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)

        # 可滚动区域
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.NoFrame)
        outer_layout.addWidget(scroll_area)

        scroll_content = QWidget()
        layout = QVBoxLayout(scroll_content)
        layout.setContentsMargins(32, 32, 32, 32)
        layout.setSpacing(16)

        # 标题
        title = QLabel("关于")
        title.setStyleSheet("font-size: 24pt; font-weight: bold;")
        layout.addWidget(title)

        # 应用信息卡片
        info_card = CardWidget()
        info_layout = QVBoxLayout(info_card)
        info_layout.setContentsMargins(24, 20, 24, 20)
        info_layout.setSpacing(8)

        app_name = QLabel(APP_NAME)
        app_name.setStyleSheet("font-size: 18pt; font-weight: bold;")
        info_layout.addWidget(app_name)

        desc_text = QLabel("遗物工坊 · 《艾尔登法环：黑夜君临》遗物筛选、库存管理与配装优化")
        desc_text.setFont(QFont("Segoe UI", 10))
        desc_text.setStyleSheet("color: #555;")
        info_layout.addWidget(desc_text)

        layout.addWidget(info_card)

        # 版本号卡片
        version_card = CardWidget()
        version_layout = QVBoxLayout(version_card)
        version_layout.setContentsMargins(24, 20, 24, 20)
        version_layout.setSpacing(8)

        version_title = QLabel("版本")
        version_title.setStyleSheet("font-size: 12pt; font-weight: bold;")
        version_layout.addWidget(version_title)

        self.version_label = QLabel(f"v{APP_VERSION}")
        self.version_label.setFont(QFont("Segoe UI", 9))
        self.version_label.setStyleSheet("color: gray;")
        version_layout.addWidget(self.version_label)

        layout.addWidget(version_card)

        # GitHub 卡片
        github_card = CardWidget()
        github_layout = QVBoxLayout(github_card)
        github_layout.setContentsMargins(24, 20, 24, 20)
        github_layout.setSpacing(8)

        github_title = QLabel("项目与来源")
        github_title.setStyleSheet("font-size: 12pt; font-weight: bold;")
        github_layout.addWidget(github_title)

        for caption, url in (
            ("社区版 · BadChromium/NRrelics", "https://github.com/BadChromium/NRrelics/tree/community"),
            ("上游项目 · limbic07/NRrelics 3.1.2", "https://github.com/limbic07/NRrelics/tree/3.1.2"),
        ):
            link = QLabel(f'<a href="{url}">{caption}</a>')
            link.setOpenExternalLinks(True)
            link.setFont(QFont("Segoe UI", 9))
            github_layout.addWidget(link)

        layout.addWidget(github_card)

        # 免责声明卡片
        disclaimer_card = CardWidget()
        disclaimer_layout = QVBoxLayout(disclaimer_card)
        disclaimer_layout.setContentsMargins(24, 20, 24, 20)
        disclaimer_layout.setSpacing(8)

        disclaimer_title = QLabel("免责声明")
        disclaimer_title.setStyleSheet("font-size: 12pt; font-weight: bold;")
        disclaimer_layout.addWidget(disclaimer_title)

        disclaimer_text = QLabel(
            "本软件仅供学习交流使用，使用本软件产生的任何后果由使用者自行承担。\n\n"
            "• 仅限脱机使用。自动启动时如缺少 steam_appid.txt，会在游戏目录中创建该文件。\n"
            "• 清理和购买会产生实际交易。恢复备份会覆盖存档，请先独立备份。\n"
            "• 使用本软件可能违反游戏服务条款，请谨慎使用\n"
            "• 开发者不对使用本软件导致的账号封禁或其他问题负责\n"
        )
        disclaimer_text.setFont(QFont("Segoe UI", 9))
        disclaimer_text.setWordWrap(True)
        disclaimer_text.setStyleSheet("color: #666;")
        disclaimer_layout.addWidget(disclaimer_text)

        layout.addWidget(disclaimer_card)

        layout.addStretch()
        scroll_area.setWidget(scroll_content)
