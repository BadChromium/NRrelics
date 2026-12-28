"""自动化操作模块"""

import pyautogui
import pydirectinput
import time
import cv2
import numpy as np
import pygetwindow as gw
import win32gui
import win32process
import os
from PIL import ImageGrab
from typing import Tuple, Optional
from datetime import datetime
from core.utils import log_debug
from core.repository_navigation import NavigationError, RepositoryNavigator, RepositoryScreen


class AutomationController:
    """键鼠操作控制器"""

    @staticmethod
    def press_key(key: str, duration: float = 0.1):
        """按下按键"""
        if not pydirectinput.press(key):
            raise NavigationError(f"无法确认导航按键 {key} 是否送达，已停止，不会重发")
        time.sleep(duration)

    @staticmethod
    def move_mouse(x: int, y: int):
        """移动鼠标"""
        pyautogui.moveTo(x, y)

    @staticmethod
    def click(x: int, y: int, button: str = 'left'):
        """点击鼠标（先移动再点击，兼容游戏窗口）"""
        pyautogui.moveTo(x, y)
        time.sleep(0.1)
        pyautogui.click()

    @staticmethod
    def screenshot():
        """截图"""
        return pyautogui.screenshot()


class RepositoryFilter:
    """仓库筛选控制器"""

    # 基准分辨率 (1080p)
    BASE_WIDTH = 1920
    BASE_HEIGHT = 1080

    # 筛选和导航与截图识别共用一组基准坐标。
    RITUAL_REGION = RepositoryScreen.RITUAL_REGION
    SELL_REGION = RepositoryScreen.SELL_REGION
    FILTER_REGION = (50, 850, 250, 960)
    FILTER_TITLE_REGION = RepositoryScreen.FILTER_TITLE_REGION
    AFFIX_REGION = (1105, 800, 1805, 1000)
    COUNT_REGION = RepositoryScreen.COUNT_REGION
    FIRST_RELIC_POS = (975, 255)
    NORMAL_CHECKBOX = RepositoryScreen.NORMAL_CHECKBOX
    DEEPNIGHT_CHECKBOX = RepositoryScreen.DEEPNIGHT_CHECKBOX
    GAME_CLASS = 'ELDEN RING NIGHTREIGN'
    _binding = None
    started_game = False
    _expected_game = None
    filtered_count = 0

    # 六行单行ROI区域配置（用于单行OCR识别）
    # X轴范围
    LINE_ROI_X_START = 1107
    LINE_ROI_X_END = 1700

    # Y轴范围：这 6 行文本其实分为 3 组，组与组之间有轻微的缝隙
    LINE_ROI_COORDS = [
        # 第一组
        (810, 833),   # 第 1 行
        (833, 858),   # 第 2 行

        # 第二组
        (870, 893),   # 第 3 行
        (893, 917),   # 第 4 行

        # 第三组
        (930, 954),   # 第 5 行
        (954, 978)    # 第 6 行
    ]

    # 调试目录
    DEBUG_DIR = "debug_ocr"

    def __init__(self, ocr_engine=None, settings=None):
        """
        初始化仓库筛选控制器

        Args:
            ocr_engine: OCR引擎实例，用于文字识别
            settings: 设置字典（不再使用game_resolution字段）
        """
        self.ocr_engine = ocr_engine
        self.settings = settings or {}
        self.game_window = self._find_game_window()
        self.scale_x, self.scale_y = self._calculate_scale_factors()

        # 创建调试目录
        if not os.path.exists(self.DEBUG_DIR):
            os.makedirs(self.DEBUG_DIR)

    def refresh_window_info(self):
        """
        刷新游戏窗口位置和分辨率信息

        在开始清理前调用，确保窗口位置和缩放因子是最新的
        """
        self.game_window = self._find_game_window()
        self.scale_x, self.scale_y = self._calculate_scale_factors()

    def _find_game_window(self, *, strict=False) -> Optional[gw.Win32Window]:
        """不要把标题中含游戏名的文件夹或浏览器识别为游戏。"""
        try:
            matches = []
            for window in gw.getAllWindows():
                if ('NIGHTREIGN' in window.title.upper() and
                        win32gui.GetClassName(window._hWnd) == self.GAME_CLASS):
                    matches.append(window)
            if len(matches) == 1:
                return matches[0]
            if strict and matches:
                raise NavigationError('找到多个游戏窗口，已停止')
        except Exception as exc:
            if strict:
                raise
            log_debug(f"[警告] 查找游戏窗口失败: {exc}")
        return None

    def prepare_window(self, cancelled, log):
        from core.game_start import locate_game
        if self._binding:
            raise NavigationError('上一轮窗口尚未释放，不能重新启动')
        self._expected_game = None
        self._expected_game = locate_game(self, cancelled, log)
        self.scale_x, self.scale_y = self._calculate_scale_factors()

    @staticmethod
    def valid_client_rect(rect):
        return bool(rect and rect[2] >= 1280 and rect[3] >= 720
                    and abs(rect[2] * 9 - rect[3] * 16) <= 16)

    def bind_game(self, cancelled, log):
        """固定本次会话的窗口、进程和客户区。绝不强行切换前台窗口。"""
        rect = self._get_client_rect_screen_coords()
        if not self.valid_client_rect(rect):
            raise NavigationError('游戏客户区无效，请使用 16:9 窗口或无边框窗口')
        hwnd = self.game_window._hWnd
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        if self._expected_game and self._expected_game != (hwnd, pid):
            raise NavigationError('准备期间游戏窗口或进程已改变')
        self._binding = hwnd, pid, rect
        self._cancelled = cancelled
        self._log = log
        self.filtered_count = 0
        try:
            self.check_active()
        except Exception:
            self.release_game()
            raise

    def release_game(self):
        self.started_game = False
        self._binding = self._cancelled = self._log = self._expected_game = None
        self.filtered_count = 0

    def check_active(self):
        """截图前后及每次输入前检查；窗口移动、失焦、最小化或用户停止都要中止。"""
        if not self._binding or self._cancelled():
            raise NavigationError('游戏操作已停止')
        hwnd, pid, rect = self._binding
        if (self.game_window._hWnd != hwnd or not win32gui.IsWindow(hwnd)
                or win32gui.GetClassName(hwnd) != self.GAME_CLASS
                or win32process.GetWindowThreadProcessId(hwnd)[1] != pid):
            raise NavigationError('游戏窗口或进程已改变，已停止输入')
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            raise NavigationError('游戏窗口已隐藏或最小化，已停止输入')
        if win32gui.GetForegroundWindow() != hwnd:
            raise NavigationError('游戏失去焦点，已停止输入')
        if self._get_client_rect_screen_coords() != rect:
            raise NavigationError('游戏窗口位置或大小改变，已停止输入')
        return rect

    def move_pointer(self, point):
        # 重开菜单后，系统鼠标可能还在目标位置，游戏焦点却已重置。
        # 同坐标定位不会触发悬停，先在同一行/格内短移，绝不补发选择键。
        _, _, width, _ = self.check_active()
        if max(abs(a - b) for a, b in zip(win32gui.GetCursorPos(), point)) <= 3:
            offset = point[0] + int(16 * width / self.BASE_WIDTH), point[1]
            AutomationController.move_mouse(*offset)
            self.assert_pointer(offset)
        self.check_active()
        AutomationController.move_mouse(*point)

    def assert_pointer(self, point):
        self.check_active()
        pos = win32gui.GetCursorPos()
        if (max(abs(a - b) for a, b in zip(pos, point)) > 3
                or win32gui.WindowFromPoint(pos) != self._binding[0]):
            raise NavigationError('鼠标未到达游戏内目标或被其他窗口遮挡，已停止输入')

    def _calculate_scale_factors(self) -> Tuple[float, float]:
        """计算当前分辨率相对于基准分辨率的缩放因子（动态检测窗口客户区分辨率）"""
        # 获取窗口客户区信息
        client_rect = self._get_client_rect_screen_coords()

        if client_rect:
            # 使用客户区的宽度和高度
            _, _, window_width, window_height = client_rect
        else:
            # 如果无法获取客户区信息，使用默认分辨率
            log_debug("[警告] 无法获取窗口客户区信息，使用默认分辨率 1920x1080")
            window_width = 1920
            window_height = 1080

        scale_x = window_width / self.BASE_WIDTH
        scale_y = window_height / self.BASE_HEIGHT

        # 输出缩放因子信息
        log_debug("=" * 60)
        log_debug("[分辨率缩放信息]")
        log_debug(f"  基准分辨率: {self.BASE_WIDTH}x{self.BASE_HEIGHT}")
        log_debug(f"  检测到的游戏窗口客户区分辨率: {window_width}x{window_height}")
        log_debug(f"  缩放因子 X: {scale_x:.4f} ({window_width}/{self.BASE_WIDTH})")
        log_debug(f"  缩放因子 Y: {scale_y:.4f} ({window_height}/{self.BASE_HEIGHT})")
        log_debug("=" * 60)

        return scale_x, scale_y

    def validate_game_resolution(self, log) -> bool:
        """Check the game client area's real size before automated input."""
        self.refresh_window_info()
        client_rect = self._get_client_rect_screen_coords()
        if client_rect is None or client_rect[2] <= 0 or client_rect[3] <= 0:
            log("无法读取游戏窗口的实际分辨率，已停止。请确认游戏窗口可见。", "ERROR")
            return False

        _, _, width, height = client_rect
        # Tolerate one pixel of rounding in the reported client height.
        if abs(width * 9 - height * 16) > 16:
            log(f"游戏实际分辨率为 {width}x{height}，不是 16:9，已停止。"
                "建议使用 3840x2160、1920x1080 或 1280x720 窗口或无边框窗口。", "ERROR")
            return False

        log(f"游戏实际分辨率：{width}x{height}（16:9）", "INFO")
        return True

    def _scale_region(self, region: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
        """根据缩放因子调整区域坐标（分别使用X和Y缩放因子）"""
        x1, y1, x2, y2 = region
        return (
            int(x1 * self.scale_x),
            int(y1 * self.scale_y),
            int(x2 * self.scale_x),
            int(y2 * self.scale_y)
        )

    def _get_client_rect_screen_coords(self) -> Optional[Tuple[int, int, int, int]]:
        """
        获取窗口客户区的屏幕坐标（排除标题栏和边框）

        Returns:
            (left, top, width, height) 或 None
        """
        if not self.game_window:
            return None

        try:
            # 按句柄读取，不能因同名窗口把一次会话重定向到别处。
            hwnd = self.game_window._hWnd
            if not hwnd:
                log_debug("[警告] 无法获取窗口句柄")
                return None

            # 获取客户区矩形（相对于窗口）
            client_rect = win32gui.GetClientRect(hwnd)
            # client_rect = (left, top, right, bottom)，对于客户区，left和top通常是0

            # 将客户区左上角转换为屏幕坐标
            client_left, client_top = win32gui.ClientToScreen(hwnd, (client_rect[0], client_rect[1]))

            # 计算客户区宽度和高度
            client_width = client_rect[2] - client_rect[0]
            client_height = client_rect[3] - client_rect[1]

            return (client_left, client_top, client_width, client_height)

        except Exception as e:
            log_debug(f"[警告] 获取客户区坐标失败: {e}")
            return None

    def _capture_game_window(self) -> Optional[np.ndarray]:
        """
        截取整个游戏窗口图像（仅客户区，排除标题栏和边框）

        Returns:
            BGR格式的numpy数组，如果失败则返回None
        """
        try:
            client_coords = self.check_active() if self._binding else self._get_client_rect_screen_coords()
            if not client_coords:
                log_debug("[错误] 无法获取游戏客户区，已取消截图")
                return None
            left, top, width, height = client_coords
            if width <= 0 or height <= 0:
                return None
            # 副屏可以位于主屏左侧或上方，坐标可能为负。
            screenshot = ImageGrab.grab(
                bbox=(left, top, left + width, top + height), all_screens=True)
            if screenshot.size != (width, height):
                log_debug(f"[错误] 游戏截图尺寸异常: {screenshot.size}，预期 {(width, height)}")
                return None

            image = cv2.cvtColor(np.asarray(screenshot), cv2.COLOR_RGB2BGR)
            if self._binding:
                self.check_active()
            return image
        except NavigationError:
            raise
        except Exception as e:
            log_debug(f"[错误] 截图失败: {e}")
            return None

    def _capture_region(self, region: Tuple[int, int, int, int]) -> np.ndarray:
        """
        截取指定区域的图像（从游戏窗口中切割）

        Args:
            region: 基于游戏分辨率的区域坐标 (x1, y1, x2, y2)

        Returns:
            BGR格式的numpy数组
        """
        # 先截取整个游戏窗口
        window_image = self._capture_game_window()
        if window_image is None:
            # 如果截取失败，返回空图像
            return np.zeros((100, 100, 3), dtype=np.uint8)

        # 缩放区域坐标
        x1, y1, x2, y2 = self._scale_region(region)

        # 从窗口图像中切割ROI（使用numpy数组切片）
        # 注意：numpy数组的索引是 [y, x]
        roi = window_image[y1:y2, x1:x2]

        return roi

    def capture_line_rois(self, with_screen: bool = False) -> list:
        """
        截取6行单行ROI区域（用于单行OCR识别）
        优化：只截图一次，然后从同一张图裁剪6个区域

        Returns:
            6个单行图像的列表，每个图像是numpy数组
        """
        window_image = self._capture_game_window()
        if window_image is None:
            empty = [np.zeros((100, 100, 3), dtype=np.uint8) for _ in self.LINE_ROI_COORDS]
            return (empty, None) if with_screen else empty

        line_images = self.extract_line_rois(window_image)
        return (line_images, window_image) if with_screen else line_images

    @classmethod
    def extract_line_rois(cls, frame: np.ndarray) -> list:
        """在状态检测使用的同一帧上按实际像素裁剪，不复用桌面或上次窗口的比例。"""
        h, w = frame.shape[:2]
        if not w or not h or abs(w * 9 - h * 16) > 16:
            raise ValueError("遗物截图不是有效的 16:9 客户区")
        sx, sy = w / cls.BASE_WIDTH, h / cls.BASE_HEIGHT
        left, right = int(cls.LINE_ROI_X_START * sx), int(cls.LINE_ROI_X_END * sx)
        return [frame[int(top * sy):int(bottom * sy), left:right]
                for top, bottom in cls.LINE_ROI_COORDS]

    def _save_debug_image(self, image: np.ndarray, name: str):
        """保存调试图像"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        filename = f"{name}_{timestamp}.png"
        filepath = os.path.join(self.DEBUG_DIR, filename)
        cv2.imwrite(filepath, image)
        log_debug(f"  [调试] 保存图像: {filepath}")

    def read_screen(self, image=None):
        relative_check = (self._is_checkbox_checked
                          if self.settings.get("experimental_relative_brightness", False) else None)
        return RepositoryScreen(self._capture_game_window() if image is None else image,
                                self.ocr_engine, relative_check)

    def verify_ritual_interface(self) -> bool:
        try:
            return self.read_screen().menu() in RepositoryScreen.HEROES | {'卖出'}
        except NavigationError:
            return False

    def verify_sell_interface(self, image=None) -> bool:
        try:
            return self.read_screen(image).menu() == '卖出'
        except NavigationError:
            return False

    def detect_relic_count(self) -> int:
        try:
            screen = self.read_screen()
            if screen.menu() == '卖出' and screen.text(screen.AMOUNT) == '+0':
                # 售出后的复核也调用本方法，只有启动时才和筛选数量比较。
                return screen.count()
        except NavigationError:
            pass
        return 0

    def detect_checkbox_state(self) -> Tuple[Optional[bool], Optional[bool]]:
        try:
            screen = self.read_screen()
            if screen.menu() == '筛选':
                return screen.checkboxes()
        except NavigationError:
            pass
        return None, None

    def _is_checkbox_checked(self, checkbox_region: np.ndarray) -> bool:
        """
        判断勾选框区域是否被勾选

        Args:
            checkbox_region: 勾选框区域的BGR图像

        Returns:
            True: 已勾选
            False: 未勾选
        """
        h, w = checkbox_region.shape[:2]

        # 使用相对比例排除边框，只检测框内部中心区域
        # 边框约占24%（6/25），使用相对比例确保在不同分辨率下都能正确识别
        margin_ratio = 0.24
        margin_h = int(h * margin_ratio)
        margin_w = int(w * margin_ratio)
        inner_region = checkbox_region[margin_h:h-margin_h, margin_w:w-margin_w]

        if inner_region.size == 0:
            log_debug("[警告] 勾选框内部区域为空，返回未勾选")
            return False

        # 转换为灰度图
        gray = cv2.cvtColor(inner_region, cv2.COLOR_BGR2GRAY)

        # 计算中心区域平均灰度值
        mean_val = cv2.mean(gray)[0]

        # 输出调试信息
        log_debug(f"[调试] 勾选框尺寸: {w}x{h}, 内部区域尺寸: {inner_region.shape[1]}x{inner_region.shape[0]}, 平均灰度值: {mean_val:.2f}")

        if self.settings.get("experimental_relative_brightness", False):
            # 使用框内背景作基准，避免整体曝光偏亮时把空框当成勾选。
            # 排除边框后，真实勾号应形成足够面积、明显亮于背景的连通区域。
            background = float(np.percentile(gray, 20))
            contrast = float(np.percentile(gray, 90)) - background
            mask = (gray.astype(np.float32) - background >= max(20.0, contrast * 0.5)).astype(np.uint8)
            count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
            largest = int(stats[1:, cv2.CC_STAT_AREA].max()) if count > 1 else 0
            fraction = largest / gray.size
            is_checked = contrast >= 25.0 and 0.10 <= fraction <= 0.80
            log_debug(f"[调试] 相对亮度勾选检测: 背景={background:.2f}, 对比差={contrast:.2f}, 勾号占比={fraction:.3f}, 已勾选={is_checked}")
            return is_checked

        # 框内有√：平均灰度值较高（约109）
        # 框内是空的：平均灰度值较低（约58）
        # 使用动态阈值：(109 + 58) / 2 = 83.5，取85为阈值
        threshold = 85
        is_checked = mean_val > threshold

        log_debug(f"[调试] 判断结果: {'已勾选' if is_checked else '未勾选'} (阈值={threshold})")

        return is_checked

    def wait_for_evidence(self, read, message, *, timeout=5, agrees=None):
        """等待两次独立采集的结果一致。只读重试，期间不发送任何按键。"""
        deadline = time.monotonic() + timeout
        previous = frame = None
        for _ in range(int(timeout * 10)):
            self.check_active()
            screen = self.read_screen()
            value = read(screen)
            self.check_active()
            if time.monotonic() >= deadline:
                break
            if (value is not None and previous is not None
                    and not np.shares_memory(screen.frame, frame)
                    and (agrees(previous, value) if agrees else previous == value)):
                return value
            previous, frame = value, screen.frame
            time.sleep(0.1)
        raise NavigationError(message)

    def sale_receipt(self, count, amount, *, confirm=False, expected=None):
        def read(screen):
            value = screen.sale_summary(count, amount, confirm)
            return value if expected is None or value == expected else None

        stage = '确认框' if confirm else ('待售清单' if amount else '结算结果')
        return self.wait_for_evidence(read, f'无法核对{stage}的金额和库存，已停止，请检查游戏画面')

    def verify_first_card(self, image, cursor_box) -> bool:
        """清理前在第一帧同时确认卖出页、无待售、筛选数量和首格。"""
        if not cursor_box or not self.filtered_count:
            return False
        screen = self.read_screen(image)
        x, y, w, h = cursor_box
        height, width = image.shape[:2]
        return (abs((x + w / 2) * self.BASE_WIDTH / width - self.FIRST_RELIC_POS[0]) < 10
                and abs((y + h / 2) * self.BASE_HEIGHT / height - self.FIRST_RELIC_POS[1]) < 10
                and screen.menu() == '卖出' and screen.text(screen.AMOUNT) == '+0'
                and screen.count() == self.filtered_count)

    def wait_for_title(self) -> bool:
        RepositoryNavigator(self, AutomationController, self._log).wait_for_title()
        self.check_active()
        return True

    def continue_offline(self):
        RepositoryNavigator(self, AutomationController, self._log).continue_offline()
        self.check_active()

    def navigate_to_merchant(self) -> bool:
        self.check_active()
        RepositoryNavigator(self, AutomationController, self._log).open_merchant()
        self.check_active()
        return True

    def find_products(self):
        RepositoryNavigator(self, AutomationController, self._log).find_products()

    def merchant_balance(self):
        return RepositoryNavigator(self, AutomationController, self._log).merchant_balance()

    def assert_product(self, product):
        return RepositoryNavigator(self, AutomationController, self._log).assert_product(product)

    def apply_filter(self, mode: str) -> bool:
        """只在已绑定的游戏中导航和筛选。"""
        self.check_active()
        self.filtered_count = 0
        screen = RepositoryNavigator(self, AutomationController, self._log).apply(mode)
        self.filtered_count = screen.count()
        return self.filtered_count > 0

