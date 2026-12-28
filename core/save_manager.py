"""
存档管理模块
处理Steam用户识别、存档备份与恢复
"""

import hashlib
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from core.utils import get_user_data_path, log_debug

try:
    import winreg
except ImportError:  # 非 Windows 环境下仍可运行路径相关测试
    winreg = None



class SaveManager:
    """存档管理器"""

    # 存档目录
    SAVE_DIR_BASE = os.path.join(os.environ.get("APPDATA", ""), "Nightreign")
    SAVE_FILENAME = "NR0000.sl2"

    # 备份目录
    BACKUP_DIR = get_user_data_path("data/save_backups")
    SL_FILENAME = 'sl_auto_backup.sl2'

    @staticmethod
    def _temporary_path(directory: str) -> str:
        fd, path = tempfile.mkstemp(prefix=".nrrelic_backup_", dir=directory)
        os.close(fd)
        return path

    def __init__(self, steam_path: str = ""):
        self._sl_snapshot = None
        self.steam_path = self.resolve_steam_path(steam_path)
        self.users = {}
        self._load_steam_users()
        os.makedirs(self.BACKUP_DIR, exist_ok=True)

    @classmethod
    def resolve_steam_path(cls, path: str) -> str:
        path = cls._normalize_steam_path(path)
        return path if cls.is_valid_steam_path(path) else cls.detect_steam_path()

    @staticmethod
    def _normalize_steam_path(path: str) -> str:
        """接受注册表中的 SteamPath、SteamExe 以及手动选择的目录。"""
        if not path:
            return ""
        path = str(path).strip().strip('"').strip()
        if not path:
            return ""
        path = os.path.normpath(os.path.expandvars(path))
        if os.path.basename(path).lower() == "steam.exe":
            path = os.path.dirname(path)
        # SteamPath 常为全小写，显示磁盘上实际的目录名，不猜测各段大小写。
        if os.path.isabs(path):
            try:
                return str(Path(path).resolve(strict=True))
            except (OSError, RuntimeError, ValueError):
                pass
        return path

    @classmethod
    def is_valid_steam_path(cls, path: str) -> bool:
        """安装目录应包含 Steam 程序或已登录用户配置。"""
        path = cls._normalize_steam_path(path)
        return bool(path) and (
            os.path.isfile(os.path.join(path, "steam.exe")) or
            os.path.isfile(os.path.join(path, "config", "loginusers.vdf"))
        )

    @staticmethod
    def _registry_steam_paths():
        """优先读取 Steam 官方安装信息，覆盖任意盘符和自定义目录。"""
        if winreg is None:
            return []
        locations = (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", ("SteamPath", "SteamExe")),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", ("InstallPath", "SteamPath")),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", ("InstallPath", "SteamPath")),
        )
        paths = []
        for hive, key_name, value_names in locations:
            try:
                with winreg.OpenKey(hive, key_name) as key:
                    for value_name in value_names:
                        try:
                            value, _ = winreg.QueryValueEx(key, value_name)
                            if value:
                                paths.append(value)
                        except OSError:
                            continue
            except OSError:
                continue
        return paths

    @classmethod
    def detect_steam_path(cls) -> str:
        """注册表优先；失效时检查所有盘符上的常见安装目录。"""
        candidates = list(cls._registry_steam_paths())
        try:
            drives = os.listdrives()
        except (AttributeError, OSError):
            drives = []
        for drive in drives:
            candidates.extend(os.path.join(drive, suffix) for suffix in (
                "Steam", os.path.join("Program Files (x86)", "Steam"),
                os.path.join("Program Files", "Steam"),
                os.path.join("Games", "Steam"), os.path.join("Apps", "Steam"),
            ))
        candidates.extend(os.path.join(os.environ[name], "Steam")
                          for name in ("ProgramFiles(x86)", "ProgramFiles")
                          if os.environ.get(name))

        seen = set()
        configuration_only_path = ""
        for candidate in candidates:
            path = cls._normalize_steam_path(candidate)
            key = os.path.normcase(path)
            if key not in seen:
                seen.add(key)
                if cls.is_valid_steam_path(path):
                    if os.path.isfile(os.path.join(path, "steam.exe")):
                        return path
                    if not configuration_only_path:
                        configuration_only_path = path
        return configuration_only_path

    @staticmethod
    def parse_vdf(content: str) -> dict:
        """简易VDF解析器"""
        result = {}
        stack = [result]
        key = None

        for line in content.split('\n'):
            line = line.strip()
            if not line or line.startswith('//'):
                continue

            kv_match = re.match(r'"([^"]*?)"\s+"([^"]*?)"', line)
            if kv_match:
                stack[-1][kv_match.group(1)] = kv_match.group(2)
                continue

            key_match = re.match(r'"([^"]*?)"', line)
            if key_match:
                key = key_match.group(1)
                continue

            if line == '{':
                if key is not None:
                    new_dict = {}
                    stack[-1][key] = new_dict
                    stack.append(new_dict)
                    key = None
                continue

            if line == '}':
                if len(stack) > 1:
                    stack.pop()
                continue

        return result

    def _load_steam_users(self):
        """从loginusers.vdf加载Steam用户信息"""
        self.users = {}
        if not self.steam_path:
            return

        vdf_path = os.path.join(self.steam_path, "config", "loginusers.vdf")
        if not os.path.exists(vdf_path):
            return

        try:
            with open(vdf_path, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read()

            data = self.parse_vdf(content)
            users_data = data.get("users", {})
            for steam_id, info in users_data.items():
                if isinstance(info, dict):
                    self.users[steam_id] = {
                        "name": info.get("PersonaName", info.get("AccountName", steam_id)),
                        "account_name": info.get("AccountName", ""),
                        "most_recent": info.get("MostRecent", "0") == "1"
                    }
        except Exception as e:
            log_debug(f"[错误] 解析Steam用户信息失败: {e}")

    def get_users(self) -> dict:
        """获取所有Steam用户"""
        return self.users

    def get_most_recent_user(self) -> str:
        """获取最近登录的用户ID"""
        for steam_id, info in self.users.items():
            if info.get("most_recent"):
                return steam_id
        if self.users:
            return next(iter(self.users))
        return ""

    def get_save_path(self, steam_id: str) -> str:
        """获取指定用户的存档路径"""
        return os.path.join(self.SAVE_DIR_BASE, steam_id, self.SAVE_FILENAME)

    def get_save_info(self, steam_id: str) -> dict:
        """获取存档信息"""
        save_path = self.get_save_path(steam_id)
        if not os.path.exists(save_path):
            return {"exists": False, "modified_time": "", "size": 0}

        stat = os.stat(save_path)
        modified_time = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "exists": True,
            "modified_time": modified_time,
            "size": stat.st_size
        }

    def get_backups(self, steam_id: str) -> list:
        """获取指定用户的所有备份"""
        backup_dir = os.path.join(self.BACKUP_DIR, steam_id)
        if not os.path.exists(backup_dir):
            return []

        backups = []
        for filename in os.listdir(backup_dir):
            if filename.endswith(".sl2"):
                filepath = os.path.join(backup_dir, filename)
                stat = os.stat(filepath)
                modified_time = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                display_name = filename[:-4]
                backups.append({
                    "filename": filename,
                    "display_name": display_name,
                    "path": filepath,
                    "modified_time": modified_time,
                    "size": stat.st_size
                })

        backups.sort(key=lambda x: x["modified_time"], reverse=True)
        return backups

    def backup_save(self, steam_id: str, backup_name: str = "") -> tuple:
        """备份存档"""
        save_path = self.get_save_path(steam_id)
        if not os.path.exists(save_path):
            return False, "存档文件不存在"

        if not backup_name:
            backup_name = datetime.now().strftime("%Y%m%d_%H%M%S")

        backup_name = re.sub(r'[<>:"/\\|?*]', '_', backup_name)
        if (backup_name + '.sl2').casefold() == self.SL_FILENAME:
            return False, '此名称保留给商店自动回滚点，请使用其他名称'
        backup_dir = os.path.join(self.BACKUP_DIR, steam_id)
        os.makedirs(backup_dir, exist_ok=True)

        backup_path = os.path.join(backup_dir, f"{backup_name}.sl2")
        if os.path.exists(backup_path):
            return False, f"已存在同名备份: {backup_name}"

        temp_save = None
        try:
            temp_save = self._temporary_path(backup_dir)
            shutil.copy2(save_path, temp_save)
            os.replace(temp_save, backup_path)
            temp_save = None
            return True, f"备份成功: {backup_name}"
        except Exception as e:
            return False, f"备份失败: {e}"
        finally:
            if temp_save and os.path.exists(temp_save):
                os.remove(temp_save)

    @staticmethod
    def _file_state(path):
        info = os.stat(path)
        if os.path.islink(path) or not os.path.isfile(path) or not info.st_size:
            raise OSError('存档或备份不是非空的独立文件')
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    @staticmethod
    def _digest(path):
        # 不按文件大小或时间戳猜测内容；启动时也只在内存中保存摘要。
        digest = hashlib.sha256()
        with open(path, 'rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.digest()

    def _checked_copy(self, source, directory, state, digest):
        """返回已核对、可在同目录原子替换的临时文件。出错不留下半个存档。"""
        temporary = self._temporary_path(directory)
        try:
            shutil.copy2(source, temporary)
            with open(temporary, 'r+b') as stream:
                os.fsync(stream.fileno())
            if (self._file_state(temporary)[2:] != state[2:] or self._digest(temporary) != digest
                    or self._file_state(source) != state or self._digest(source) != digest):
                raise OSError('副本不完整或源文件正在更新，未替换目标')
            return temporary
        except BaseException:
            if os.path.exists(temporary):
                os.remove(temporary)
            raise

    def prepare_sl_backup(self, steam_id: str) -> str:
        """只维护一个账号内的自动回滚点。内容未变则复用，手动备份与该槽分离。"""
        self._sl_snapshot = None
        if not re.fullmatch(r"[0-9]+", steam_id):
            raise ValueError('无法确定存档所属账号')
        source = self.get_save_path(steam_id)
        directory = os.path.join(self.BACKUP_DIR, steam_id)
        target = os.path.join(directory, self.SL_FILENAME)
        os.makedirs(directory, exist_ok=True)
        state = self._file_state(source)
        digest = self._digest(source)
        previous = self._file_state(target) if os.path.lexists(target) else None
        if previous and os.path.samefile(target, source):
            raise OSError('回滚点不能与当前存档共用文件')
        if not previous or self._digest(target) != digest:
            temporary = self._checked_copy(source, directory, state, digest)
            try:
                current = self._file_state(target) if os.path.lexists(target) else None
                if current != previous or self._file_state(source) != state:
                    raise OSError('存档或回滚点正在更新，未开始任务')
                os.replace(temporary, target)
            finally:
                if os.path.exists(temporary):
                    os.remove(temporary)
        elif self._file_state(target) != previous or self._file_state(source) != state:
            raise OSError('存档或回滚点正在更新，未开始任务')
        self._sl_snapshot = (steam_id, target, self._file_state(target), digest)
        return target

    def restore_save(self, steam_id: str, backup_path: str, *, automatic=False) -> tuple:
        """仅恢复存档。自动恢复只认本轮核对的回滚点，不再生成或覆盖 .bak。"""
        save_path = self.get_save_path(steam_id)
        save_dir = os.path.dirname(save_path)
        temp_save = temp_bak = None
        try:
            source = self._file_state(backup_path)
            digest = self._digest(backup_path)
            if automatic and self._sl_snapshot != (steam_id, backup_path, source, digest):
                raise OSError('回滚点不属于本轮任务或内容已更改')
            original = self._file_state(save_path) if os.path.lexists(save_path) else None
            if (automatic and not original) or (original and os.path.samefile(backup_path, save_path)):
                raise OSError('无法核对独立的存档和回滚点')
            os.makedirs(save_dir, exist_ok=True)
            temp_save = self._checked_copy(backup_path, save_dir, source, digest)
            if original and not automatic:
                temp_bak = self._checked_copy(save_path, save_dir, original, self._digest(save_path))
                os.replace(temp_bak, save_path + '.bak')
                temp_bak = None
            current = self._file_state(save_path) if os.path.lexists(save_path) else None
            if current != original or self._file_state(backup_path) != source:
                raise OSError('存档或备份正在更新，未执行恢复')
            os.replace(temp_save, save_path)
            temp_save = None
            return True, "存档恢复成功；如需更新遗物库存，请在遗物管理中点击刷新库存"
        except Exception as e:
            return False, f"恢复失败: {e}"
        finally:
            for path in (temp_save, temp_bak):
                if path and os.path.exists(path):
                    os.remove(path)


    def rename_backup(self, old_path: str, new_name: str) -> tuple:
        """重命名备份"""
        if not os.path.exists(old_path):
            return False, "备份文件不存在"

        new_name = re.sub(r'[<>:"/\\|?*]', '_', new_name)
        if (new_name + '.sl2').casefold() == self.SL_FILENAME:
            return False, '此名称保留给商店自动回滚点，请使用其他名称'
        new_path = os.path.join(os.path.dirname(old_path), f"{new_name}.sl2")

        if os.path.exists(new_path):
            return False, f"已存在同名备份: {new_name}"

        try:
            os.rename(old_path, new_path)
            return True, f"重命名成功: {new_name}"
        except Exception as e:
            return False, f"重命名失败: {e}"

    def delete_backup(self, backup_path: str) -> tuple:
        """删除备份"""
        if not os.path.exists(backup_path):
            return False, "备份文件不存在"

        try:
            os.remove(backup_path)
            return True, "删除成功"
        except Exception as e:
            return False, f"删除失败: {e}"

    def set_steam_path(self, steam_path: str):
        """设置Steam路径并重新加载用户"""
        self.steam_path = self.resolve_steam_path(steam_path)
        self._load_steam_users()
