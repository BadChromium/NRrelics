"""商店十连结果页的只读核对。按键由控制器发送，这里不做输入或交易。"""

import cv2
import numpy as np

from core.repo_navigation import AffixEvidence
from core.repository_navigation import NavigationError


def _same_icon(a, b):
    return (a.shape == b.shape and a.std() >= 10 and b.std() >= 10
            and cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0] >= 0.975)


class ShopCard(AffixEvidence):
    GROUP_ICONS = (643, 662, 627, 64)
    ROWS = ((612, 634), (634, 658), (676, 700), (700, 722), (740, 764), (764, 786))

    def __init__(self, screen, icons, title):
        super().__init__(screen.frame, [screen.crop((666, y, 1300, end)) for y, end in self.ROWS])
        self.icons = icons
        self.title = title
        self.detail = screen.crop((497, 549, 610, 665))

    def agrees(self, other):
        if (other is None or self.image.shape != other.image.shape
                or np.shares_memory(self.image, other.image) or self.title != other.title
                or len(self.icons) != len(other.icons)):
            return False
        if not self.icons:  # 两帧分别核实了空结果页和“关闭/重置”提示。
            return True
        return (all(_same_icon(a, b) for a, b in zip(self.icons, other.icons))
                and cv2.absdiff(self.detail, other.detail).mean() < 3
                and all(cv2.norm(a, b, cv2.NORM_INF) <= 16 for a, b in zip(self.gray, other.gray)))


class ShopBatch:
    """用已核实的图标顺序追踪十件。右移保留；按 3 后该格消失，后续图标前移。"""

    def __init__(self, mode, balance):
        self.mode = mode
        self.balance = str(balance)
        self.items = [None] * 10
        self.kept = 0
        self.previous = None

    @property
    def marked(self):
        return 10 - len(self.items)

    @property
    def complete(self):
        return self.kept == len(self.items)

    def _position(self):
        # 横排最多显示六件。滚动时光标留在第五格，末件才到第六格。
        index = min(self.kept, len(self.items) - 1)
        first = min(max(index - 4, 0), max(len(self.items) - 6, 0))
        return first, index - first

    @staticmethod
    def _highlight(screen):
        # 同一格的上、左、右、下边缘须同时明亮且偏蓝，不能仅凭图标亮度定位。
        found = []
        for i in range(6):
            dx = 180 * i
            for x, y, u, v, axis in ((462, 225, 564, 243, 1), (435, 252, 455, 347, 0),
                                      (567, 252, 585, 347, 0), (462, 355, 564, 376, 1)):
                lines = np.median(screen.crop((x + dx, y, u + dx, v)), axis=axis)
                bgr = lines[lines.mean(axis=1).argmax()]
                if bgr.mean() < 70 or bgr[0] - bgr[2] < 12:
                    break
            else:
                found.append(i)
        return found[0] if len(found) == 1 else None

    def _row(self, screen):
        first, selected = self._position()
        if (self._highlight(screen) != selected
                or (screen.crop((397, 272, 433, 318)).max() > 100) != (first > 0)
                or (screen.crop((1485, 272, 1522, 318)).max() > 100) != (first + 6 < len(self.items))):
            return None
        visible = []
        for i in range(6):
            icon = screen.crop((466 + 180*i, 253, 555 + 180*i, 348))
            if first + i >= len(self.items):
                if icon.std() >= 10:
                    return None
                continue
            prior = self.items[first + i]
            if icon.std() < 10 or (prior is not None and not _same_icon(icon, prior)):
                return None
            visible.append(icon)
        return visible

    def read(self, screen):
        if screen.menu() != 'merchant' or screen.text(screen.MERCHANT_BALANCE) != self.balance:
            return None
        if not self.items:
            if (screen.text((864, 840, 1063, 888)) == ':关闭1:重置'
                    and screen.crop((333, 188, 1584, 832)).max() < 40):
                return ShopCard(screen, [], '')
            return None
        if self.marked:
            if (screen.text((686, 840, 780, 887)) != ':关闭'
                    or screen.text((996, 840, 1139, 887)) != '3:立刻卖出'
                    or screen.text((1138, 840, 1238, 887)) != '1:重置'):
                return None
        elif (screen.text((727, 842, 829, 888)) != ':关闭'
              or screen.text((1041, 840, 1197, 887)) != '3:立刻卖出'):
            return None
        icons = self._row(screen)
        if not icons:
            return None
        title = screen.text((630, 562, 1110, 607))
        if not title.endswith('情景') or title.endswith('暗淡情景') != (self.mode == 'deepnight'):
            return None
        card = ShopCard(screen, icons, title)
        if card.group_count() is None:
            return None
        if not self.complete and self.previous is not None and not card.has_new_text(self.previous.gray):
            return None  # 不把残留的上一件词条交给匹配器。
        return card

    def advance(self, card, sell):
        if self.complete:
            raise NavigationError('十连已处理完毕')
        first, _ = self._position()
        for i, icon in enumerate(card.icons, first):
            self.items[i] = icon.copy()
        if sell:
            del self.items[self.kept]
        else:
            self.kept += 1
        self.previous = card
