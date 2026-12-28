"""
商店自动化模块
处理商人界面导航、遗物购买、词条识别和筛选
"""

import time
import pydirectinput
import keyboard as keyboard  # 兼容 3.1.2 模块导出；快捷键只由主窗口注册。
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime
from typing import Optional

from core.relic_matcher import (match_relic, log_match, preset_configuration_errors,
                                repository_rule_capacity)
from core.relic_recorder import RelicRecorder, record_error
from core.shop_results import ShopBatch, ShopCard
from core.repository_navigation import NavigationError, RepositoryScreen
from core.ocr_diagnostics import CaptureWriteError, create_capture_session  # OCR 自动采集调试代码
from core.preset_manager import PresetManager
from core.utils import DEBUG_ENABLED, debug_timer, affix_recorder, log_debug



class _ShopRoundTiming:
    """Measure one ten-relic round without adding per-relic log traffic."""

    LABELS = (
        ("currency", "暗痕检测"), ("purchase", "购买"),
        ("capture", "截图"), ("ocr", "OCR"), ("match", "匹配"),
        ("debug", "调试采集"), ("result", "结果记录/日志"),
        ("action", "筛选按键"), ("confirm", "确认"),
    )

    def __init__(self, enabled=False):
        self.enabled = enabled
        self.started = time.perf_counter() if enabled else None
        self.parts = {}
        self.items = 0

    def measure(self, name):
        return self._measure(name) if self.enabled else nullcontext()

    @contextmanager
    def _measure(self, name):
        started = time.perf_counter()
        try:
            yield
        finally:
            self.parts[name] = self.parts.get(name, 0.0) + time.perf_counter() - started

    def summary(self, batch_end, complete):
        total = time.perf_counter() - self.started
        accounted = sum(self.parts.values())
        breakdown = "、".join(
            f"{label} {self.parts.get(name, 0.0):.2f}s"
            for name, label in self.LABELS
        )
        status = "完成" if complete else f"中断，已处理 {self.items}/10"
        return (f"[性能] 第 {batch_end - 9}-{batch_end} 个遗物（{status}）："
                f"总计 {total:.2f}s；{breakdown}、其他 {max(0.0, total - accounted):.2f}s")


class ShopAutomation:
    """商店自动化"""

    _game_bound = False
    _cancelled = None
    _stats_callback = None
    _minimum_balance = 0

    # ROI坐标（基于1080p）
    BASE_WIDTH = 1920
    BASE_HEIGHT = 1080

    # 遗物购买坐标（基于模式）
    RELIC_PURCHASE_COORDS = {
        ("new", "normal"): (145, 890),
        ("old", "normal"): (260, 890),
        ("new", "deepnight"): (375, 890),
        ("old", "deepnight"): (490, 890)
    }

    # 暗痕（货币）检测区域（基于1080p）
    CURRENCY_REGION = RepositoryScreen.MERCHANT_BALANCE

    # 商店界面词条ROI（6行单行识别，基于1080p）
    SHOP_LINE_ROI_X_START = 666
    SHOP_LINE_ROI_X_END = 1300
    SHOP_LINE_ROI_COORDS = ShopCard.ROWS

    # 仅用于商店逐件筛选。沿用 v2.0.3 的 100ms 按住时间，缩短松开后的等待。
    RELIC_ACTION_HOLD_SECONDS = 0.1
    RELIC_ACTION_SETTLE_SECONDS = 0.08

    @staticmethod
    def _press_relic_action(key):
        """逐件按键只发送一次；保留原按住时间，即使中断也要松开。"""
        try:
            pressed = pydirectinput.keyDown(key, _pause=False)
            time.sleep(ShopAutomation.RELIC_ACTION_HOLD_SECONDS)
        finally:
            released = pydirectinput.keyUp(key, _pause=False)
        if not pressed or not released:
            raise NavigationError(f'无法确认按键 {key} 是否送达，已停止，不会重发')
        time.sleep(ShopAutomation.RELIC_ACTION_SETTLE_SECONDS)

    def __init__(self, ocr_engine, preset_manager, repo_filter, settings: dict):
        """
        初始化商店自动化

        Args:
            ocr_engine: OCR引擎实例
            preset_manager: 预设管理器实例
            repo_filter: RepositoryFilter实例（用于窗口捕获和坐标缩放）
            settings: 设置字典
        """
        self.ocr_engine = ocr_engine
        self.preset_manager = preset_manager
        self.repo_filter = repo_filter
        self.settings = settings
        self.recorder = RelicRecorder()
        self.ocr_debug_session = None  # OCR 自动采集调试代码
        self.triple_callback = None
        self.stop_reason = None
        self.write_error = None

        # 运行状态
        self.is_running = False

        # 统计数据
        self.stats = {
            "total_purchased": 0,
            "qualified": 0,
            "unqualified": 0,
            "sold": 0
        }

        # 合格遗物列表
        self.qualified_relics = []

    def start_shopping(self, mode: str, version: str, stop_currency: int,
                      require_double: bool, log_callback=None, stats_callback=None,
                      sl_mode_enabled=False, sl_qualified_target=0,
                      save_manager=None, steam_id="", backup_path="", triple_callback=None,
                      cancelled=None, preset_snapshot=None):
        """
        开始购买流程

        Args:
            mode: 模式 ("normal" 或 "deepnight")
            version: 版本 ("new" 或 "old")
            stop_currency: 低于此暗痕余额时停止购买
            require_double: 是否需要双有效（True=双有效，False=三有效）
            log_callback: 日志回调函数
            stats_callback: 统计回调函数
            sl_mode_enabled: 是否启用合格遗物数量停止模式
            sl_qualified_target: 目标合格遗物数量
            save_manager: SaveManager实例（SL模式需要）
            steam_id: Steam用户ID（SL模式需要）
            backup_path: 存档备份路径（SL模式需要）
        """
        self.stop_reason = None
        self.write_error = None
        self._cancelled = cancelled
        self._stats_callback = stats_callback
        self._minimum_balance = 0 if sl_mode_enabled and sl_qualified_target > 0 else stop_currency
        self.triple_callback = triple_callback
        self.repo_filter.settings = self.settings
        self.is_running = True
        self.stats = {"total_purchased": 0, "qualified": 0, "unqualified": 0, "sold": 0,
                      "purchase_pending": False, "pending_sale": 0}
        self.qualified_relics.clear()

        # SL模式相关
        self.sl_mode_enabled = sl_mode_enabled
        self.sl_qualified_target = sl_qualified_target
        self.save_manager = save_manager
        self.steam_id = steam_id
        self.backup_path = backup_path

        def log(message, level="INFO"):
            if log_callback:
                log_callback(message, level)
            else:
                log_debug(f"[{level}] {message}")

        round_timing = None
        try:
            if cancelled and cancelled():
                self.stop()
                return
            batch_price = RepositoryScreen.batch_price((version, mode))
            if preset_snapshot is None:
                preset_snapshot = self.prepare_rules(mode, require_double)
            general_preset, dedicated_presets, blacklist_preset = preset_snapshot

            # ===== OCR 自动采集调试代码：每次购买建立独立会话；删除时移除此块及下方标记块 =====
            self.ocr_debug_session = create_capture_session(self.settings, "shop", mode, log)
            # ===== OCR 自动采集调试代码结束 =====
            self._prepare_game(log)

            # 1. 检测并进入商人界面
            if not self._enter_merchant_interface(log):
                self.stop_reason = self.stop_reason or "error"
                return

            # 2. 首次寻找遗物
            if not self._find_relic(log):
                log("首次寻找遗物失败", "ERROR")
                self.stop_reason = self.stop_reason or "error"
                return

            # 3. 循环购买
            first_purchase = True
            while self.is_running:
                round_timing = _ShopRoundTiming(self.settings.get("timing_debug", False))
                # SL模式：检查合格遗物数量是否达标
                if self.sl_mode_enabled and self.sl_qualified_target > 0:
                    if self.stats["qualified"] >= self.sl_qualified_target:
                        log(f"已达到目标合格遗物数量 ({self.stats['qualified']}/{self.sl_qualified_target})", "SUCCESS")
                        self.stop_reason = "completed"
                        break

                    # 购买前检测暗痕，不足则执行存档恢复
                    with round_timing.measure("currency"):
                        current_currency = self._detect_currency(log)
                    if current_currency < 0:
                        raise NavigationError('未能核对暗痕，未购买或还原存档')
                    if current_currency < batch_price:
                        if first_purchase:
                            raise NavigationError('本轮尚未购买且暗痕不足十连，已停止，未重复还原存档')
                        round_timing = None  # 存档恢复不属于十连购买计时
                        log(f"暗痕不足 ({current_currency} < {batch_price})，合格遗物 {self.stats['qualified']}/{self.sl_qualified_target}，执行存档恢复...", "WARNING")
                        if not self._execute_sl_operation(log):
                            log("存档恢复操作失败，停止购买", "ERROR")
                            self.stop_reason = self.stop_reason or "error"
                            break
                        # SL后重置购买统计（保留合格遗物数）
                        self.stats["total_purchased"] = 0
                        self.stats["unqualified"] = 0
                        self.stats["sold"] = 0
                        if stats_callback:
                            stats_callback(self.stats.copy())
                        # 重新进入商人界面
                        if not self._enter_merchant_interface(log):
                            log("SL后无法进入商人界面", "ERROR")
                            self.stop_reason = self.stop_reason or "error"
                            break
                        if not self._find_relic(log):
                            log("SL后无法找到遗物", "ERROR")
                            self.stop_reason = self.stop_reason or "error"
                            break
                        first_purchase = True
                        continue
                else:
                    # 原有停止条件：检测暗痕数量
                    if stop_currency > 0:
                        with round_timing.measure("currency"):
                            current_currency = self._detect_currency(log)
                        if current_currency < 0:
                            raise NavigationError('未能核对暗痕，未购买')
                        if current_currency < stop_currency:
                            log(f"暗痕不足（当前{current_currency} < 停止值{stop_currency}），停止购买", "WARNING")
                            self.stop_reason = "completed"
                            break

                # 4. 执行购买
                with round_timing.measure("purchase"):
                    if first_purchase:
                        # 首次购买：点击遗物坐标
                        purchased = self._execute_first_purchase(mode, version, log)
                        if purchased:
                            first_purchase = False
                    else:
                        # 后续购买：直接按F购买
                        purchased = self._execute_subsequent_purchase(log)
                if not purchased:
                    self.stop_reason = self.stop_reason or "error"
                    break

                # 5. 处理购买的10个遗物
                batch = self._process_purchased_relics(
                    mode, require_double, general_preset, dedicated_presets,
                    blacklist_preset, log, stats_callback, round_timing
                )

                # 6. 完整处理十件后核实结果页，关闭一次并检查到账。
                if not self.is_running:
                    break
                with round_timing.measure("confirm"):
                    self._settle_results(batch, log)
                if round_timing.enabled:
                    log(round_timing.summary(self.stats["total_purchased"],
                                             round_timing.items == 10), "INFO")
                round_timing = None

        except CaptureWriteError as exc:
            self.is_running = False
            self.stop_reason = "error"
            self.write_error = str(exc)
            log(self.write_error, "ERROR")
        except Exception as e:
            if self.stop_reason not in ("perfect_relic", "manual"):
                self.stop_reason = "error"
                log(f"购买过程出错: {e}", "ERROR")
        finally:
            if self.stats.get('purchase_pending'):
                log('购买确认已尝试，扣款待核实。请先检查余额和结果页，不要重复购买。', 'WARNING')
            if self.stats.get('pending_sale'):
                log(f"有 {self.stats['pending_sale']} 件待核实，未计入已售，请检查结果页和余额。", 'WARNING')
            self._stats_callback = None
            if self._game_bound:
                self._game_bound = False
                self.repo_filter.release_game()
            if (round_timing is not None and round_timing.enabled and
                    (round_timing.items or "purchase" in round_timing.parts)):
                log(round_timing.summary(self.stats["total_purchased"], False), "INFO")
            if self.stop_reason is None:
                self.stop_reason = "manual" if not self.is_running else "error"
            self.is_running = False
            self._cancelled = None

            # 保存调试数据
            if DEBUG_ENABLED:
                if not self.write_error and not (cancelled and cancelled()):
                    try:
                        affix_recorder.save_to_file()
                    except OSError as exc:
                        self.stop_reason = "error"
                        self.write_error = f"调试词条写入失败：{exc}"
                        log(self.write_error, "ERROR")

                # 输出耗时统计到终端
                summary = debug_timer.get_summary()
                if summary:
                    log_debug(summary)

                # 清空调试数据，为下一次运行做准备
                debug_timer.clear()
                affix_recorder.clear()

    def stop(self):
        """停止购买"""
        if self.stop_reason is None:
            self.stop_reason = "manual"
        self.is_running = False

    def prepare_rules(self, mode, require_double):
        """在创建任何回滚点之前一次性验证本轮副本。"""
        snapshot = self._load_presets(mode, require_double)
        errors = preset_configuration_errors(*snapshot, mode=mode, screening=True)
        if errors:
            raise ValueError("预设配置无效：" + "；".join(errors))
        return snapshot

    def _load_presets(self, mode: str, require_double=True):
        """冻结本轮规则，避免运行中的编辑改变后续批次的筛选。"""
        general = deepcopy(self.preset_manager.get_general_preset(mode))
        dedicated = deepcopy(self.preset_manager.get_active_dedicated_presets(mode))
        blacklist = deepcopy(self.preset_manager.get_blacklist_preset()) if mode == 'deepnight' else None
        threshold = 2 if require_double else 3
        if repository_rule_capacity(general, dedicated, blacklist, general_fallback='always') < threshold:
            raise ValueError(f'商店预设不足：通用与单个已启用的专用预设合计需至少 {threshold} 条不同的有效词条')
        return general, dedicated, blacklist

    def _check_input(self):
        if self._interrupted():
            raise NavigationError("购买已停止")
        if self._game_bound:
            self.repo_filter.check_active()

    def _press(self, key):
        self._check_input()
        if not pydirectinput.press(key):
            raise NavigationError(f"无法确认按键 {key} 是否送达，已停止，不会重发")

    def _get_window_offset(self):
        """获取游戏窗口客户区的屏幕坐标偏移"""
        client_rect = self.repo_filter._get_client_rect_screen_coords()
        if client_rect:
            return client_rect[0], client_rect[1]
        return 0, 0

    def _interrupted(self):
        if self._cancelled and self._cancelled():
            self.stop()
        return not self.is_running

    def _prepare_game(self, log):
        self.repo_filter.prepare_window(self._interrupted, log)
        self._check_input()

    def _enter_merchant_interface(self, log) -> bool:
        if not self._game_bound:
            self.repo_filter.bind_game(self._interrupted, log)
            self._game_bound = True
        return self.repo_filter.navigate_to_merchant()

    def _detect_currency(self, log) -> int:
        """同时核对商店、价格行和连续两帧的余额，不能从其他界面拼接数字。"""
        currency = self.repo_filter.merchant_balance()
        log(f"当前暗痕: {currency}", "INFO")
        return currency

    def _read_result(self, batch):
        return self.repo_filter.wait_for_evidence(
            batch.read, '十连结果页、选中位置或词条未稳定，已停止，未重复按键',
            agrees=ShopCard.agrees, timeout=12 if batch.previous is None else 5)

    def _apply_result(self, batch, card, sell):
        self._check_input()
        if not card.agrees(batch.read(self.repo_filter.read_screen())):
            raise NavigationError('筛选前遗物或结果页已变化，未执行操作')
        if sell or batch.kept + batch.marked < 9:
            self._check_input()
            self._press_relic_action('3' if sell else 'right')
        batch.advance(card, sell)
        self.stats['pending_sale'] = batch.marked

    def _settle_results(self, batch, log):
        if not batch or not batch.complete or self.stats['pending_sale'] != batch.marked:
            raise NavigationError('十连筛选未完成，未关闭结果页')
        self._read_result(batch)
        self._press('f')

        def settled(screen):
            row = screen.merchant_row()
            if not row or row != (screen.product_name(self._product), screen.PRODUCT_PRICES):
                return None
            balance = int(screen.text(screen.MERCHANT_BALANCE))
            if ((batch.marked and balance > self._paid_balance)
                    or (not batch.marked and balance == self._paid_balance)):
                return balance
            return None

        balance = self.repo_filter.wait_for_evidence(settled, '未核实商店结算，已停止，未重复关闭或购买')
        self.stats['sold'] += batch.marked
        self.stats['pending_sale'] = 0
        if self._stats_callback:
            self._stats_callback(self.stats.copy())
        log(f'十连完成，保留 {batch.kept} 件，售出 {batch.marked} 件，余额 {balance}', 'SUCCESS')

    def _find_relic(self, log) -> bool:
        self._check_input()
        self.repo_filter.find_products()
        return True

    def _execute_first_purchase(self, mode: str, version: str, log) -> bool:
        """首次定位；首轮和后续十连共用同一套付款核对。"""
        self._product = (version, mode)
        x, y = self.RELIC_PURCHASE_COORDS[self._product]
        left, top = self._get_window_offset()
        point = left + int(x * self.repo_filter.scale_x), top + int(y * self.repo_filter.scale_y)
        self._check_input()
        self.repo_filter.move_pointer(point)
        time.sleep(0.1)
        return self._purchase(log, point)

    def _execute_subsequent_purchase(self, log) -> bool:
        return self._purchase(log)

    def _purchase(self, log, point=None):
        self._check_input()
        if self.stats.get('purchase_pending'):
            raise NavigationError('上次购买尚未核实，未重复购买')
        game, product = self.repo_filter, self._product
        balance = game.assert_product(product)
        if balance < self._minimum_balance:
            raise NavigationError('暗痕已低于停止值，未购买')
        if point is not None:
            game.assert_pointer(point)
        self._press('f')
        game.wait_for_evidence(lambda s: s.purchase_prompt(product, 1, balance),
                               '未确认原石与初始购买数量，未切换十连')
        self._press('f2')
        game.wait_for_evidence(lambda s: s.purchase_prompt(product, 10, balance),
                               '未确认十连数量、总价及高亮，未付款')
        expected = balance - RepositoryScreen.batch_price(product)
        self._check_input()
        self.stats['purchase_pending'] = True
        if self._stats_callback:
            self._stats_callback(self.stats.copy())
        self._press('f')
        # 扣款即购买成功。此后 F 可能已经是“关闭”，绝不靠它跳过动画。
        self._check_input()
        self._paid_balance = game.wait_for_evidence(
            lambda s: expected if s.menu() == 'merchant' and s.text(s.MERCHANT_BALANCE) == str(expected) else None,
            '未确认十连扣款，已停止，未重试购买', timeout=12)
        self.stats['purchase_pending'] = False
        self.stats['total_purchased'] += 10
        if self._stats_callback:
            self._stats_callback(self.stats.copy())
        log(f"已核实十连扣款，余额 {self._paid_balance}，共购买 {self.stats['total_purchased']} 件", 'INFO')
        return True

    def _process_purchased_relics(self, mode, require_double, general_preset,
                                   dedicated_presets, blacklist_preset, log, stats_callback,
                                   timing=None):
        """处理购买的10个遗物（参考仓库清理流程）"""
        batch = ShopBatch(mode, self._paid_balance)
        curse_layout = None
        if mode == 'deepnight':
            from core.save_inventory import deepnight_curse_layout
            curse_layout = deepnight_curse_layout()
        timing = timing if timing is not None else _ShopRoundTiming()
        if DEBUG_ENABLED:
            debug_timer.start("处理10个遗物总耗时")

        for i in range(10):
            if not self.is_running:
                break

            timing.items += 1
            log(f"处理第 {i+1}/10 个遗物", "INFO")

            # 1. 截图
            if DEBUG_ENABLED:
                debug_timer.start(f"relic_{i+1}_capture")

            # ===== OCR 自动采集调试代码：采集与 OCR 使用完全相同的一次截图 =====
            with timing.measure("capture"):
                card = self._read_result(batch)
                line_images, ocr_screen = card.lines, card.image
                ocr_trace = {} if self.ocr_debug_session else None
            # ===== OCR 自动采集调试代码结束 =====

            if DEBUG_ENABLED:
                capture_time = debug_timer.end(f"relic_{i+1}_capture")
                debug_timer.record(f"第{i+1}个遗物-截图", capture_time)

            # 2. OCR识别（使用商店界面专用的6行单行ROI）
            if DEBUG_ENABLED:
                debug_timer.start(f"relic_{i+1}_ocr")

            with timing.measure("ocr"):
                ocr_result = self.ocr_engine.recognize_with_classification_from_lines(
                    line_images, mode, trace=ocr_trace)

            if DEBUG_ENABLED:
                ocr_time = debug_timer.end(f"relic_{i+1}_ocr")
                debug_timer.record(f"第{i+1}个遗物-OCR总耗时", ocr_time)

                # 从OCR结果中提取细粒度的时间数据（如果有的话）
                # 这些时间已经在OCR引擎中记录过了

            if not self.is_running:
                # ===== OCR 自动采集调试代码：停止发生在 OCR 期间时也保存本次样本 =====
                if self.ocr_debug_session:
                    with timing.measure("debug"):
                        self.ocr_debug_session.record(
                            ocr_screen, line_images, ocr_result, ocr_trace, None,
                            self.ocr_engine, self.stats["total_purchased"] - 10 + i + 1,
                            {"batch_position": i + 1, "batch_end": self.stats["total_purchased"],
                             "stopped_before_matching": True})
                # ===== OCR 自动采集调试代码结束 =====
                return
            issue = card.ocr_issue(ocr_result, curse_layout) if ocr_result["success"] else "OCR识别失败"
            if issue:
                # ===== OCR 自动采集调试代码：失败样本也保留 =====
                if self.ocr_debug_session:
                    with timing.measure("debug"):
                        self.ocr_debug_session.record(
                            ocr_screen, line_images, ocr_result, ocr_trace, None,
                            self.ocr_engine, self.stats["total_purchased"] - 10 + i + 1,
                            {"batch_position": i + 1, "batch_end": self.stats["total_purchased"]})
                # ===== OCR 自动采集调试代码结束 =====
                with timing.measure("result"):
                    log(f"{issue}，保留该遗物", "WARNING")
                with timing.measure("action"):
                    self._apply_result(batch, card, False)
                continue

            # 记录词条到调试工具
            if DEBUG_ENABLED:
                # 记录纠错成功的词条
                for affix in ocr_result["affixes"]:
                    affix_recorder.record_success(affix['cleaned_text'], affix["is_positive"])

                # 记录纠错失败的词条（包含原始OCR文本）
                for failed_affix in ocr_result.get("correction_failed_affixes", []):
                    is_positive = self.ocr_engine._is_positive_affix(failed_affix["text"], mode)
                    # 获取原始OCR文本（仅在DEBUG_ENABLED时）
                    raw_text = failed_affix.get("raw_text") if DEBUG_ENABLED else None
                    affix_recorder.record_failed(failed_affix["text"], is_positive, raw_text)

            # 输出词条信息
            with timing.measure("result"):
                for affix in ocr_result["affixes"]:
                    affix_type = "正面" if affix["is_positive"] else "负面"
                    log(f"  [{affix_type}] {affix['cleaned_text']}", "INFO")

            # 3. 词条匹配（与仓库清理逻辑一致）
            if DEBUG_ENABLED:
                debug_timer.start(f"relic_{i+1}_match")

            with timing.measure("match"):
                match_result = self._match_affixes(
                    ocr_result, general_preset, dedicated_presets,
                    blacklist_preset, require_double, mode
                )
                triple = self._triple_result(ocr_result, match_result, self.stats["total_purchased"] - 10 + i + 1)
                if triple and getattr(self, "triple_callback", None):
                    self.triple_callback(triple)

            if DEBUG_ENABLED:
                match_time = debug_timer.end(f"relic_{i+1}_match")
                debug_timer.record(f"第{i+1}个遗物-词条匹配", match_time)

            # ===== OCR 自动采集调试代码：在任何售出/保留按键前写入完整证据和实际匹配结果 =====
            if self.ocr_debug_session:
                with timing.measure("debug"):
                    self.ocr_debug_session.record(
                        ocr_screen, line_images, ocr_result, ocr_trace, match_result,
                        self.ocr_engine, self.stats["total_purchased"] - 10 + i + 1,
                        {"batch_position": i + 1, "batch_end": self.stats["total_purchased"],
                         "required_effective_count": 2 if require_double else 3})
            # ===== OCR 自动采集调试代码结束 =====

            if not self.is_running:
                break

            # 4. 执行操作
            with timing.measure("result"):
                if match_result.qualified:
                    self.stats["qualified"] += 1
                    log("合格遗物，保留", "SUCCESS")

                    # 记录合格遗物
                    relic_info = {
                        "index": self.stats["total_purchased"] - 10 + i + 1,
                        "affixes": ocr_result["affixes"]
                    }
                    self.qualified_relics.append(relic_info)
                    self.write_error = record_error(self.recorder, 'shop', mode, relic_info['index'],
                                                    ocr_result, match_result)
                    if self.write_error:
                        self.stop_reason = ('perfect_relic' if match_result.perfect and
                                            self.settings.get('shop_stop_on_perfect_relic') else 'error')
                        self.is_running = False
                        log(self.write_error, 'ERROR')
                        return
                    log_match(match_result, relic_info["index"], log)
                    if match_result.perfect and self.settings.get("shop_stop_on_perfect_relic", False):
                        self.stop_reason = "perfect_relic"
                        self.is_running = False
                        if stats_callback:
                            stats_callback(self.stats.copy())
                        return
                    if not self.is_running:
                        return
                    action_key = 'right'  # 保留后前往下一遗物
                elif not match_result.destructive_action_allowed:
                    log_match(match_result, self.stats["total_purchased"] - 10 + i + 1, log)
                    action_key = 'right'
                else:
                    self.stats["unqualified"] += 1
                    action_key = '3'

            with timing.measure("action"):
                self._apply_result(batch, card, action_key == '3')
            if action_key == '3':
                log("不合格遗物，已标记待售", "INFO")

            # 更新统计
            if stats_callback:
                with timing.measure("result"):
                    stats_callback(self.stats.copy())

        if DEBUG_ENABLED:
            total_time = debug_timer.end("处理10个遗物总耗时")
            debug_timer.record("处理10个遗物总耗时", total_time)
        return batch

    def _match_affixes(self, ocr_result, general_preset, dedicated_presets,
                       blacklist_preset, require_double, mode="normal"):
        return match_relic(ocr_result, general_preset, dedicated_presets, blacklist_preset,
                           threshold=2 if require_double else 3, general_fallback="always",
                           mode=mode, screening=True)



    def _execute_sl_operation(self, log) -> bool:
        """
        执行存档恢复操作：退出到标题画面 → 恢复存档 → 重新进入游戏

        Returns:
            True=成功，False=失败
        """
        if self.stop_reason == "perfect_relic" or not self.is_running:
            return False

        if not self.save_manager or not self.steam_id or not self.backup_path:
            log("存档恢复参数缺失", "ERROR")
            return False

        log("开始退出到标题画面...", "INFO")

        # 1. 退出商人界面
        self._press('q')
        time.sleep(0.5)

        # 2. 打开菜单
        self._press('escape')
        time.sleep(0.5)

        # 3. 导航到返回首页
        self._press('f1')
        time.sleep(0.3)
        self._press('up')
        time.sleep(0.3)
        self._press('f')  # 切换页面
        time.sleep(0.3)
        self._press('f')
        time.sleep(0.3)
        self._press('left')
        time.sleep(0.3)
        self._press('f')  # 确认返回首页

        # 4. 等待返回首页画面
        log("等待返回首页画面...", "INFO")
        for _ in range(50):
            if not self.is_running:
                return False
            time.sleep(0.1)

        # 不以时间或角落的一串数字推断“已回到标题”。
        self._check_input()
        if self.repo_filter.wait_for_title() is not True:
            raise NavigationError('未确认安全的标题画面，已取消还原')
        log('已确认标题画面，恢复本轮存档…', 'INFO')
        self._check_input()
        try:
            success, msg = self.save_manager.restore_save(self.steam_id, self.backup_path, automatic=True)
            if not success:
                raise OSError(msg)
        except Exception as exc:
            self.write_error = f'存档恢复失败：{exc}'
            self.stop_reason = 'error'
            self.is_running = False
            log(self.write_error, 'ERROR')
            return False
        self._check_input()
        self.repo_filter.continue_offline()

        # 7. 等待游戏界面稳定
        for _ in range(20):
            if not self.is_running:
                return False
            time.sleep(0.1)

        log("已重新进入游戏，继续购买", "SUCCESS")
        return True

    @staticmethod
    def _triple_result(observation, match, ordinal):
        # 自动筛选只计算原生正面；使用匹配器已去重并归并别名的结果。
        triples = [m for m in match.preset_matches if m.configuration_valid and m.effective_count >= 3]
        if not triples:
            return None
        return {'index': ordinal, 'affixes': observation.get('affixes', []),
                'presets': [m.preset_name for m in triples],
                'decision': ('保留' if match.qualified else
                             '淘汰' if match.destructive_action_allowed else '无法确认')}
