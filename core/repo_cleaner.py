"""
仓库清理逻辑控制器
负责主清理流程、跳过决策、词条匹配和操作执行
"""

import time
from copy import deepcopy
from threading import Event
import pydirectinput
import pygetwindow as gw
from typing import Dict, List, Optional

from core.relic_matcher import (match_relic, log_match, preset_configuration_errors,
                                repository_rule_capacity)
from core.repository_navigation import NavigationError
from core.repo_navigation import CardEvidence, RepositoryNavigation
from core.relic_recorder import RelicRecorder, record_error
from core.ocr_diagnostics import CaptureWriteError, create_capture_session  # OCR 自动采集调试代码
from core.preset_manager import PresetManager
from core.ocr_engine import OCREngine
from core.relic_detector import RELIC_STATE_UNKNOWN, RelicDetector, RELIC_STATE_LIGHT, RELIC_STATE_DARK_F, RELIC_STATE_DARK_FE, RELIC_STATE_DARK_E, RELIC_STATE_DARK_O
from core.automation import RepositoryFilter
from core.game_environment import log_brightness_check
from core.utils import log_debug, DEBUG_ENABLED

# 遗物状态中文名称映射
RELIC_STATE_NAMES = {
    RELIC_STATE_UNKNOWN: "未知状态（禁止操作）",
    RELIC_STATE_LIGHT: "自由售出",
    RELIC_STATE_DARK_E: "已装备",
    RELIC_STATE_DARK_F: "已收藏",
    RELIC_STATE_DARK_FE: "已装备且收藏",
    RELIC_STATE_DARK_O: "官方遗物"
}


class RepoCleaner:
    """仓库清理控制器"""

    _run_settings = None
    _cancelled = None
    pending_sale_amount = 0

    def __init__(self, preset_manager: PresetManager, ocr_engine: OCREngine, relic_detector: RelicDetector, settings: dict = None):
        """
        初始化清理控制器

        Args:
            preset_manager: 预设管理器
            ocr_engine: OCR引擎
            relic_detector: 遗物检测器
            settings: 设置字典
        """
        self.preset_manager = preset_manager
        self.ocr_engine = ocr_engine
        self.relic_detector = relic_detector
        self.settings = settings or {}

        # 仓库筛选器（传入OCR引擎和设置）
        self.repository_filter = RepositoryFilter(ocr_engine, settings)

        self.recorder = RelicRecorder()
        self.results = []
        self.ocr_debug_session = None  # OCR 自动采集调试代码
        self.stop_reason = None
        self.write_error = None

        # 游戏窗口
        self.game_window = None

        # 清理状态
        self.is_running = False
        self.is_paused = False
        self.pending_sell_count = 0  # 待售出数量（已选中但未完成售出）
        self.normal_stop = False  # 是否正常停止（达到最大数量或正常完成）

        # 统计信息
        self.stats = {
            "total_detected": 0,
            "qualified": 0,
            "unqualified": 0,
            "skipped": 0,
            "sold": 0,
            "favorited": 0,
            "unfavorited": 0
        }

        # 合格遗物记录
        self.qualified_relics = []
        self.matched_relics = []

    def _prepare_game(self, log, cancelled):
        def interrupted():
            if cancelled is not None and cancelled():
                self.stop_cleaning()
            return not self.is_running

        if interrupted():
            return False
        self.repository_filter.prepare_window(interrupted, log)
        if interrupted():
            return False
        self.repository_filter.bind_game(interrupted, log)
        self.game_window = self.repository_filter.game_window
        return True

    def _press(self, key):
        if self._cancelled is not None and self._cancelled():
            self.stop_cleaning()
        if not self.is_running or self.is_paused:
            raise NavigationError("用户已停止或暂停")
        self.repository_filter.check_active()
        if not pydirectinput.press(key):
            raise NavigationError(f"无法确认按键 {key} 是否送达，已停止，不会重发")

    def _snapshot_rules(self, mode, require_double):
        """导航前冻结本轮配置；空预设不能让所有遗物都被判为不合格。"""
        general = deepcopy(self.preset_manager.get_general_preset(mode))
        dedicated = deepcopy(self.preset_manager.get_active_dedicated_presets(mode))
        blacklist = deepcopy(self.preset_manager.get_blacklist_preset()) if mode == 'deepnight' else None

        errors = preset_configuration_errors(general, dedicated, blacklist, mode=mode, screening=True)
        if errors:
            raise NavigationError('；'.join(errors))
        threshold = 2 if require_double else 3
        if repository_rule_capacity(general, dedicated, blacklist) < threshold:
            raise NavigationError(f'仓库预设不足：通用与单个已启用的专用预设合计需至少 {threshold} 条不同的有效词条')
        return general, dedicated, blacklist

    def _observe_card(self, image, box):
        f = self.repository_filter
        state = self.relic_detector.detect_state(image, 1.0, f.scale_x, f.scale_y, cursor_box=box)
        return CardEvidence(image, box, state, f.extract_line_rois(image))

    def _read_stable_card(self, navigation, image, sell_header, previous_lines):
        """右移后核对目标格和滚动距离；六行全同、首件或异常时才等待稳定画面。"""
        f = self.repository_filter
        prior = None
        reason = "等待遗物详情稳定"
        for attempt in range(11):
            if not self.is_running or self.is_paused:
                break
            if attempt:
                time.sleep(0.1)
                if not self.is_running or self.is_paused:
                    break
                image = f._capture_game_window()
            if not self.is_running or self.is_paused:
                break
            if image is None:
                prior, reason = None, "无法获取游戏画面"
                continue
            check = navigation.check(image, self.relic_detector, f.scale_x, f.scale_y,
                                     defer_detail=previous_lines is not None)
            if not check.confirmed:
                prior, reason = None, check.evidence
                if attempt == 10:
                    self._record_navigation_check(image, navigation, check)
                continue
            box = check.detected_box if check.cursor_checked else self.relic_detector.detect_cursor(image)[0]
            if not navigation._cursor_at_expected(box, check.box):
                prior, reason = None, "未确认当前遗物的高亮框"
                continue
            if not self.stats['total_detected'] and not f.verify_first_card(image, box):
                raise NavigationError("未确认卖出页首格、筛选数量或待售 +0，未开始清理")
            card = self._observe_card(image, box)
            if sell_header is not None and (card.header.shape != sell_header.shape
                                            or navigation._change(sell_header, card.header) >= 5):
                if not f.verify_sell_interface(image):
                    return None, "当前画面无法识别为仓库清理的遗物列表"
            count = card.group_count()
            if count is None:
                prior, reason = None, "词条行与图标不一致，未确认刷新"
                continue
            # 常规右移本身已等待按键返回。相邻两件可以共享任意文字行。
            if (attempt == 0 and navigation.pending_action == "right"
                    and previous_lines is not None and card.has_new_text(previous_lines)):
                return card, None
            # 六行全同时在下一轮固定等 100 ms 再采集。若文字刚切换，
            # 或者光标、保护、网格等发生变化，必须再取得一对一致的画面。
            if prior is not None and prior.agrees(card) and prior.group_count() == count:
                return card, None
            prior = card
            reason = "光标、保护状态或词条画面未稳定"
        return None, reason

    def start_cleaning(self, mode: str, cleaning_mode: str, max_relics: int,
                      allow_operate_favorited: bool, require_double: bool,
                      log_callback=None, result_callback=None, pause_callback=None, cancelled=None):
        """
        开始清理

        Args:
            mode: 模式 ("normal" 或 "deepnight")
            cleaning_mode: 清理模式 ("sell" 或 "favorite")
            max_relics: 最大检测数量 (0=无限)
            allow_operate_favorited: 是否允许对被收藏遗物操作
            require_double: 双有效模式 (True=2条匹配, False=3条匹配)
            log_callback: 日志回调函数
        """
        if getattr(self, 'is_running', False):
            return
        self.stop_reason = None
        self.write_error = None
        self.matched_relics = []
        self.results = []
        self._run_settings = deepcopy(self.settings)
        self.repository_filter.settings = self._run_settings
        experimental = bool(self._run_settings.get("experimental_repo_navigation", True))
        self.relic_detector.experimental_navigation = experimental
        self.is_running = True
        self.is_paused = False
        self._resume_event = Event()
        self._cancelled = cancelled
        self.pending_sell_count = 0
        self.pending_sale_amount = 0
        self.normal_stop = False  # 重置正常停止标志
        self._reset_stats()
        self.qualified_relics = []

        # 日志函数
        def log(message: str, level: str = "INFO"):
            if log_callback:
                log_callback(message, level)
            else:
                log_debug(f"[{level}] {message}")

        bound = False
        try:
            if (mode not in ('normal', 'deepnight') or cleaning_mode not in ('sell', 'favorite')
                    or type(max_relics) is not int or not 0 <= max_relics <= 2000
                    or type(allow_operate_favorited) is not bool or type(require_double) is not bool):
                raise NavigationError("清理模式、设置或数量无效，未开始操作")
            if (self.relic_detector.template_cup is None or self.relic_detector.template_bookmark is None
                    or self.relic_detector.template_price is None):
                log("遗物状态模板加载失败，请检查程序资源 货币、圣杯和书签图标；已停止清理。", "ERROR")
                self.stop_reason = "error"
                return
            curse_layout = None
            if mode == 'deepnight':
                from core.save_inventory import deepnight_curse_layout
                curse_layout = deepnight_curse_layout()
            # ===== OCR 自动采集调试代码：每次清理建立独立会话；删除时移除此块及下方标记块 =====
            self.ocr_debug_session = create_capture_session(self._run_settings, "repo", mode, log)
            # ===== OCR 自动采集调试代码结束 =====
            general_preset, dedicated_presets, blacklist_preset = self._snapshot_rules(mode, require_double)
            bound = self._prepare_game(log, cancelled)
            if not bound:
                return
            log_brightness_check(log)
            if not self.is_running:
                return
            log("正在定位卖出页并应用遗物筛选...", "INFO")
            if not self.repository_filter.apply_filter(mode):
                raise NavigationError("未能验证遗物筛选结果，未开始清理")
            if not self.is_running:
                return
            starting_relic_count = self.repository_filter.detect_relic_count()
            if (type(starting_relic_count) is not int or not 1 <= starting_relic_count <= 2000
                    or starting_relic_count != self.repository_filter.filtered_count):
                raise NavigationError("无法可靠核对筛选后的遗物数量，未开始清理")
            max_relics = min(max_relics or starting_relic_count, starting_relic_count)
            log(f"筛选成功，本次最多检测 {max_relics} 件", "SUCCESS")
            log(f"通用预设: {len((general_preset or {}).get('affixes', []))}条词条", "INFO")
            log(f"专用预设: {len(dedicated_presets)}个", "INFO")

            navigation = RepositoryNavigation(total_items=starting_relic_count, experimental=experimental)
            recovery_reason = None
            uncertain_sale = False
            sell_header = None
            previous_lines = None
            log("仓库导航识别：" + ("实验模式" if experimental else "标准模式"), "INFO")
            log(f"仓库导航末行适配已启用（库存 {starting_relic_count} 件）", "INFO")

            # 4. 主循环
            while self.is_running:
                if self.is_paused:
                    time.sleep(0.1)
                    continue

                t_relic_start = time.time()

                # 检查数量限制
                if max_relics > 0 and self.stats["total_detected"] >= max_relics:
                    log(f"已达到最大检测数量: {max_relics}", "SUCCESS")
                    self.normal_stop = True  # 正常停止
                    self.stop_reason = "completed"
                    break

                image = None
                if recovery_reason:
                    # 人工重新定位无法证明之前的每一项勾选仍然属于本批。
                    uncertain_sale |= self.pending_sell_count > 0
                    image = self._recover_navigation(navigation, recovery_reason, pause_callback, log)
                    if image is None:
                        break
                    recovery_reason = None

                # 截图（使用 RepositoryFilter 的截图方法，确保截取客户区）
                t_start = time.time()
                if pause_callback and not self.game_in_foreground():
                    uncertain_sale |= navigation.pending_action == "sale"
                    recovery_reason = "游戏窗口不在前台"
                    continue
                if image is None:
                    image = self.repository_filter._capture_game_window()
                # 首帧丢失也走同一个有上限的只读复拍流程，不直接要求手工定位。
                card, ambiguity = self._read_stable_card(navigation, image, sell_header, previous_lines)
                if not self.is_running:
                    break
                if self.is_paused:
                    continue  # 恢复后从第一帧重新核对，不继承暂停前的稳定状态。
                if card is None:
                    uncertain_sale |= navigation.pending_action == "sale"
                    recovery_reason = ambiguity
                    log(f"{ambiguity}，停止推进，不重发操作键", "WARNING")
                    continue
                image, relic_state = card.image, card.state
                if sell_header is None:
                    sell_header = card.header
                previous_lines = card.gray
                self.stats["total_detected"] += 1
                state_name = RELIC_STATE_NAMES.get(relic_state, relic_state)
                log(f"[{self.stats['total_detected']}] 遗物状态: {state_name} (截图及复核:{time.time()-t_start:.3f}s)", "INFO")
                has_next = max_relics <= 0 or self.stats["total_detected"] < max_relics

                # 跳过决策
                should_skip = self._should_skip_relic(
                    relic_state, cleaning_mode, allow_operate_favorited)

                if should_skip:
                    log("跳过该遗物", "INFO")
                    self.stats["skipped"] += 1
                    self._publish_result(mode, None, None, '跳过',
                                         '无单件售价' if relic_state == RELIC_STATE_DARK_O else '遗物状态不可操作',
                                         log, result_callback)
                    if has_next and self.is_running:
                        if pause_callback and not self.game_in_foreground():
                            recovery_reason = "游戏窗口不在前台"
                            continue
                        self._press('right')
                        navigation.expect_next(image, "right")
                    continue

                # OCR 使用最后一次通过复核的原图，避免再次截图读到不同的卡片。
                # ===== OCR 自动采集调试代码：状态、导航与六行 OCR 共用本轮截图 =====
                ocr_screen = image
                line_images = card.lines
                ocr_trace = {} if self.ocr_debug_session else None
                # ===== OCR 自动采集调试代码结束 =====

                t_start = time.time()
                ocr_result = self.ocr_engine.recognize_with_classification_from_lines(
                    line_images, mode, trace=ocr_trace)
                t_ocr = time.time() - t_start
                log(f"识别词条完成 (OCR:{t_ocr:.3f}s)", "INFO")

                if not ocr_result["success"]:
                    self._publish_result(mode, ocr_result, None, '跳过',
                                         'OCR识别失败', log, result_callback)
                    # ===== OCR 自动采集调试代码：失败样本也保留 =====
                    if self.ocr_debug_session:
                        self.ocr_debug_session.record(
                            ocr_screen, line_images, ocr_result, ocr_trace, None,
                            self.ocr_engine, self.stats["total_detected"],
                            {"cleaning_mode": cleaning_mode, "relic_state": relic_state})
                    # ===== OCR 自动采集调试代码结束 =====
                    # 检查是否是手动停止导致的识别失败
                    if self.is_running:
                        # 正常运行中的识别失败，输出错误信息
                        self.stats["skipped"] += 1
                        if has_next:
                            recovery_reason = "多次读取仍未识别到遗物词条"
                            continue
                        self.stop_reason = "error"
                        log("最后一件遗物未能识别，清理结束，请核对待售选择。", "WARNING")
                    else:
                        # 手动停止导致的识别失败，不输出错误
                        log("检测到停止信号，结束清理", "INFO")
                    break

                log(f"识别到 {ocr_result['positive_count']} 条正面词条, {ocr_result['negative_count']} 条负面词条", "INFO")

                issue = card.ocr_issue(ocr_result, curse_layout)
                if issue:
                    self.stats["skipped"] += 1
                    self._publish_result(mode, ocr_result, None, '跳过',
                                         issue, log, result_callback)
                    if has_next and self.is_running:
                        self._press('right')
                        navigation.expect_next(image, "right")
                    continue

                # 输出完整词条信息
                for affix in ocr_result["affixes"]:
                    affix_type = "正面" if affix["is_positive"] else "负面"
                    log(f"  [{affix_type}] {affix['cleaned_text']} (相似度: {affix.get('similarity', 0):.2f})", "INFO")

                # 词条匹配
                t_start = time.time()
                match_result = self._match_affixes(
                    ocr_result,
                    general_preset,
                    dedicated_presets,
                    blacklist_preset,
                    require_double, mode
                )
                t_match = time.time() - t_start

                # ===== OCR 自动采集调试代码：在任何售出/收藏按键前写入完整证据和实际匹配结果 =====
                if self.ocr_debug_session:
                    self.ocr_debug_session.record(
                        ocr_screen, line_images, ocr_result, ocr_trace, match_result,
                        self.ocr_engine, self.stats["total_detected"],
                        {"cleaning_mode": cleaning_mode, "relic_state": relic_state,
                         "required_effective_count": 2 if require_double else 3})
                # ===== OCR 自动采集调试代码结束 =====

                if match_result.qualified:
                    self.stats["qualified"] += 1
                    self.matched_relics.append({"index": self.stats["total_detected"],
                                                "affixes": ocr_result["affixes"], "match": match_result})
                    self._record_match(mode, ocr_result, match_result, log)
                    log_match(match_result, self.stats["total_detected"], log)
                else:
                    log_match(match_result, self.stats["total_detected"], log)
                    self.stats["unqualified"] += 1

                if not self.is_running:
                    self._publish_result(mode, ocr_result, match_result,
                                         '跳过', '清理已停止，未执行操作', log, result_callback)
                    break
                if pause_callback and not self.game_in_foreground():
                    self.stats["skipped"] += 1
                    self._publish_result(mode, ocr_result, match_result, '跳过',
                                         '游戏窗口不在前台，未执行操作', log, result_callback)
                    recovery_reason = "游戏窗口不在前台"
                    continue
                if not match_result.destructive_action_allowed:
                    self.stats["skipped"] += 1
                    self._publish_result(mode, ocr_result, match_result,
                                         '跳过', 'OCR或预设无法确认', log, result_callback)
                    if has_next:
                        self._press('right')
                        navigation.expect_next(image, "right")
                    continue

                # 操作执行
                t_start = time.time()
                pending_before = self.pending_sell_count
                favorited_before = self.stats["favorited"]
                try:
                    need_move_right = self._execute_action(
                        relic_state, match_result.qualified, cleaning_mode, log, card)
                except NavigationError as exc:
                    self._publish_result(mode, ocr_result, None, '待核实', str(exc),
                                         log, result_callback, False)
                    raise
                t_action = time.time() - t_start
                if cleaning_mode == 'sell':
                    action = '待售出' if self.pending_sell_count > pending_before else '保留未动'
                elif self.stats['favorited'] > favorited_before:
                    action = '已收藏'
                elif match_result.qualified:
                    action = '保留未动'
                else:
                    action = '已取消收藏' if relic_state == RELIC_STATE_DARK_F else '保留未动'
                action_confirmed = action != '待售出'
                self._publish_result(mode, ocr_result, match_result,
                                     action, '' if action_confirmed else '游戏操作尚未确认',
                                     log, result_callback, action_confirmed)

                # 根据清理模式和操作结果，记录遗物
                # 注意：售出模式下，只有在最后确认售出后才会记录，这里不记录
                if cleaning_mode == "favorite":
                    # 收藏模式：只记录合格的（被收藏的）遗物（仅LIGHT状态会被实际收藏）
                    if self.stats["favorited"] > favorited_before:
                        qualified_relic_info = {
                            "index": self.stats["total_detected"],
                            "affixes": ocr_result["affixes"]
                        }
                        self.qualified_relics.append(qualified_relic_info)
                elif cleaning_mode == "sell":
                    # 售出模式：暂存待售出的遗物信息，等确认售出后再记录
                    if self.pending_sell_count > pending_before:
                        pending_relic_info = {
                            "index": self.stats["total_detected"],
                            "affixes": ocr_result["affixes"]
                        }
                        # 暂存到待售出列表
                        if not hasattr(self, 'pending_sell_relics'):
                            self.pending_sell_relics = []
                        self.pending_sell_relics.append(pending_relic_info)

                        # 游戏按 F 后自动移到下一件；下轮用详情和金额确认。
                        if has_next:
                            navigation.expect_next(image, "sale")

                # 移动到下一遗物（如果需要）
                if need_move_right and self.is_running and has_next:
                    self._press('right')
                    navigation.expect_next(image, "right")

                t_relic_total = time.time() - t_relic_start
                if DEBUG_ENABLED:
                    log(f"[耗时] 总计:{t_relic_total:.3f}s | OCR:{t_ocr:.3f}s 匹配:{t_match:.3f}s 操作:{t_action:.3f}s", "DEBUG")

            # 清理完成
            if self.stop_reason == "completed":
                # 正常完成
                log("仓库扫描结束，正在核对结果", "INFO")
                self._print_stats(log, cleaning_mode)
            else:
                # 手动停止
                log("清理已停止", "INFO")
                self._print_stats(log, cleaning_mode)

            if self.stop_reason == "completed" and self.is_running and self.pending_sell_count:
                if uncertain_sale or cleaning_mode != 'sell':
                    raise NavigationError("清理曾中断，无法核实全部勾选，未自动确认售出")
                self._settle_sale(starting_relic_count, log, result_callback)

        except CaptureWriteError as exc:
            self.is_running = False
            self.stop_reason = "error"
            self.write_error = str(exc)
            log(self.write_error, "ERROR")
        except Exception as e:
            if self.stop_reason != "manual":
                self.stop_reason = "error"
                log(f"清理过程出错: {e}", "ERROR")
        finally:
            if bound:
                self.repository_filter.release_game()
            self._run_settings = None
            self._cancelled = None
            if self.stop_reason is None:
                self.stop_reason = "manual" if not self.is_running else "error"
            if self.pending_sell_count > 0:
                log(f"停止原因: {self.stop_reason}；程序标记待售 {self.pending_sell_count} 件，请核对游戏中的实际勾选。", "WARNING")

            self.is_running = False
            self.is_paused = False
            self.pending_sell_count = self.pending_sale_amount = 0

    def _settle_sale(self, count, log, result_callback):
        """仅在核对整批金额、确认框和结算画面后，才把待售记录转为已售出。"""
        receipt = self.repository_filter.sale_receipt
        amount, marked = self.pending_sale_amount, self.pending_sell_count
        balance, total = receipt(count, amount)
        log(f"核对售出 {marked} 件，共 {amount} 暗痕", "INFO")
        self._press('3')
        time.sleep(0.5)
        receipt(count, amount, confirm=True, expected=(balance, total))
        self._press('f')
        time.sleep(0.5)
        receipt(count - marked, 0, expected=(balance + amount, total - marked))

        self.stats['sold'] = marked
        self.qualified_relics.extend(self.pending_sell_relics)
        self.pending_sell_relics = []
        self.pending_sell_count = self.pending_sale_amount = 0
        for result in self.results:
            if result['action'] == '待售出':
                result.update(action='已售出', action_confirmed=True, reason='')
                if result_callback:
                    result_callback(result.copy())
        log(f"已核实售出 {marked} 件，到账 {amount} 暗痕", 'SUCCESS')

    def stop_cleaning(self):
        """停止清理"""
        if self.is_running:
            self.stop_reason = "manual"
        self.is_running = False
        if hasattr(self, '_resume_event'):
            self._resume_event.set()

    def _wait_for_user(self, reason, stage, notify, log):
        log(reason, "WARNING")
        if notify is None or self.repository_filter.started_game is True:
            self.stop_reason = "error"
            return False
        self._resume_event.clear()
        self.is_paused = True
        # 仅异常时保留短暂的手动恢复窗口。无人值守时超时就终止，绝不自动重发。
        deadline = time.monotonic() + 15
        if self.is_running:
            notify(reason, stage)
            while self.is_running and not self._resume_event.wait(0.2):
                if self._cancelled is not None and self._cancelled():
                    self.stop_cleaning()
                elif time.monotonic() >= deadline:
                    self.stop_reason = 'error'
                    self.is_running = False
                    log('恢复超时，已停止清理，未确认售出。', 'ERROR')
        self.is_paused = False
        return self.is_running

    def game_in_foreground(self):
        window = self.game_window if self.is_running and self.game_window else self._find_game_window()
        return window is not None and window == gw.getActiveWindow()

    def _recover_navigation(self, navigation, reason, notify, log):
        while self._wait_for_user(reason, "item", notify, log):
            if not self.game_in_foreground():
                reason = "当前画面无法识别为仓库清理的遗物列表"
                continue
            first = self.repository_filter._capture_game_window()
            if first is None:
                reason = "无法获取游戏画面"
                continue
            if not self.repository_filter.verify_sell_interface(first):
                reason = "当前画面无法识别为仓库清理的遗物列表"
                continue
            box, _ = self.relic_detector.detect_cursor(first)
            time.sleep(0.15)
            image = self.repository_filter._capture_game_window()
            if not self.is_running:
                break
            if image is not None and box and self.game_in_foreground():
                detected, _ = self.relic_detector.detect_cursor(image)
                if (navigation._cursor_at_expected(detected, box)
                        and navigation.reanchor(image, detected)):
                    log("已从当前高亮的遗物继续清理", "INFO")
                    return image
            reason = "未能确认当前高亮框的位置"
        return None

    def pause_cleaning(self):
        """暂停清理"""
        self.is_paused = True

    def resume_cleaning(self):
        """恢复清理"""
        if self.is_paused:
            self.is_paused = False
            self._resume_event.set()

    def _reset_stats(self):
        """重置统计信息"""
        self.stats = {
            "total_detected": 0,
            "qualified": 0,
            "unqualified": 0,
            "skipped": 0,
            "sold": 0,
            "favorited": 0,
            "unfavorited": 0
        }
        # 重置待售出遗物列表
        self.pending_sell_relics = []

    def _find_game_window(self) -> Optional[gw.Win32Window]:
        return self.repository_filter._find_game_window()

    def _should_skip_relic(self, relic_state: str, cleaning_mode: str, allow_favorited: bool) -> bool:
        """
        决定是否跳过该遗物

        Returns:
            True: 跳过
            False: 不跳过，需要处理
        """
        if relic_state not in (RELIC_STATE_LIGHT, RELIC_STATE_DARK_F, RELIC_STATE_DARK_FE,
                               RELIC_STATE_DARK_E, RELIC_STATE_DARK_O):
            return True
        if relic_state == RELIC_STATE_DARK_O:
            return True
        if cleaning_mode == "sell":
            if relic_state == RELIC_STATE_LIGHT:
                return False  # 自由状态，可售出
            elif relic_state == RELIC_STATE_DARK_F:
                return not allow_favorited  # 仅收藏，根据设置决定
            elif relic_state == RELIC_STATE_DARK_E:
                return True  # 已装备，无法售出
            elif relic_state == RELIC_STATE_DARK_FE:
                return True  # 已装备且收藏，无法售出（装备的遗物无法售出）
            else:  # O (官方遗物)
                return True

        elif cleaning_mode == "favorite":
            if relic_state == RELIC_STATE_LIGHT:
                return False  # 自由状态，可收藏
            elif relic_state == RELIC_STATE_DARK_F:
                return not allow_favorited  # 已收藏，根据设置决定是否可取消
            elif relic_state == RELIC_STATE_DARK_FE:
                return not allow_favorited  # 已装备且收藏，根据设置决定是否可取消
            else:  # E
                return False  # 已装备或官方遗物，可收藏

        return True

    def _record_navigation_check(self, image, navigation, check):
        # ===== OCR 自动采集调试代码：仅导航证据不足时保留画面和判据 =====
        if self.ocr_debug_session:
            self.ocr_debug_session.record_navigation_check(
                image, self.stats["total_detected"] + 1,
                navigation.pending_action, check)
        # ===== OCR 自动采集调试代码结束 =====

    def _record_match(self, mode, observation, result, log):
        self.write_error = record_error(self.recorder, 'repository', mode,
                                        self.stats['total_detected'], observation, result)
        if self.write_error:
            self.is_running = False
            self.stop_reason = 'error'
            log(self.write_error, 'ERROR')

    def _match_affixes(self, ocr_result, general_preset, dedicated_presets,
                      blacklist_preset, require_double, mode="normal"):
        return match_relic(ocr_result, general_preset, dedicated_presets, blacklist_preset,
                           threshold=2 if require_double else 3, general_fallback="no_active",
                           mode=mode, screening=True)

    def _publish_result(self, mode, observation, match, action,
                        reason, log, callback, action_confirmed=False):
        """Report the screening result without changing the save-synchronized inventory."""
        candidate = (match.best_match or match.candidate_match) if match else None
        affixes = (observation or {}).get('affixes') or []
        if not observation or not match or not match.destructive_action_allowed:
            decision = '无法确认'
        elif match.qualified:
            decision = '保留'
        else:
            decision = '淘汰'
        result = {
            'index': self.stats['total_detected'], 'mode': mode,
            'affixes': affixes,
            'affix_scores': [{'name': a.get('cleaned_text', ''), 'points': None} for a in affixes],
            'score': None, 'score_details': [], 'scoring_enabled': False,
            'effective_count': candidate.effective_count if candidate else 0,
            'preset_id': candidate.preset_id if candidate else None,
            'preset_name': candidate.preset_name if candidate else None,
            'decision': decision, 'action': action,
            'action_confirmed': action_confirmed,
            'reason': reason or ('；'.join(match.candidate_failure_reasons + match.uncertainty_reasons)
                                 if match else reason),
        }
        self.results.append(result)
        log(f"#{result['index']}｜有效词条 {result['effective_count']}｜{decision}｜{action}"
            + (f"｜{result['reason']}" if result['reason'] else ''), 'INFO')
        if callback:
            callback(result.copy())

    def _verify_before_change(self, card):
        """OCR、匹配和记录均可能耗时；操作前必须在新帧上重新核实同一张卡。"""
        f = self.repository_filter
        if not self.is_running or self.is_paused or card is None:
            raise NavigationError("操作已中断或缺少遗物画面")
        frame = f._capture_game_window()
        if frame is None or not self.is_running or not f.verify_sell_interface(frame):
            raise NavigationError("操作前无法确认卖出页，已停止")
        box, _ = self.relic_detector.detect_cursor(frame, f.scale_x, f.scale_y)
        if not RepositoryNavigation._cursor_at_expected(box, card.box):
            raise NavigationError("操作前高亮位置已变化，已停止")
        current = self._observe_card(frame, box)
        count = current.group_count()
        if not self.is_running or not card.agrees(current) or count is None or count != card.group_count():
            raise NavigationError("操作前画面、保护状态或词条已变化，已停止")
        return current

    def _mark_for_sale(self, card):
        read = self.repository_filter.read_screen
        price = read(card.image).sale_price(self.pending_sale_amount)
        current = self._verify_before_change(card)
        if (type(price) is not int or price <= 0
                or read(current.image).sale_price(self.pending_sale_amount) != price):
            raise NavigationError("单价或累计待售金额未核实，已停止勾选")
        self._press('f')  # 游戏会自动移到下一件，不补按右键。
        self.pending_sell_count += 1
        self.pending_sale_amount += price

    def _toggle_favorite(self, card, expected):
        """只按一次 2；状态切换后仍须核对原格和词条，不能把另一件当成切换成功。"""
        self._verify_before_change(card)
        self._press('2')
        for _ in range(10):
            time.sleep(0.1)
            if not self.is_running:
                break
            frame = self.repository_filter._capture_game_window()
            if frame is None:
                continue
            sx, sy = self.repository_filter.scale_x, self.repository_filter.scale_y
            detected, _ = self.relic_detector.detect_cursor(frame, sx, sy)
            if detected is None:
                continue
            if not RepositoryNavigation._cursor_at_expected(detected, card.box):
                break
            current = self._observe_card(frame, detected)
            if current.state == expected:
                if (card.agrees(current, toggled=True) and current.group_count() == card.group_count()
                        and self.repository_filter.verify_sell_interface(frame)):
                    return current
                break
        raise NavigationError("无法核实收藏状态，已停止；请检查游戏内的当前遗物")

    def _execute_action(self, relic_state: str, is_qualified: bool, cleaning_mode: str, log,
                        card: CardEvidence) -> bool:
        """
        执行操作

        Returns:
            bool: 是否需要按右方向键移动到下一遗物
        """
        if relic_state not in (RELIC_STATE_LIGHT, RELIC_STATE_DARK_F, RELIC_STATE_DARK_FE,
                               RELIC_STATE_DARK_E, RELIC_STATE_DARK_O):
            return True
        if cleaning_mode == "sell":
            if is_qualified:
                # 合格遗物跳过
                log("合格遗物，跳过", "INFO")
                return True  # 需要按右方向键
            else:
                # 不合格遗物售出
                if relic_state == RELIC_STATE_LIGHT:
                    log("标记售出", "INFO")
                    self._mark_for_sale(card)
                    return False
                elif relic_state == RELIC_STATE_DARK_F:
                    log("取消收藏后标记售出", "INFO")
                    updated = self._toggle_favorite(card, RELIC_STATE_LIGHT)
                    self.stats["unfavorited"] += 1
                    if not self.is_running:
                        return False
                    self._mark_for_sale(updated)
                    return False

        elif cleaning_mode == "favorite":
            if is_qualified:
                # 合格遗物收藏
                if relic_state == RELIC_STATE_LIGHT:
                    log("收藏遗物", "INFO")
                    self._toggle_favorite(card, RELIC_STATE_DARK_F)
                    self.stats["favorited"] += 1
                elif relic_state == RELIC_STATE_DARK_F:
                    log("已收藏，跳过", "INFO")
            else:
                # 不合格遗物取消收藏
                if relic_state == RELIC_STATE_DARK_F:
                    log("取消收藏", "INFO")
                    self._toggle_favorite(card, RELIC_STATE_LIGHT)
                    self.stats["unfavorited"] += 1

        return True  # 默认需要按右方向键

    def _print_stats(self, log, cleaning_mode='sell'):
        """打印统计信息"""
        log("=" * 50, "INFO")
        log("清理统计", "INFO")
        log("=" * 50, "INFO")
        log(f"总检测数: {self.stats['total_detected']}", "INFO")
        log(f"合格: {self.stats['qualified']}", "SUCCESS")
        log(f"不合格: {self.stats['unqualified']}", "INFO")
        log(f"跳过: {self.stats['skipped']}", "INFO")
        log(f"待售（未确认）: {self.pending_sell_count}", "INFO")
        log(f"收藏: {self.stats['favorited']}", "INFO")
        log(f"取消收藏: {self.stats['unfavorited']}", "INFO")
        log("=" * 50, "INFO")
