"""仓库的只读画面证据和菜单导航。这里没有标售、收藏或交易确认操作。"""

import re
import time
import unicodedata

import cv2
import numpy as np


class NavigationError(RuntimeError):
    """未看清目标、操作中断或游戏窗口状态改变，不能继续输入。"""


class RepositoryScreen:
    """每个实例对应一张完整的客户区截图。坐标以 1920×1080 为基准。"""

    HEROES = {'追踪者', '守护者', '铁之眼', '女爵', '无赖', '复仇者', '隐士', '执行者', '学者', '送葬者'}
    MAP_TITLE = (149, 120, 272, 154)
    MAP_HERO = (90, 299, 219, 339)
    MAP_RITUAL = (91, 407, 214, 449)
    MAP_MERCHANT = (92, 568, 257, 612)
    MERCHANT_TITLE = (135, 40, 330, 80)
    MERCHANT_BALANCE = (480, 100, 595, 135)
    PRODUCT_NAME = (755, 260, 1270, 317)
    PRODUCT_PRICES = ('600', '600', '1800', '1800')
    PRODUCTS = (('new', 'normal'), ('old', 'normal'), ('new', 'deepnight'), ('old', 'deepnight'))
    OFFLINE_STATUS = (1746, 949, 1883, 981)
    CONFIRM_HINT = (82, 991, 140, 1033)
    BACK_HINT = (159, 990, 237, 1033)
    CURRENCY = (1690, 986, 1866, 1035)
    CURRENCY_ICON = (1677, 1001, 1704, 1026)
    RITUAL_REGION = (130, 30, 280, 90)
    LIST_TITLE = (917, 156, 1031, 201)
    ACTIVE_TAB = (135, 122, 662, 156)
    SELL_REGION = (580, 130, 640, 160)
    SELL_HINT = (1722, 998, 1867, 1028)
    AMOUNT = (353, 379, 553, 428)
    FILTER_TITLE_REGION = (180, 55, 240, 99)
    SORT_TITLE = (288, 54, 378, 92)
    NORMAL_LABEL = (102, 853, 180, 900)
    DEEP_LABEL = (102, 902, 240, 951)
    NORMAL_CHECKBOX = (70, 865, 95, 890)
    DEEPNIGHT_CHECKBOX = (70, 915, 95, 940)
    COUNT_REGION = (1620, 730, 1675, 760)
    TOTAL_REGION = (1731, 730, 1807, 760)

    def __init__(self, frame, ocr, relative_check=None):
        if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3:
            raise NavigationError('无法读取游戏画面')
        h, w = frame.shape[:2]
        if w < 1280 or h < 720 or abs(w * 9 - h * 16) > 16:
            raise NavigationError('需要 1280×720 或更高的 16:9 游戏客户区')
        if ocr is None:
            raise NavigationError('OCR 尚未就绪')
        self.frame = frame
        self.ocr = ocr
        self._texts = {}
        self.relative_check = relative_check

    def crop(self, region):
        h, w = self.frame.shape[:2]
        x, y, right, bottom = region
        return self.frame[y*h//1080:bottom*h//1080, x*w//1920:right*w//1920]

    def text(self, region):
        if region not in self._texts:
            result = self.ocr.recognize_raw(self.crop(region))
            raw = ''.join(result['entries']) if result.get('success') else ''
            self._texts[region] = ''.join(unicodedata.normalize('NFKC', raw).split()).strip('_')
        return self._texts[region]

    def confirm_highlighted(self, left, right):
        """对话框中必须同时看到两个按钮，且光带位于左边的确定按钮。"""
        yes, no = self.crop(left), self.crop(right)
        return yes.mean() > no.mean() + 10 and yes.std() > 28 and no.std() > 10

    def _amount_matches(self, amount):
        expected = f'+{amount}'
        if self.text(self.AMOUNT) == expected:
            return True
        # 长数字偶尔会被裁掉一位。只用同一帧的不同边界复读，至少两处须逐字相符。
        x, y, u, v = self.AMOUNT
        return sum(self.text(box) == expected for box in (
            (x - 8, y - 1, u + 2, v + 1), (x + 3, y + 1, u - 3, v - 1),
            (x - 3, y + 2, u + 1, v - 2))) >= 2

    def _sale_dialog_visible(self):
        return ('卖出所选择' in self.text((836, 484, 1083, 514))
                or '您确定' in self.text((870, 515, 1041, 548))
                or self.text((692, 576, 793, 622)) == '确定')

    def sale_price(self, pending):
        price = self.text((969, 894, 1061, 929))
        if (re.fullmatch(r'[1-9][0-9]{0,5}', price) and self._amount_matches(pending)
                and not self._sale_dialog_visible()):
            return int(price)
        return None

    def sale_summary(self, count, amount, confirm):
        """+0 和筛选后剩余 0 件必须读到明确的零，不能将 OCR 失败当作零。"""
        if (self.menu() != '卖出' or self.text(self.COUNT_REGION) != str(count)
                or not self._amount_matches(amount)):
            return None
        total, held = self.text(self.TOTAL_REGION), self.text((375, 332, 542, 377))
        if (not re.fullmatch(r'[0-9]{1,4}', total) or not count <= int(total) <= 2000
                or not re.fullmatch(r'[0-9]{1,10}', held)
                or self.text((366, 434, 542, 480)) != str(int(held) + amount)):
            return None
        if confirm:
            if (amount <= 0 or self.text((795, 446, 1120, 486)).rstrip(',') != f'将以总共{amount}暗痕'
                    or self.text((836, 484, 1083, 514)).rstrip('。') != '卖出所选择的遗物'
                    or self.text((870, 515, 1041, 548)).rstrip('?') != '您确定吗'
                    or self.text((692, 576, 793, 622)) != '确定'
                    or self.text((1130, 576, 1230, 622)) != '取消'
                    or not self.confirm_highlighted((580, 574, 900, 628), (1020, 574, 1340, 628))):
                return None
        elif self._sale_dialog_visible():
            return None
        return int(held), int(total)

    def startup(self):
        """只认识明确的脱机流程。绝不把任意对话框或加载存档项当成继续游戏。"""
        if self.text((632, 251, 1287, 380)).upper().removesuffix('"') != 'ELDENRING':
            return None
        if self.text((862, 823, 1061, 877)) == '请按任一按钮':
            return 'title'
        if (self.text((845, 452, 1068, 500)).rstrip(',') == '发生联机问题'
                and self.text((822, 490, 1096, 536)).rstrip('。') == '无法使用联机模式'
                and self.text((903, 558, 1013, 607)) == '确定'):
            return 'connection'
        if (self.text((804, 420, 1113, 474)).rstrip('。') == '将以脱机模式开始游玩'
                and self.text((908, 586, 1011, 635)) == '确定'):
            return 'offline'
        if (self.text(self.OFFLINE_STATUS) == '脱机模式'
                and self.text((895, 779, 1025, 824)) == '继续游戏'
                and self.text((891, 823, 1028, 866)) == '加载游戏'):
            scores = []
            for y in (803, 846, 886, 928):
                glow = self.crop((808, y - 9, 889, y + 9)).astype(np.int16)
                scores.append(float(np.median(glow[:, :, 0] - glow[:, :, 2])))
            if scores[0] >= 25 and scores[0] >= max(scores[1:]) + 15:
                return 'continue'
        return None

    def menu(self):
        if self.text(self.LIST_TITLE) == '遗物一览':
            if self.text(self.RITUAL_REGION) == '遗物仪式':
                tab = self.text(self.ACTIVE_TAB)
                if tab in self.HEROES:
                    return tab
                if (tab == '卖出' and self.text(self.SELL_REGION) == '卖出'
                        and self.text(self.SELL_HINT).endswith('卖出')):
                    return '卖出'
            if (self.text(self.FILTER_TITLE_REGION) == '筛选'
                    and self.text(self.NORMAL_LABEL) == '遗物' and self.text(self.DEEP_LABEL) == '深层的遗物'):
                return '筛选'
            if self.text(self.SORT_TITLE) == '排序':
                return '排序'
            return None
        if self.text(self.MAP_TITLE) == '圆桌厅堂':
            if (self.text(self.MAP_HERO) == '出击角色' and self.text(self.MAP_RITUAL) == '遗物仪式'
                    and self.text(self.CONFIRM_HINT).endswith('确定') and self.text(self.BACK_HINT).endswith('关闭')):
                return 'map'
            return None
        if self.text(self.MERCHANT_TITLE) == '小壶商人巴萨':
            if (re.fullmatch(r'[0-9]{1,10}', self.text(self.MERCHANT_BALANCE))
                    and self.text((151, 142, 230, 184)) == '全部'
                    and self.text(self.CONFIRM_HINT).endswith('确定') and self.text(self.BACK_HINT).endswith('关闭')):
                return 'merchant'
            return None
        # 大厅没有常驻地名。货币数字、图标和无菜单提示只允许尝试一次 M；
        # 进入地图后仍需独立验证“圆桌厅堂”和目标行才能按确定。
        icon = self.crop(self.CURRENCY_ICON).astype(np.int16)
        blue = (icon[:, :, 0] > 125) & (icon[:, :, 0] - icon[:, :, 2] > 18)
        if (0.035 <= blue.mean() <= 0.25 and re.fullmatch(r'[0-9]{1,10}', self.text(self.CURRENCY))
                and not re.search(r'[\u4e00-\u9fff]', self.text(self.ACTIVE_TAB) + self.text((0, 986, 410, 1043)))):
            return 'hub'
        return None

    @classmethod
    def batch_price(cls, product):
        if product not in cls.PRODUCTS:
            raise NavigationError('无效的原石版本或模式')
        return 10 * int(cls.PRODUCT_PRICES[cls.PRODUCTS.index(product)])

    def merchant_row(self):
        # 数量框和十连结果页下方也能看到价格。不能据此再导航、购买或开始 SL。
        if (self.menu() != 'merchant' or self.text((830, 335, 1090, 382)) == '请选择购买的数量'
                or any('关闭' in self.text(box) for box in (
                    (727, 842, 829, 888), (686, 840, 780, 887), (864, 840, 1063, 888)))):
            return None
        name = self.text(self.PRODUCT_NAME)
        prices = tuple(self.text((142 + i * 114, 939, 198 + i * 114, 967)) for i in range(4))
        if name and all(re.fullmatch(r'[0-9]+', value) for value in prices):
            return name, prices
        return None

    def _product_highlight(self, index):
        # 成对的新版和旧版同名同价。必须在同一格的上、左、右三条边都看到蓝白高亮。
        x = 144 + index * 114
        for region, axis in (((x - 34, 836, x + 34, 843), 1),
                             ((x - 57, 853, x - 47, 927), 0),
                             ((x + 46, 853, x + 56, 927), 0)):
            lines = np.median(self.crop(region), axis=axis)
            brightest = lines[lines.mean(axis=1).argmax()]
            if brightest.mean() < 80 or brightest[0] - brightest[2] < 12:
                return False
        return True

    def selected_product(self):
        row = self.merchant_row()
        if not row or row[1] != self.PRODUCT_PRICES:
            return None
        selected = [item for i, item in enumerate(self.PRODUCTS) if self._product_highlight(i)]
        if len(selected) != 1:
            return None
        return selected[0] if row[0] == self.product_name(selected[0]) else None

    @staticmethod
    def product_name(product):
        return '情景原石' if product[1] == 'normal' else '暗淡情景原石'

    def purchase_prompt(self, product, quantity, balance):
        """仅放行同一商品、原余额和确切的数量与总价；不根据等待时长推断。"""
        if (quantity in (1, 10) and self.menu() == 'merchant'
                and self.text(self.MERCHANT_BALANCE) == str(balance)
                and self.text((830, 335, 1090, 382)) == '请选择购买的数量'
                and self.text((792, 417, 998, 463)) == self.product_name(product)
                and self.text((1168, 473, 1268, 514)) == f'{quantity}/10'
                and self.text((1196, 514, 1265, 555)) == str(self.batch_price(product) * quantity // 10)
                and self.text((796, 700, 950, 739)).endswith('返回')
                and self.text((701, 628, 812, 670)) == '确定'
                and self.text((1103, 628, 1212, 670)) == '取消'
                and self.confirm_highlighted((598, 623, 920, 678), (998, 623, 1322, 678))):
            return quantity
        return None

    def _highlighted(self, index):
        # 逐行比较文字右侧的光带；只识别到目的地文字不算选中。
        scores = []
        for row in range(14):
            y = round(268 + row * 53.5)
            strip = self.crop((255, y - 14, 306, y + 14)).astype(np.int16)
            scores.append(float(np.median(strip[:, :, 0] - strip[:, :, 2])))
        target = scores.pop(index)
        return target >= 18 and target >= max(scores) + 5

    def ritual_highlighted(self):
        return self.text(self.MAP_RITUAL) == '遗物仪式' and self._highlighted(3)

    def merchant_highlighted(self):
        return self.text(self.MAP_MERCHANT) == '小壶商人巴萨' and self._highlighted(6)

    @staticmethod
    def checkbox(image, relative_check=None):
        """有效底色与勾选标记分开验证；黑屏、过曝和不确定均不能当未勾选。"""
        if image is None or not image.size or image.ndim != 3 or image.shape[2] != 3:
            return None
        h, w = image.shape[:2]
        y, x = int(h * 0.24), int(w * 0.24)
        if min(y, x) < 2:
            return None
        gray = cv2.cvtColor(image[y:h-y, x:w-x], cv2.COLOR_BGR2GRAY)
        mean, std = float(gray.mean()), float(gray.std())
        if relative_check is not None:
            # 相对亮度模式下仍需有可靠底色，微弱或残缺的勾号不可当作空框。
            if not 18 <= float(np.percentile(gray, 20)) <= 185:
                return None
            if relative_check(image):
                return True
            return False if std < 10 else None
        if 35 <= mean <= 72 and std < 10:
            return False
        if 85 <= mean <= 148 and std >= 23 and gray.max() >= 160:
            return True
        return None

    def filter_highlighted(self, normal):
        # 鼠标坐标不等于游戏焦点。只取文字和勾选框右侧的行底色。
        scores = []
        for box in (self.NORMAL_CHECKBOX, self.DEEPNIGHT_CHECKBOX):
            y = (box[1] + box[3]) // 2
            strip = self.crop((281, y - 10, 405, y + 10)).astype(np.int16)
            scores.append(float(np.median(strip[:, :, 0] - strip[:, :, 2])))
        target, other = scores if normal else reversed(scores)
        return target >= 24 and other <= 18

    def checkboxes(self):
        return tuple(self.checkbox(self.crop(box), self.relative_check)
                     for box in (self.NORMAL_CHECKBOX, self.DEEPNIGHT_CHECKBOX))

    def count(self):
        values = self.text(self.COUNT_REGION), self.text(self.TOTAL_REGION)
        if not all(re.fullmatch(r'[1-9][0-9]{0,3}', v) for v in values):
            return 0
        count, total = map(int, values)
        return count if count <= total else 0


class RepositoryNavigator:
    """每次输入后仅轮询新截图，不用重复按键探测是否成功。"""

    def __init__(self, owner, controls, log):
        self.owner = owner
        self.controls = controls
        self.log = log

    def _wait(self, accept, message, *, stable=2, timeout=5):
        deadline = time.monotonic() + timeout
        previous, seen = None, 0
        for _ in range(max(25, int(timeout * 10))):
            self.owner.check_active()
            screen = self.owner.read_screen()
            page = screen.menu()
            if page == '卖出':
                self._clean_sell(screen)  # 两帧都必须无待售，不能只看最后一帧。
            value = accept(screen, page)
            self.owner.check_active()
            if time.monotonic() >= deadline:
                break
            seen = (seen + 1 if previous == value else 1) if value else 0
            if seen >= stable:
                return screen
            previous = value
            time.sleep(0.1)
        raise NavigationError(message)

    def _key(self, key):
        self.owner.check_active()
        self.controls.press_key(key, duration=0.25)

    def _hover(self, x, y):
        left, top, w, h = self.owner.check_active()
        xy = left + int(x * w / 1920), top + int(y * h / 1080)
        self.owner.move_pointer(xy)
        time.sleep(0.2)
        self.owner.assert_pointer(xy)
        return xy

    @staticmethod
    def _clean_sell(screen):
        if screen.text(screen.AMOUNT) != '+0':
            raise NavigationError('无法确认待售金额为 +0。请先检查并清空已选中的遗物')

    def _start_screen(self, valid, *, reload_save=False):
        steps = {'title': {'connection', 'offline', 'continue'},
                 'connection': {'offline', 'continue'}, 'offline': {'continue'}, 'continue': {'hub'}}
        allowed = set(steps) if reload_save else valid | set(steps)
        timeout = 90
        while True:
            def accept(s, page):
                state = page or s.startup()
                return state if state in allowed else None

            screen = self._wait(accept, '未确认脱机流程或目标画面，已停止，未重复按键', timeout=timeout)
            stage = screen.menu() or screen.startup()
            if stage in valid:
                return screen
            allowed = steps[stage]
            timeout = 90 if stage == 'continue' else 18
            self.log({'title': '已确认标题画面', 'connection': '已确认无法使用联机模式',
                      'offline': '已确认脱机提示', 'continue': '已确认脱机模式及继续游戏高亮'}[stage], 'INFO')
            self._key('f')

    def _open_destination(self, merchant):
        destination = '小壶商人巴萨' if merchant else '遗物仪式'
        valid = {'merchant'} if merchant else RepositoryScreen.HEROES | {'卖出'}
        screen = self._start_screen(valid | {'hub', 'map'})
        if screen.menu() == 'hub':
            # 读档时暗痕从零滚动到余额。页面标识连续相同，不等于大厅加载完成。
            self._wait(lambda s, p: s.text(s.CURRENCY) if p == 'hub' else None,
                       '圆桌厅堂暗痕尚未稳定，未发送 M', stable=3, timeout=8)
            self.log('打开地图，核对圆桌厅堂…', 'INFO')
            self._key('m')
            screen = self._wait(lambda s, p: p == 'map', '未识别到圆桌厅堂地图，未执行传送')
        if screen.menu() == 'map':
            self.log(f'定位地图上的{destination}…', 'INFO')
            point = self._hover(170, 590) if merchant else self._hover(149, 428.5)

            def selected(s, page):
                return page == 'map' and (s.merchant_highlighted() if merchant else s.ritual_highlighted())

            self._wait(selected, f'未能确认{destination}已高亮，未按确定')
            self.owner.assert_pointer(point)
            self._key('f')
            screen = self._wait(lambda s, p: p if p in valid else None, f'未进入{destination}，已停止', timeout=10)
        return screen

    def wait_for_title(self):
        self._wait(lambda s, p: s.startup() == 'title' if p is None else False,
                   '未确认标题画面，未还原存档', timeout=45)

    def continue_offline(self):
        return self._start_screen({'hub'}, reload_save=True)

    def open_merchant(self):
        return self._open_destination(True)

    def find_products(self):
        visited = set()

        def changed(screen, page):
            row = screen.merchant_row() if page == 'merchant' else None
            return row if row not in visited else None

        for step in range(41):
            screen = self._wait(changed, '无法核对商品或上移未生效，未继续按键')
            row = screen.merchant_row()
            if row[1] == screen.PRODUCT_PRICES:
                self.log(f'已确认情景原石价格行（上移 {step} 次）', 'INFO')
                return
            if step == 40:
                break
            visited.add(row)
            self._key('up')
        raise NavigationError('未找到情景原石')

    def merchant_balance(self):
        def verified(screen, page):
            row = screen.merchant_row() if page == 'merchant' else None
            if row and row[1] == screen.PRODUCT_PRICES:
                return screen.text(screen.MERCHANT_BALANCE)
            return None

        screen = self._wait(verified, '未能确认商品列表和稳定的暗痕余额，未购买或还原存档')
        return int(screen.text(screen.MERCHANT_BALANCE))

    def assert_product(self, product):
        def selected(screen, page):
            if page == 'merchant' and screen.selected_product() == product:
                return screen.text(screen.MERCHANT_BALANCE)
            return None

        screen = self._wait(selected, '未确认原石名称、版本、价格和唯一高亮，未按购买键')
        balance = int(screen.text(screen.MERCHANT_BALANCE))
        if balance < screen.batch_price(product):
            raise NavigationError('暗痕不足十连购买，未发送购买键')
        return balance

    def open_sell(self, max_attempts=10):
        ritual = RepositoryScreen.HEROES | {'卖出'}
        screen = self._open_destination(False)

        visited = set()
        while screen.menu() != '卖出':
            tab = screen.menu()
            if tab not in RepositoryScreen.HEROES or tab in visited or len(visited) >= max_attempts:
                raise NavigationError('未能确认遗物仪式页签，已停止切换')
            visited.add(tab)
            self.log(f'已确认{tab}页，切换至上一页签…', 'INFO')
            self._key('f1')
            screen = self._wait(lambda s, p: p if p in ritual and p != tab else None, '未检测到页签改变，未重复按键')
        self.owner.check_active()
        return screen

    def apply(self, mode):
        if mode not in ('normal', 'deepnight'):
            raise NavigationError('未知的仓库筛选模式')
        self.open_sell()
        self._key('4')
        panel = self._wait(lambda s, p: p if p in ('排序', '筛选') else None, '未识别到筛选或排序面板')
        if panel.menu() == '排序':
            self._key('f1')
            self._wait(lambda s, p: p == '筛选', '无法从排序切换到筛选')
        self._key('1')

        def cleared(s, p):
            return p == '筛选' and s.checkboxes() == (False, False)

        self._wait(cleared, '未确认两项筛选均已清空')
        normal = mode == 'normal'
        box = panel.NORMAL_CHECKBOX if normal else panel.DEEPNIGHT_CHECKBOX
        point = self._hover((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        self._wait(lambda s, p: cleared(s, p) and s.filter_highlighted(normal),
                   '未确认目标筛选行高亮且两项均未勾选，未发送选择键')
        self.owner.assert_pointer(point)
        self._key('f')
        self._wait(lambda s, p: p == '筛选' and s.checkboxes() == (normal, not normal),
                   '无法同时确认普通和深层遗物的勾选状态，未开始清理')
        self._key('q')
        screen = self._wait(lambda s, p: s.count() if p == '卖出' else 0, '未确认卖出页或筛选结果为空')
        self._hover(975, 255)
        self.owner.check_active()
        return screen
