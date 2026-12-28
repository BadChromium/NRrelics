"""从 Steam 库检测本机游戏；复用已运行的进程，否则只启动一次。"""
import ctypes
import os
from pathlib import Path
import subprocess
import time

import win32api
import win32gui
import win32process
import win32ts

from core.repository_navigation import NavigationError


_GAME = 'nightreign.exe'
_APP_ID = '2622380'


def _running():
    return [pid for _, pid, name, _ in win32ts.WTSEnumerateProcesses()
            if name and name.casefold() == _GAME]


def _image_path(pid):
    # 只查询目标进程的映像路径，不读取进程内存。
    handle = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.c_ulong(len(buffer))
        if not ctypes.windll.kernel32.QueryFullProcessImageNameW(
                ctypes.c_void_p(int(handle)), 0, buffer, ctypes.byref(size)):
            raise NavigationError('无法核对游戏进程路径')
        return Path(buffer.value).resolve()
    finally:
        handle.Close()


def executable(value):
    path = Path(value or '')
    if (not path.is_absolute() or len(path.drive) != 2 or path.name.casefold() != _GAME
            or not path.is_file() or path.is_symlink()):
        raise NavigationError('请在通用设置中选择本机的 nightreign.exe')
    path = path.resolve(strict=True)
    if len(path.drive) != 2 or path.name.casefold() != _GAME:
        raise NavigationError('游戏路径不是本机的 nightreign.exe')
    return path


def _steam_entry(file, section):
    from core.save_manager import SaveManager

    data = SaveManager.parse_vdf(file.read_text(encoding='utf-8-sig'))
    for key, value in data.items():
        if key.casefold() == section and isinstance(value, dict):
            return value
    return {}


def _libraries(steam):
    yield steam
    try:
        folders = _steam_entry(steam / 'steamapps' / 'libraryfolders.vdf', 'libraryfolders')
    except (OSError, UnicodeError):
        return
    for index, entry in folders.items():
        # 老格式是编号直接对应目录，新格式在每个库的 path 字段中。
        value = entry.get('path') if isinstance(entry, dict) else entry
        if index.isdecimal() and isinstance(value, str):
            path = Path(value.replace('\\\\', '\\'))
            if path.is_absolute() and len(path.drive) == 2 and path != steam:
                yield path


def detect_game(steam_path=''):
    """只读 Steam 库和本游戏的安装清单，不遍历磁盘或执行清单里的命令。"""
    from core.save_manager import SaveManager

    root = SaveManager.resolve_steam_path(steam_path)
    if not root:
        return None
    matches = set()
    for library in _libraries(Path(root)):
        apps = library / 'steamapps'
        try:
            try:
                app = _steam_entry(apps / f'appmanifest_{_APP_ID}.acf', 'appstate')
            except FileNotFoundError:
                directory = 'ELDEN RING NIGHTREIGN'
            else:
                directory = app.get('installdir')
                if (app.get('appid') != _APP_ID or not isinstance(directory, str)
                        or not directory or directory in ('.', '..') or Path(directory).name != directory):
                    continue
            common = (apps / 'common').resolve(strict=True)
            game = executable(common / directory / 'Game' / _GAME)
            if game.is_relative_to(common):
                matches.add(game)
        except (OSError, ValueError, RuntimeError):
            continue
    # 多份安装不能仅凭库的排列顺序决定启动哪一份。
    return matches.pop() if len(matches) == 1 else None


def _await_intro(owner, hwnd, pid, cancelled, log):
    """片头可暂时没有稳定客户区。只观察本次启动的窗口，绝不在这里输入或夺回焦点。"""
    last_input = win32api.GetLastInputInfo()
    lost_since = previous = None
    deadline = time.monotonic() + 90

    def current_rect():
        nonlocal lost_since, last_input
        if cancelled():
            raise NavigationError('启动已取消')
        if (owner.game_window._hWnd != hwnd or not win32gui.IsWindow(hwnd)
                or win32process.GetWindowThreadProcessId(hwnd)[1] != pid
                or win32gui.GetClassName(hwnd) != owner.GAME_CLASS or win32gui.IsIconic(hwnd)):
            raise NavigationError('片头期间游戏窗口已改变或最小化，已停止')
        stamp = win32api.GetLastInputInfo()
        active = win32gui.GetForegroundWindow() == hwnd and win32gui.IsWindowVisible(hwnd)
        if not active or lost_since is not None:
            if lost_since is None:
                lost_since = time.monotonic()
                log('片头期间窗口暂不可用，等待游戏自行恢复，不发送按键', 'INFO')
            if stamp != last_input or time.monotonic() - lost_since >= 3:
                raise NavigationError('启动时游戏失去前台，已停止，未发送按键')
            if not active:
                return None
            lost_since = None
        last_input = stamp
        rect = owner._get_client_rect_screen_coords()
        return rect if owner.valid_client_rect(rect) else None

    while time.monotonic() < deadline:
        rect = current_rect()
        image = owner._capture_game_window() if rect else None
        observed = None
        if image is not None and rect == current_rect() and image.shape[:2] == (rect[3], rect[2]):
            state = owner.read_screen(image).startup()
            if state and rect == current_rect():
                observed = state, rect
                if observed == previous:
                    return
        previous = observed
        time.sleep(0.2)
    raise NavigationError('等待稳定的游戏标题画面超时，请检查简体中文界面和 16:9 窗口')


def game_path(settings):
    """手选路径优先。没有 Steam 库信息时仍可核对并接管正在运行的游戏。"""
    configured = settings.get('game_executable')
    if configured:
        return executable(configured)
    return detect_game(settings.get('steam_path'))


def prepare_task_path(settings):
    """在商店创建回滚点前校验安装路径；运行中的进程路径不作为下次启动依据。"""
    path = game_path(settings)
    try:
        running = _running()
        if len(running) > 1:
            raise NavigationError('无法锁定唯一的游戏进程')
        if running:
            actual = executable(_image_path(running[0]))
            if path and actual != path:
                raise NavigationError('已启动的游戏与设置路径不符')
        elif not path:
            raise NavigationError('未找到唯一的游戏安装，请在通用设置中选择 nightreign.exe')
    except win32api.error as exc:
        raise NavigationError('无法核对游戏进程，请检查运行权限或进程是否已退出') from exc
    return str(path) if path else ''


def _ensure_app_id(path):
    target = path.with_name('steam_appid.txt')
    try:
        try:
            # 独占创建，即使另一进程先一步创建也不覆盖。
            with target.open('xb') as stream:
                stream.write(_APP_ID.encode('ascii'))
        except FileExistsError:
            pass
        if target.is_symlink() or not target.is_file() or target.stat().st_size > 64:
            raise NavigationError(f'请检查 {target}，未启动游戏')
        if target.read_bytes().strip() != _APP_ID.encode('ascii'):
            raise NavigationError(f'{target} 的内容不是 {_APP_ID}，未覆盖文件或启动游戏')
    except OSError as exc:
        raise NavigationError(f'无法创建或核对 {target}，未启动游戏：{exc}') from exc


def locate_game(owner, cancelled, log):
    if cancelled():
        raise NavigationError('启动已取消')
    origin = win32gui.GetForegroundWindow()
    path = game_path(owner.settings)
    window = owner._find_game_window(strict=True)
    running = _running()
    if len(running) > 1 or (window and not running):
        raise NavigationError('无法锁定唯一的游戏进程')
    child = None
    if running:
        pid = running[0]
        log('检测到游戏进程，正在连接已运行的游戏。', 'INFO')
    else:
        if not path:
            raise NavigationError('未找到唯一的游戏安装，请在通用设置中选择 nightreign.exe')

        def check_launch():
            if cancelled() or _running():
                raise NavigationError('已取消或游戏正在启动，未重复启动')
            # Qt 显示为活动窗口时，系统前台仍可能属于别的程序。
            if (not origin or win32gui.GetForegroundWindow() != origin
                    or win32process.GetWindowThreadProcessId(origin)[1] != os.getpid()):
                raise NavigationError('请从本工具前台启动游戏')

        check_launch()
        _ensure_app_id(path)
        log('正在直接启动游戏，等待脱机标题画面。F11 可停止操作。', 'INFO')
        check_launch()
        child = subprocess.Popen([str(path)], cwd=str(path.parent))
        pid = child.pid
    owner.started_game = child is not None

    deadline = time.monotonic() + 90
    while not cancelled() and time.monotonic() < deadline:
        if child and child.poll() is not None:
            raise NavigationError('游戏进程已退出，未重试启动')
        if window:
            hwnd = window._hWnd
            if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
                raise NavigationError('游戏窗口不属于目标进程')
            owner.game_window = window
            rect = owner._get_client_rect_screen_coords()
            if win32gui.IsIconic(hwnd):
                raise NavigationError('游戏窗口已最小化，不能操作')
            if rect and min(rect[2:]) > 0 and win32gui.IsWindowVisible(hwnd):
                actual = executable(_image_path(pid))
                if path and actual != path:
                    raise NavigationError('已启动的游戏与设置路径不符')
                if win32gui.GetForegroundWindow() != hwnd:
                    # 只允许从仍在前台的本工具移交一次焦点。中途切走或系统拒绝就停止。
                    if (not origin or win32gui.GetForegroundWindow() != origin
                            or win32process.GetWindowThreadProcessId(origin)[1] != os.getpid() or cancelled()):
                        raise NavigationError('启动期间已切换到其他程序，未尝试切换前台')
                    try:
                        win32gui.SetForegroundWindow(hwnd)
                    except win32gui.error as exc:
                        raise NavigationError('系统拒绝切换游戏到前台，未发送按键') from exc
                    time.sleep(0.2)
                    if win32gui.GetForegroundWindow() != hwnd or cancelled():
                        raise NavigationError('游戏未保持在前台或已取消，未发送按键')
                if child is not None:
                    _await_intro(owner, hwnd, pid, cancelled, log)
                return hwnd, pid
        time.sleep(0.2)
        window = owner._find_game_window(strict=True)
    raise NavigationError('启动已取消' if cancelled() else '等待可用游戏窗口超时，未发送按键')
