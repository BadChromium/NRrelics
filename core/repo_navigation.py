"""仓库顺序导航：确认光标、可见网格的位移，以及独立截图的详情一致性。"""

from dataclasses import dataclass

import cv2
import numpy as np

from core.repository_navigation import RepositoryScreen


@dataclass(frozen=True)
class NavigationCheck:
    confirmed: bool
    box: tuple
    evidence: str
    detail_change: float = 0.0
    detail_icon_change: float = 0.0
    sale_change: float = 0.0
    card_change: float = 0.0
    detected_box: tuple | None = None
    cursor_checked: bool = False


class RepositoryNavigation:
    """按已发出的 F/右键追踪格子，再用画面确认动作结果。"""

    # 坐标基于 1920x1080 游戏客户区。文字和详情大图标分别比较。
    DETAIL_REGION = (1070, 770, 1700, 968)
    DETAIL_ICON_REGION = (930, 750, 1055, 890)
    # 左侧待售出金额：按 F 成功后会从 +0 变成相应金额。
    SALE_REGION = (465, 380, 545, 430)
    DETAIL_CHANGE_MIN = 2.0
    DETAIL_ICON_CHANGE_MIN = 3.0
    CARD_CHANGE_MIN = 3.0
    COLUMNS = 8
    # 平时滚动让光标停在第 4 行；到仓库最后一行时滚动到头，光标进入第 5 行。
    CURSOR_ROWS = 4

    def __init__(self, total_items: int | None = None, experimental=False):
        self.experimental = experimental
        self.index = 0
        self.total_items = total_items if total_items and total_items > 0 else None
        self.previous_detail = None
        self.previous_detail_icon = None
        self.previous_sale = None
        self.previous_card = None
        self.pending_action = None
        self.manual_cell = None
        self.previous_box = None
        self.previous_grid = None

    @staticmethod
    def _crop_gray(image, region):
        h, w = image.shape[:2]
        x1, y1, x2, y2 = region
        x1, x2 = round(x1 * w / 1920), round(x2 * w / 1920)
        y1, y2 = round(y1 * h / 1080), round(y2 * h / 1080)
        return cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)

    @staticmethod
    def _change(previous, current):
        if previous is None or previous.shape != current.shape:
            return 0.0
        return float(np.mean(cv2.absdiff(previous, current)))

    @staticmethod
    def _grid_box(image, row, column):
        h, w = image.shape[:2]
        return (round((928 + 110 * column) * w / 1920),
                round((209 + 106 * row) * h / 1080),
                round(92 * w / 1920), round(94 * h / 1080))

    def expected_box(self, image):
        if self.manual_cell is not None:
            return self._grid_box(image, *self.manual_cell)
        column = self.index % self.COLUMNS
        row = min(self.index // self.COLUMNS, self.CURSOR_ROWS - 1)
        if self.total_items and self.total_items > self.CURSOR_ROWS * self.COLUMNS:
            final_row_start = ((self.total_items - 1) // self.COLUMNS) * self.COLUMNS
            if self.index >= final_row_start:
                row = self.CURSOR_ROWS
        return self._grid_box(image, row, column)

    def reanchor(self, image, detected):
        """手动滚动后只锚定可见格子，不从屏幕行号推算绝对库存序号。"""
        if self.pending_action == "sale" and self.previous_box and self._cursor_at_expected(detected, self.previous_box):
            return False
        # 在预计格恢复也不能把滚错一行的画面重新解释为正确的一步。
        expected = self.expected_box(image)
        if (self.pending_action is not None and self._cursor_at_expected(detected, expected)
                and not self._motion_confirmed(image, expected)):
            return False
        for row in range(5):
            for column in range(self.COLUMNS):
                if self._cursor_at_expected(detected, self._grid_box(image, row, column)):
                    self.manual_cell = (row, column)
                    self.pending_action = None
                    return True
        return False

    @staticmethod
    def _grid_strip(image):
        """提取五行的中间六列。按 1080p 缩小一半：每排 53 像素，每列 55 像素。"""
        h, w = image.shape[:2]
        strip = image[round(209*h/1080):round(739*h/1080), round(1030*w/1920):round(1690*w/1920)]
        return cv2.resize(strip, (330, 265), interpolation=cv2.INTER_AREA)

    @staticmethod
    def _grid_matches(previous, current, rows):
        """仅比较该位移下两帧重叠的部分；正值为向上滚动。"""
        if rows < 0:
            previous, current = current, previous
        shift = abs(rows) * 53
        end = previous.shape[0] - 5
        # 常规移动时新旧高亮最多影响两列。只有一排重叠时证据较少，要求至少五列。
        required = 5 if abs(rows) == 4 else 4
        votes = 0
        for column in range(6):
            x = column * 55
            a = previous[shift+5:end, x+3:x+53]
            b = current[5:end-shift, x+3:x+53]
            # 允许个别列的高亮及勾选变化。纯色模板也会得到 1.0，不能当作证据。
            # 同形异色的遗物在灰度下也可能高度相似，尤其是只重叠一排时。
            gray_a = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
            if cv2.meanStdDev(gray_a)[1][0, 0] >= 3:
                gray_b = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
                if (cv2.matchTemplate(gray_b, gray_a, cv2.TM_CCOEFF_NORMED)[0, 0] >= 0.90
                        and cv2.matchTemplate(b, a, cv2.TM_CCOEFF_NORMED)[0, 0] >= 0.90):
                    votes += 1
            if votes >= required:
                return True
            if votes + (5 - column) < required:
                return False
        return False

    def _motion_confirmed(self, image, box):
        if self.previous_grid is None:
            return True  # 列表不超过可见的五行，不会整行滚动。
        # 只有从末列回到同一行的首列时应该上移一排；进入可见末行时不再滚动。
        expected = int(box[0] < self.previous_box[0] and box[1] == self.previous_box[1])
        grid = self._grid_strip(image)
        if not self._grid_matches(self.previous_grid, grid, expected):
            return False
        # 周期图案可能同时支持多种距离；五行视口内只要存在另一种解释就不放行。
        return not any(self._grid_matches(self.previous_grid, grid, rows)
                       for rows in range(-4, 5) if rows != expected)

    @staticmethod
    def _card_gray(image, box):
        x, y, w, h = box
        margin_x, margin_y = round(w * 0.13), round(h * 0.13)
        card = image[y + margin_y:y + h - margin_y,
                     x + margin_x:x + w - margin_x]
        return cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)

    @staticmethod
    def _cursor_at_expected(detected, expected):
        if detected is None:
            return False
        x, y, w, h = detected
        ex, ey, ew, eh = expected
        return (abs(x + w / 2 - ex - ew / 2) <= ew * 0.4
                and abs(y + h / 2 - ey - eh / 2) <= eh * 0.4)

    def check(self, image, detector, scale_x=1.0, scale_y=1.0, *, defer_detail=False):
        """始终核对光标和位移。调用方有六行原图时，由其决定是否需要复拍。"""
        box = self.expected_box(image)
        if self.pending_action is None:
            return NavigationCheck(True, box, "首件遗物")

        detail_change = self._change(
            self.previous_detail, self._crop_gray(image, self.DETAIL_REGION))
        detail_icon_change = self._change(
            self.previous_detail_icon, self._crop_gray(image, self.DETAIL_ICON_REGION))
        sale_change = self._change(
            self.previous_sale, self._crop_gray(image, self.SALE_REGION))
        card_change = self._change(
            self.previous_card, self._card_gray(image, box))
        detected, _ = detector.detect_cursor(image, scale_x, scale_y)
        last_row = self.manual_cell == (3, 0) and self._cursor_at_expected(detected, self._grid_box(image, 4, 0))
        if last_row:
            box = self._grid_box(image, 4, 0)
            card_change = self._change(self.previous_card, self._card_gray(image, box))
        if not self._cursor_at_expected(detected, box):
            return NavigationCheck(False, box, "光标未到预计下一格", detail_change,
                                   detail_icon_change, sale_change, card_change, detected, True)
        if not self._motion_confirmed(image, box):
            return NavigationCheck(False, box, "未确认列表滚动距离", detail_change,
                                   detail_icon_change, sale_change, card_change, detected, True)
        # 相邻遗物可能仅一行短词条不同，整块均值会被空白稀释。
        current_detail = self._crop_gray(image, self.DETAIL_REGION)
        local_change = 0.0
        if self.experimental and self.previous_detail is not None and self.previous_detail.shape == current_detail.shape:
            difference = cv2.absdiff(self.previous_detail, current_detail)
            band = max(1, round(24 * image.shape[0] / 1080))
            local_change = max(float(np.mean(difference[y:y + band]))
                               for y in range(0, difference.shape[0], band))
        if not defer_detail and card_change >= self.CARD_CHANGE_MIN:
            if (detail_change < self.DETAIL_CHANGE_MIN
                    and detail_icon_change < self.DETAIL_ICON_CHANGE_MIN
                    and local_change < 3.0):
                # 光标已前进，但详情仍显示旧内容；暂不使用这帧做 OCR。
                return NavigationCheck(False, box, "详情尚未刷新", detail_change,
                                       detail_icon_change, sale_change, card_change, detected, True)
        if last_row:
            self.manual_cell = (4, 0)
        return NavigationCheck(True, box, "光标位于预计下一格", detail_change,
                               detail_icon_change, sale_change, card_change, detected, True)

    def expect_next(self, image, action):
        """在按 F 或右键之后调用；只保存小图，不保存完整截图。"""
        if action not in ("sale", "right"):
            raise ValueError(f"未知导航动作: {action}")
        self.previous_detail = self._crop_gray(image, self.DETAIL_REGION)
        self.previous_detail_icon = self._crop_gray(image, self.DETAIL_ICON_REGION)
        self.previous_sale = self._crop_gray(image, self.SALE_REGION)
        self.previous_box = self.expected_box(image)
        scrollable = (self.total_items is not None and self.total_items > (self.CURSOR_ROWS + 1) * self.COLUMNS)
        self.previous_grid = self._grid_strip(image) if scrollable else None
        self.previous_card = self._card_gray(image, self.previous_box)
        self.pending_action = action
        self.index += 1
        if self.manual_cell is not None:
            row, column = self.manual_cell
            if column == self.COLUMNS - 1:
                # 第四行换行时列表通常滚动，最后一行由下一帧实际光标确认。
                self.manual_cell = (row if row == 3 else row + 1, 0)
            else:
                self.manual_cell = (row, column + 1)


class AffixEvidence:
    """按物理行检查词条来源；仓库与商店只在图标位置上有差异。"""

    def __init__(self, image, lines):
        if len(lines) != 6 or any(not line.size for line in lines):
            raise ValueError("缺少完整的六行词条画面")
        self.image = image
        self.lines = lines
        self.gray = tuple(cv2.cvtColor(line, cv2.COLOR_BGR2GRAY) for line in lines)

    @staticmethod
    def _written(row):
        # 空槽也会画短横线；按相对背景的笔画面积区分，不能只看最亮像素。
        return np.count_nonzero(row > cv2.mean(row)[0] + 30) > row.size * 0.004

    def group_count(self):
        """逐组核对左侧独立图标和首行，防止把尚未出现的文字当作空槽。"""
        count = 0
        x, right, top, step = self.GROUP_ICONS
        for i in range(3):
            y = top + i * step
            icon = RepositoryNavigation._crop_gray(self.image, (x, y-9, right, y+9))
            contrast = cv2.meanStdDev(icon)[1][0, 0]
            filled = self._written(self.gray[2*i])
            if filled:
                if contrast < 12 or i != count:
                    return None
                count += 1
            elif contrast > 6 or self._written(self.gray[2*i+1]):
                return None
        return count or None

    def ocr_issue(self, observation, curse_layout=None):
        """检查当前图标数、物理行与识别顺序。缺行不补猜，更不能按空条处理。"""
        count = self.group_count()
        if count is None or observation.get('positive_count') != count:
            return '识别词条数与当前图标数不一致'
        # 深夜的下一行可能是真的空白，也可能是上一帧残留的空白。
        # 要逐组检查，不能让别组的负面词条补足总数。
        groups = []
        for entry in observation['affixes']:
            line = entry.get('source_line')
            if type(line) is not int or not 0 <= line < 6 or not self._written(self.gray[line]):
                return '未确认词条来源行'
            if entry['is_positive']:
                if line != 2 * len(groups):
                    return '正面词条位置异常'
                groups.append([entry['cleaned_text'], False])
            elif curse_layout is None or not groups or groups[-1][1] or line // 2 != len(groups) - 1:
                return '负面词条位置异常'
            else:
                # 短词条的负面效果也可能用竖线隔开，与正面词条同一行。
                groups[-1][1] = True
        if len(groups) != count or observation.get('negative_count') != sum(pair[1] for pair in groups):
            return '词条分组不完整'
        if curse_layout is None:
            return None
        for i, (name, negative) in enumerate(groups):
            required = curse_layout.get(name)
            if required is None:
                return f'无法核对第 {i+1} 组深夜负面词条'
            if required != negative:
                return f'第 {i+1} 组深夜负面词条与画面或参数不一致'
        return None

    @staticmethod
    def _same_line(before, after):
        # 忽略零星闪烁；复拍时再用 agrees 核对全部字形。
        diff = cv2.medianBlur(cv2.absdiff(before, after), 3)
        return np.count_nonzero(diff > 24) < 8

    def has_new_text(self, previous):
        """跨件看六行整体：文字出现、改变或消失都算，纯空白区的抖动不算。"""
        if previous is None:
            return True
        if any(a.shape != b.shape for a, b in zip(previous, self.gray, strict=True)):
            return False
        return any((self._written(before) or self._written(after))
                   and not self._same_line(before, after)
                   for before, after in zip(previous, self.gray, strict=True))


class CardEvidence(AffixEvidence):
    """一帧中的当前格及详情。跨物品只保留六行灰度图，不用词条判断物品身份。"""

    GROUP_ICONS = (1082, 1102, 826, 60)

    def __init__(self, image, box, state, lines):
        super().__init__(image, lines)
        self.box = box
        self.state = state
        self.grid = cv2.cvtColor(RepositoryNavigation._grid_strip(image), cv2.COLOR_BGR2GRAY)
        self.header = RepositoryNavigation._crop_gray(image, RepositoryScreen.SELL_REGION)

    def agrees(self, other, *, toggled=False):
        """同一格的两次独立采集：每个物理行都要稳定，包括空行和小等级后缀。"""
        nav = RepositoryNavigation
        if (self.image.shape != other.image.shape or np.shares_memory(self.image, other.image)
                or not nav._cursor_at_expected(other.box, self.box)
                or (not toggled and self.state != other.state)
                or nav._change(self.header, other.header) >= 5
                or nav._change(self.grid, other.grid) >= 3):
            return False
        # 边框检测可能有像素级抖动，两次均裁同一区域；切换收藏会改变该格的亮度。
        if not toggled and nav._change(nav._card_gray(self.image, self.box),
                                       nav._card_gray(other.image, self.box)) >= nav.CARD_CHANGE_MIN:
            return False
        for a, b in zip(self.gray, other.gray, strict=True):
            if a.shape != b.shape or cv2.norm(a, b, cv2.NORM_INF) > 16:
                return False
        for region in (nav.DETAIL_ICON_REGION, (1070, 770, 1700, 805), (1076, 810, 1106, 978),
                       (928, 893, 1055, 931), RepositoryScreen.COUNT_REGION, RepositoryScreen.AMOUNT):
            if nav._change(nav._crop_gray(self.image, region), nav._crop_gray(other.image, region)) >= 2:
                return False
        return True
