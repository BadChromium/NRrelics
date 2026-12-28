"""Qt 主线程共用的自动化入口与持久化故障处理。"""
from functools import wraps
import json

import win32con
from qfluentwidgets import InfoBar


def can_start(page):
    window = page.window()
    if getattr(window, '_closing', False) or getattr(window, '_write_blocked', False):
        return False
    registered = getattr(window, '_registered_hotkeys', None)
    return registered is None or win32con.VK_F11 in registered


def load_settings_file(path):
    with open(path, encoding='utf-8') as stream:
        settings = json.load(stream)
    if not isinstance(settings, dict):
        raise ValueError('设置文件应为 JSON 对象')
    # 旧版的启动方式与快捷键不再决定任何任务行为。
    settings.pop('auto_start_game', None)
    settings.pop('background_mode', None)
    if not all(isinstance(settings.get(key, ''), str) for key in ('steam_path', 'game_executable')):
        raise ValueError('游戏或 Steam 路径无效，请检查 settings.json')
    return settings


def page_settings(page, path):
    # 页面绘制可以沿用上一次设置；任务启动时若读取失败则必须停止。
    page._settings_error = None
    try:
        return load_settings_file(path)
    except (OSError, ValueError) as exc:
        if not isinstance(exc, FileNotFoundError) or hasattr(page.window(), 'settings_page'):
            page._settings_error = str(exc)
        return getattr(page, 'settings', {})


def task_settings(page):
    from core.game_start import prepare_task_path
    from core.repository_navigation import NavigationError
    try:
        settings = page._load_settings()
        if getattr(page, '_settings_error', None):
            raise ValueError(page._settings_error)
        settings['game_executable'] = prepare_task_path(settings)
        return settings
    except (OSError, ValueError, NavigationError) as exc:
        page._on_log(f'任务未启动：{exc}', 'ERROR')
        InfoBar.error('任务未启动', str(exc), parent=page)
        return None


def set_task_ready(page, ready):
    page.start_btn.setEnabled(ready and not getattr(page.window(), '_write_blocked', False))


def write_failed(page, error):
    # 先禁止启动和恢复，再通知工作线程，最后显示错误，避免弹窗事件循环重入。
    window = page.window()
    window._write_blocked = True
    shop = getattr(window, 'shop_page', window)
    repo = getattr(window, 'repo_page', window)
    if getattr(shop, 'shop_thread', None) is not None:
        shop._stop_shopping()
    if getattr(repo, 'cleaning_thread', None) is not None:
        repo._stop_cleaning()
    optimizer = getattr(window, 'loadout_page', None)
    if optimizer is not None and optimizer.worker is not None:
        optimizer._stop_deep_search()
    message = f"{error}。已停止自动化；请检查磁盘空间和写入权限，修复后重启程序。"
    for target in (shop, repo):
        if hasattr(target, 'start_btn'):
            target.start_btn.setEnabled(False)
    if getattr(window, 'log_manager', None):
        window.log_manager.log(message, 'ERROR')
    InfoBar.error(title='写入失败', content=message, duration=-1, parent=window)


def writes_data(method):
    """不让 Qt 丢弃保存异常；失败路径不得发出成功信号。"""
    @wraps(method)
    def wrapped(page, *args, **kwargs):
        try:
            return method(page, *args, **kwargs)
        except OSError as exc:
            write_failed(page, exc)
            if getattr(page, '_presets_loaded', False):
                page._refresh_presets()
        except ValueError as exc:
            InfoBar.error(title='无法保存', content=str(exc), parent=page)
    return wrapped
