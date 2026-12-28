"""
预设管理器
负责预设的CRUD操作、持久化和词条库加载
"""

import json
import os
import uuid
from copy import copy
import tempfile
from pathlib import Path
from typing import Dict, List, Optional
from core.utils.storage import write_atomic
from core.utils import get_resource_path, get_user_data_path, log_debug
from core.relic_scoring import POSITIVE_TIERS, NEGATIVE_TIERS



_MAX_PRESET_BYTES = 10 * 1024 * 1024

# 预设类型常量
PRESET_TYPE_NORMAL_WHITELIST = "normal_whitelist"
PRESET_TYPE_DEEPNIGHT_WHITELIST = "deepnight_whitelist"
PRESET_TYPE_DEEPNIGHT_BLACKLIST = "deepnight_blacklist"


def _commit(manager, **changes):
    """仅替换已复制的字段；写文件期间所有读者仍看到原来的规则。"""
    staged = copy(manager)
    for key, value in changes.items():
        setattr(staged, key, value)
    try:
        staged.save_presets()
    except (TypeError, ValueError) as exc:
        raise OSError(f"预设写入失败：{exc}") from exc
    for key, value in changes.items():
        setattr(manager, key, value)


def commit_dedicated(manager, mode, presets):
    if mode not in ("normal", "deepnight"):
        raise ValueError("未知遗物模式")
    field = 'normal_dedicated' if mode == 'normal' else 'deepnight_whitelist_dedicated'
    _commit(manager, **{field: presets})


def set_all_active(manager, mode, active):
    presets = manager.get_dedicated_presets(mode)
    if not any(p.get('is_active', True) != active for p in presets.values()):
        return False
    updated = {key: dict(p, is_active=active) for key, p in presets.items()}
    commit_dedicated(manager, mode, updated)
    # 已展开的卡片仍持有原记录引用，提交后再同步。
    for preset in presets.values():
        preset['is_active'] = active
    return True


class PresetManager:
    """预设管理器"""

    @classmethod
    def _screening_default(cls, path):
        """可选的本地筛选初始副本；绝不把配装库作为其缺失时的替代品。"""
        path = Path(path)
        directory = path.parent / 'screening_defaults'
        if not directory.exists() or path.name not in ('presets_shop.json', 'presets_repo.json'):
            return None
        source = directory / path.name
        if not source.is_file():
            raise ValueError(f"缺少筛选初始预设：{source.name}")
        data = cls._read_document(source)
        scope = path.stem.removeprefix('presets_')
        if data.get('_preset_scope') not in (None, scope) or not cls._is_screening(data):
            raise ValueError(f"筛选初始预设用途不符：{source.name}")
        return data

    @classmethod
    def for_pages(cls, data_dir="data", *, separate=False):
        """已有独立文件时优先使用；未拆分的上游安装保留共享及增量刷新。"""
        paths = {scope: Path(get_user_data_path(os.path.join(data_dir, f"presets_{scope}.json")))
                 for scope in ("shop", "repo")}
        missing = [scope for scope, path in paths.items() if not path.exists()]
        directory = paths["shop"].parent
        pinned = (directory / 'screening_defaults').exists()
        if len(missing) == 2 and not separate and not pinned:
            shared = cls(data_dir)
            return shared, shared
        if not missing:
            return cls(data_dir, scope="shop"), cls(data_dir, scope="repo")

        # 两份都能写入并读回后才发布。失败仅回收本次创建且仍指向暂存文件的路径。
        legacy = directory / "presets.json"
        seed = cls._read_document(legacy) if not pinned and legacy.exists() else None
        if seed is not None and seed.get('_preset_scope') is not None:
            raise ValueError("共享预设的用途标记不正确")
        with tempfile.TemporaryDirectory(dir=directory, prefix=".split-") as staging:
            staged = {}
            for scope in missing:
                path = Path(staging) / paths[scope].name
                initial = cls._screening_default(paths[scope]) if pinned else seed
                if initial is not None:
                    cls._write_document(str(path), initial, overwrite=False)
                cls(staging, scope=scope)
                staged[scope] = path
            created = []
            try:
                for scope, source in staged.items():
                    target = paths[scope]
                    try:
                        os.link(source, target)
                    except FileExistsError:
                        continue  # 并发创建的文件由原作者拥有，不覆盖。
                    created.append((source, target))
                return cls(data_dir, scope="shop"), cls(data_dir, scope="repo")
            except Exception:
                for source, target in created:
                    if target.exists() and not target.is_symlink() and target.samefile(source):
                        target.unlink()
                raise

    @classmethod
    def for_loadout(cls, shop, repo):
        """旧筛选库没有配装分级。单独保存配装库，不向筛选规则混入流派。"""
        target = Path(repo.presets_file).with_name('presets_loadout.json')
        if not (shop.screening_only or repo.screening_only or target.exists()):
            return repo  # 未启用独立配装库的原版 3.1.2 继续使用原有分级预设。
        if not target.exists():
            if not repo.screening_only:
                # 仅商店切回旧规则时，配装原本读取的是仓库侧，优先保留其自定义分级。
                seed = cls._read_document(repo.presets_file)
                if cls._is_screening(seed) or seed.get('_preset_scope') not in (None, repo.scope):
                    raise ValueError('仓库预设已更改，请重新加载后再拆分配装库')
            else:
                shared = target.with_name('presets.json')
                seed = cls._read_document(shared) if shared.exists() else None
                if not seed or cls._is_screening(seed) or seed.get('_preset_scope'):
                    seed = cls._read_document(get_resource_path('data/default_presets.json'))
            seed.pop('scoring', None)  # 评分权重仍由当前设置管理。
            seed.update(_preset_scope='loadout', default_catalog_version=3)
            cls._write_document(target, seed, overwrite=False)
        return cls(repo.data_dir, scope='loadout')

    @staticmethod
    def _is_screening(data):
        return data.get('version') == '1.0' or data.get('_screening_only') is True

    def __init__(self, data_dir: str = "data", scope: Optional[str] = None):
        if scope not in (None, "shop", "repo", "loadout"):
            raise ValueError("预设用途必须是商店筛选、仓库清理或配装优化")
        self.screening_only = False
        self.scope = scope
        self.data_dir = data_dir
        filename = f"presets_{scope}.json" if scope else "presets.json"
        self.presets_file = get_user_data_path(os.path.join(data_dir, filename))
        if scope in ("shop", "repo") and not os.path.exists(self.presets_file):
            legacy = os.path.join(os.path.dirname(self.presets_file), "presets.json")
            data = self._screening_default(self.presets_file)
            if data is None and os.path.exists(legacy):
                data = self._read_document(legacy)
            if data is not None:
                # 原文件不变；并发启动时也不能覆盖已创建的独立预设。
                self._write_document(self.presets_file, data, overwrite=False)

        # 预设存储结构
        self.normal_general = None
        self.deepnight_general = None
        self.normal_dedicated = {}
        self.deepnight_whitelist_dedicated = {}
        self.deepnight_blacklist = None
        self.default_catalog_version = 0

        # 词条库缓存
        self._vocab_cache = {}

        # 加载预设
        self._loaded = False
        self.load_presets()

    def load_presets(self):
        """完整验证后再更新内存。既有个人规则不隐式混入新启用的内置方案。"""
        if not os.path.exists(self.presets_file):
            if self._loaded:
                raise ValueError("预设文件已丢失，未重置已有规则")
            self._initialize_default_presets()
            self.save_presets()
            self._loaded = True
            return
        data = self._read_document(self.presets_file)
        if self.scope == 'loadout' and self._is_screening(data):
            raise ValueError('配装库不能使用旧筛选预设')
        if data.get('_preset_scope') not in (None, self.scope):
            raise ValueError("预设用途与当前文件不符，请通过设置页导入")
        if (self.scope is None and not self._is_screening(data)
                and data['version'] == '2.0' and data.get('default_catalog_version', 0) < 3):
            staged = copy(self)
            staged._apply_document(data)
            staged._merge_bundled_defaults()
            staged.save_presets()
            self.__dict__.update(vars(staged))
        else:
            self._apply_document(data)

    def _apply_document(self, data):
        self.screening_only = self._is_screening(data)
        self.normal_general = data['normal_general']
        self.deepnight_general = data['deepnight_general']
        self.normal_dedicated = data['normal_dedicated']
        self.deepnight_whitelist_dedicated = data['deepnight_whitelist_dedicated']
        self.deepnight_blacklist = data['deepnight_blacklist']
        self.default_catalog_version = data.get('default_catalog_version', 0 if data['version'] == '2.0' else 3)
        self._loaded = True

    def save_presets(self):
        """保存预设到文件"""
        data = {
            "version": "2.0",
            "default_catalog_version": self.default_catalog_version,
            "normal_general": self.normal_general,
            "deepnight_general": self.deepnight_general,
            "normal_dedicated": self.normal_dedicated,
            "deepnight_whitelist_dedicated": self.deepnight_whitelist_dedicated,
            "deepnight_blacklist": self.deepnight_blacklist
        }
        if self.scope:
            data['_preset_scope'] = self.scope
        if self.screening_only:
            data['_screening_only'] = True
        self._write_document(self.presets_file, data)

    @staticmethod
    def _write_document(path, data, *, overwrite=True):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
        if len(data) > _MAX_PRESET_BYTES:
            raise ValueError("预设文件超过安全大小上限")
        write_atomic(path, data, overwrite=overwrite)

    @staticmethod
    def _read_document(path):
        with open(path, 'rb') as handle:
            raw = handle.read(_MAX_PRESET_BYTES + 1)
        if len(raw) > _MAX_PRESET_BYTES:
            raise ValueError("预设文件超过安全大小上限")
        try:
            data = json.loads(raw.decode('utf-8-sig'))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"预设文件格式错误：{exc}") from exc
        fields = ('version', 'normal_general', 'deepnight_general', 'normal_dedicated',
                  'deepnight_whitelist_dedicated', 'deepnight_blacklist')
        if not isinstance(data, dict) or any(field not in data for field in fields):
            raise ValueError("预设配置缺少必要字段")
        for key in ('normal_dedicated', 'deepnight_whitelist_dedicated'):
            if not isinstance(data[key], dict):
                raise ValueError("专用预设必须是对象")
            if any(not isinstance(record, dict) for record in data[key].values()):
                raise ValueError("专用预设条目必须是对象")
        records = [data[key] for key in ('normal_general', 'deepnight_general', 'deepnight_blacklist')]
        records.extend(data['normal_dedicated'].values())
        records.extend(data['deepnight_whitelist_dedicated'].values())
        for record in records:
            if record is None:
                continue
            if not isinstance(record, dict):
                raise ValueError("预设条目必须是对象")
            if 'affixes' not in record:
                raise ValueError("预设条目缺少词条列表")
            for key in ('affixes', 'required_affixes', 'blacklist_exceptions', 'excluded_affixes'):
                if key in record and (not isinstance(record[key], list) or
                                      not all(isinstance(item, str) for item in record[key])):
                    raise ValueError(f"预设 {key} 必须是词条列表")
            for key in ('affix_tiers', 'negative_tiers'):
                if key in record:
                    PresetManager._checked_negative_tiers(record[key])
            if 'official_scores' in record:
                PresetManager._checked_official_scores(record['official_scores'])
            if 'required_affix_groups' in record:
                PresetManager._validate_required_groups(record['required_affix_groups'])
            if 'is_active' in record and type(record['is_active']) is not bool:
                raise ValueError("预设启用状态必须是布尔值")
        if type(data.get('default_catalog_version', 0)) is not int:
            raise ValueError("预设目录版本无效")
        if 'scoring' in data and not isinstance(data['scoring'], dict):
            raise ValueError("评分配置无效")
        if data.get('_preset_scope') not in (None, 'shop', 'repo', 'loadout'):
            raise ValueError("预设用途标记无效")
        return data

    def export_presets(self, path: str, *, scoring=None):
        """仅导出当前用途；禁止把另一侧或旧共享预设当导出目标覆盖。"""
        directory = os.path.dirname(self.presets_file)
        destination = os.path.normcase(os.path.realpath(path))
        if Path(path).suffix.lower() != '.json' or Path(destination).suffix.lower() != '.json':
            raise ValueError("预设只能导出为 JSON 文件，请勿选择存档或数据库")
        if Path(destination).is_relative_to(Path(get_resource_path('data/relic_optimizer')).resolve()):
            raise ValueError("不能覆盖内置配装模板")
        for filename in ('presets.json', 'presets_shop.json', 'presets_repo.json', 'presets_loadout.json',
                         'screening_defaults/presets_shop.json', 'screening_defaults/presets_repo.json',
                         'settings.json', 'optimizer_presets.json', 'optimizer_rules.json', 'shop_qualified_relics.json',
                         'affix_catalog.json', 'build_requirements.json', 'default_presets.json',
                         'official_relics.json', 'vessels.json'):
            live = os.path.join(directory, filename)
            for protected in (live, live + '.backup'):
                if destination == os.path.normcase(os.path.realpath(protected)):
                    raise ValueError("不能覆盖正在使用的预设或其备份，请选择其他导出位置")
                if os.path.exists(path) and os.path.exists(protected) and os.path.samefile(path, protected):
                    raise ValueError("导出目标指向正在使用的预设")
        data = self._read_document(self.presets_file)
        if getattr(self, 'scope', None):
            data['_preset_scope'] = self.scope
        if scoring is not None:
            data['scoring'] = scoring
        self._write_document(path, data)

    def import_presets(self, path: str, *, allow_cross_scope: bool = False):
        """验证后原子替换选定用途，另一侧及旧共享文件保持不变。"""
        data = self._read_document(path)
        source_scope = data.get('_preset_scope')
        if self.scope == 'loadout':
            if source_scope in ('shop', 'repo') or self._is_screening(data):
                raise ValueError('不能将筛选预设导入配装库')
        elif source_scope == 'loadout':
            raise ValueError('不能将配装库导入自动筛选')
        if source_scope and source_scope != getattr(self, 'scope', None) and not allow_cross_scope:
            raise ValueError("导入文件来自另一用途，须明确确认目标后才能复制")
        scoring = data.pop('scoring', None)
        if self.scope:
            data['_preset_scope'] = self.scope
        else:
            data.pop('_preset_scope', None)
        # 导入是用户明确指定的快照，重启时也不得隐式追加内置预设。
        data['default_catalog_version'] = max(3, data.get('default_catalog_version', 0))
        target = Path(self.presets_file)
        if target.exists():
            if (self.scope in (None, 'repo') and self._is_screening(data)
                    and not self.screening_only):
                # 导入旧规则前先保留原配装库，包括用户修改过的流派。
                grade_file = target.with_name('presets_loadout.json')
                if not grade_file.exists():
                    current = self._read_document(target)
                    current.update(_preset_scope='loadout')
                    self._write_document(grade_file, current, overwrite=False)
            self._write_document(self.presets_file + '.backup', target.read_bytes())
        self._write_document(self.presets_file, data)
        self._apply_document(data)
        return scoring

    def _initialize_default_presets(self):
        """初始化默认预设"""
        try:
            with open(get_resource_path('data/default_presets.json'), encoding='utf-8') as f:
                bundled = json.load(f)
            self.normal_general = bundled['normal_general']
            self.deepnight_general = bundled['deepnight_general']
            self.normal_dedicated = bundled['normal_dedicated']
            self.deepnight_whitelist_dedicated = bundled['deepnight_whitelist_dedicated']
            self.deepnight_blacklist = bundled['deepnight_blacklist']
            self.default_catalog_version = 3
            return
        except (OSError, ValueError, KeyError) as exc:
            log_debug(f"[警告] 内置默认预设不可用: {exc}")

        # 普通模式通用预设
        self.normal_general = {
            "id": "normal_general",
            "name": "普通通用预设",
            "type": PRESET_TYPE_NORMAL_WHITELIST,
            "affixes": [],
            "is_general": True,
            "is_active": True
        }

        # 深夜模式通用预设
        self.deepnight_general = {
            "id": "deepnight_general",
            "name": "深夜通用预设",
            "type": PRESET_TYPE_DEEPNIGHT_WHITELIST,
            "affixes": [],
            "is_general": True,
            "is_active": True
        }

        # 深夜黑名单预设
        self.deepnight_blacklist = {
            "id": "deepnight_blacklist",
            "name": "深夜黑名单",
            "type": PRESET_TYPE_DEEPNIGHT_BLACKLIST,
            "affixes": [],
            "is_general": False,
            "is_active": True
        }

    @property
    def default_label(self):
        pinned = self.scope in ('shop', 'repo') and (Path(self.presets_file).parent / 'screening_defaults').exists()
        return '本地初始筛选预设' if pinned else '程序内置版本'

    def restore_bundled_defaults(self):
        """仅重置当前用途；旧版筛选优先恢复本地初始规则。"""
        initial = self._screening_default(self.presets_file)
        if initial is not None:
            self._write_document(self.presets_file, initial)
            self._apply_document(initial)
            self._vocab_cache.clear()
            return
        with open(get_resource_path('data/default_presets.json'), encoding='utf-8') as source:
            bundled = json.load(source)
        fields = ('normal_general', 'deepnight_general', 'normal_dedicated',
                  'deepnight_whitelist_dedicated', 'deepnight_blacklist')
        for field in fields:
            if field not in bundled:
                raise ValueError(f'内置默认预设缺少 {field}')
        target = Path(self.presets_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {field: bundled[field] for field in fields}
        payload.update(version='2.0', default_catalog_version=3)
        if self.scope:
            payload['_preset_scope'] = self.scope
        self._write_document(self.presets_file, payload)
        self._apply_document(payload)
        self._vocab_cache.clear()

    def _merge_bundled_defaults(self):
        """One-time migration: add missing builds and official scores without replacing edits."""
        try:
            with open(get_resource_path('data/default_presets.json'), encoding='utf-8') as f:
                bundled = json.load(f)
        except (OSError, ValueError) as exc:
            log_debug(f"[警告] 无法迁移内置预设: {exc}")
            return
        self.normal_general = self.normal_general or bundled['normal_general']
        self.deepnight_general = self.deepnight_general or bundled['deepnight_general']
        self.deepnight_blacklist = self.deepnight_blacklist or bundled['deepnight_blacklist']
        for mode, field in (('normal', 'normal_dedicated'),
                            ('deepnight', 'deepnight_whitelist_dedicated')):
            current = getattr(self, field)
            for pid, preset in bundled[field].items():
                if pid not in current:
                    current[pid] = preset
                elif mode == 'normal':
                    if 'official_scores' not in current[pid]:
                        current[pid]['official_scores'] = preset.get('official_scores', {}).copy()
                    for affix in ('出击时，武器战技改为落雷',
                                  '【追踪者】发动技艺时，轻攻击能使出缠绕火焰的追加攻击（仅限大剑）'):
                        if affix in preset.get('affixes', []) and affix not in current[pid].get('affixes', []):
                            current[pid].setdefault('affixes', []).append(affix)
                            current[pid].setdefault('affix_tiers', {})[affix] = preset['affix_tiers'][affix]
                if pid in {f'build_{build_id}_{mode}' for build_id in ('R01', 'R02', 'R07')}:
                    affix = '血量偏低时，能提升减伤率'
                    if affix not in current[pid].get('affixes', []):
                        current[pid].setdefault('affixes', []).append(affix)
                        current[pid].setdefault('affix_tiers', {})[affix] = 'secondary'
        # 旧整合流派会把互斥的武器池或法祷分支一起计分。保留用户修改，
        # 但默认停用旧预设，由拆分后的独立预设接替。
        merged_ids = {
            'C27', 'C28', 'C41', 'C42', 'C13', 'C14', 'D12', 'D14',
            'R14', 'V09', 'V10', 'V14', 'H03', 'H07', 'E13', 'E15',
            'S12', 'U10', 'W7', 'G3', 'D15', 'R15', 'H11', 'S13',
        }
        for build_id in merged_ids:
            for field, suffix in (('normal_dedicated', 'normal'),
                                  ('deepnight_whitelist_dedicated', 'deepnight')):
                old = getattr(self, field).get(f'build_{build_id}_{suffix}')
                if old:
                    old['is_active'] = False
        self.default_catalog_version = 3

    def load_vocabulary(self, preset_type: str, for_editing: bool = True) -> List[str]:
        """
        加载词条库

        Args:
            preset_type: 预设类型
            for_editing: 是否用于编辑（True=仅加载常规词条，False=加载完整词条库）

        Returns:
            词条列表（已清洗）
        """
        # 生成缓存键（区分编辑和识别）
        cache_key = f"{preset_type}_{'edit' if for_editing else 'full'}"

        # 检查缓存
        if cache_key in self._vocab_cache:
            return self._vocab_cache[cache_key]

        # 确定词条库文件
        if preset_type == PRESET_TYPE_NORMAL_WHITELIST:
            # 编辑模式：只加载normal.txt
            # 识别模式：加载normal.txt + normal_special.txt
            files = ["normal.txt"] if for_editing else ["normal.txt", "normal_special.txt"]
        elif preset_type == PRESET_TYPE_DEEPNIGHT_WHITELIST:
            files = ["deepnight_pos.txt"]
        elif preset_type == PRESET_TYPE_DEEPNIGHT_BLACKLIST:
            files = ["deepnight_neg.txt"]
        else:
            return []

        vocabulary = []
        for filename in files:
            # 词条库是静态资源，只读
            filepath = get_resource_path(os.path.join(self.data_dir, filename))
            if not os.path.exists(filepath):
                log_debug(f"[警告] 词条库文件不存在: {filepath}")
                continue

            with open(filepath, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue

                    # 支持两种格式：行号→词条 或 直接词条
                    if '→' in line:
                        entry = line.split('→', 1)[1].strip()
                    else:
                        entry = line

                    # 不清洗词条，保留原始格式（包括【】等特殊符号）
                    if entry:
                        vocabulary.append(entry)

        # 缓存
        self._vocab_cache[cache_key] = vocabulary
        return vocabulary

    # ==================== 通用预设操作 ====================

    def get_general_preset(self, mode: str) -> Optional[Dict]:
        """获取通用预设"""
        if mode == "normal":
            return self.normal_general
        elif mode == "deepnight":
            return self.deepnight_general
        return None

    def _preset_tiers(self, affixes, tiers, inherited=()):
        if self.screening_only and not tiers:
            return None  # 不能给旧版勾选的词条凭空添加“次要”评分。
        return self._checked_tiers(affixes, tiers, inherited)

    @staticmethod
    def _checked_tiers(affixes, tiers, inherited=()):
        if tiers is None:
            return None
        allowed = set(affixes) | set(inherited)
        if not isinstance(tiers, dict) or any(
                name not in allowed or tier not in POSITIVE_TIERS + NEGATIVE_TIERS
                for name, tier in tiers.items()):
            raise ValueError("词条等级配置无效")
        return {**{name: tiers.get(name, "secondary") for name in affixes},
                **{name: tier for name, tier in tiers.items() if name in inherited}}

    @staticmethod
    def _checked_negative_tiers(tiers):
        if tiers is None:
            return None
        if not isinstance(tiers, dict) or any(
                not isinstance(name, str) or tier not in POSITIVE_TIERS + NEGATIVE_TIERS
                for name, tier in tiers.items()):
            raise ValueError("负面词条等级配置无效")
        return tiers.copy()

    def update_general_preset(self, mode: str, affixes: List[str], affix_tiers=None,
                              negative_tiers=None, official_scores=None):
        """更新通用预设的词条"""
        grades = self._preset_tiers(affixes, affix_tiers)
        if mode == "normal":
            preset = self.normal_general
        elif mode == "deepnight":
            preset = self.deepnight_general
        else:
            raise ValueError("未知遗物模式")
        preset = dict(preset, affixes=list(affixes))
        preset["affix_tiers"] = (grades if grades is not None else
                                 {a: t for a, t in preset.get("affix_tiers", {}).items() if a in affixes})
        if mode == "deepnight" and negative_tiers is not None:
            preset["negative_tiers"] = self._checked_negative_tiers(negative_tiers)
        if mode == 'normal' and official_scores is not None:
            preset['official_scores'] = self._checked_official_scores(official_scores)
        _commit(self, **{mode + '_general': preset})

    # ==================== 专用预设操作 ====================

    def get_dedicated_presets(self, mode: str) -> Dict[str, Dict]:
        """获取专用预设列表"""
        if mode == "normal":
            return self.normal_dedicated
        elif mode == "deepnight":
            return self.deepnight_whitelist_dedicated
        return {}

    def get_active_dedicated_presets(self, mode: str) -> List[Dict]:
        """获取激活的专用预设列表"""
        presets = self.get_dedicated_presets(mode)
        return [p for p in presets.values() if p.get("is_active", True)]

    def create_dedicated_preset(self, mode: str, name: str, affixes: List[str],
                                required_affixes=None, blacklist_exceptions=None,
                                required_affix_groups=None, affix_tiers=None,
                                negative_tiers=None, excluded_affixes=None,
                                official_scores=None) -> str:
        """
        创建专用预设

        Returns:
            预设ID
        """
        # 检查数量限制
        presets = self.get_dedicated_presets(mode)
        if len(presets) >= 500:
            raise ValueError("专用预设数量已达上限（500个）")

        grouped_supplied = required_affix_groups is not None
        if required_affix_groups is None:
            required_affixes = list(required_affixes or [])
            required_affix_groups = [[a] for a in required_affixes]
        else:
            required_affix_groups = self._validate_required_groups(required_affix_groups)
            required_affixes = [a for group in required_affix_groups for a in group]
        allowed_affixes = set(affixes) | self._active_general_affixes(mode)
        if not set(required_affixes) <= allowed_affixes - set(excluded_affixes or []):
            raise ValueError("必须词条必须属于有效词条")
        blacklist_exceptions = list(blacklist_exceptions or []) if mode == "deepnight" else []
        excluded = list(dict.fromkeys(excluded_affixes or []))
        if not set(excluded) <= self._active_general_affixes(mode) or set(excluded) & set(affixes):
            raise ValueError("排除词条必须来自通用预设，且不能同时作为专属词条")
        # 创建预设
        preset_id = str(uuid.uuid4())
        preset_type = PRESET_TYPE_NORMAL_WHITELIST if mode == "normal" else PRESET_TYPE_DEEPNIGHT_WHITELIST

        preset = {
            "id": preset_id,
            "name": name,
            "type": preset_type,
            "affixes": list(affixes),
            "affix_tiers": self._preset_tiers(affixes, affix_tiers,
                                               self._active_general_affixes(mode)) or
                           ({} if self.screening_only else {a: "secondary" for a in affixes}),
            "excluded_affixes": excluded,
            "required_affixes": required_affixes,
            "blacklist_exceptions": blacklist_exceptions,
            "is_general": False,
            "is_active": True
        }
        if grouped_supplied:
            preset["required_affix_groups"] = required_affix_groups
        if mode == "deepnight":
            preset["negative_tiers"] = self._checked_negative_tiers(negative_tiers) or {}

        if mode == "normal":
            preset["official_scores"] = self._checked_official_scores(official_scores)
        commit_dedicated(self, mode, {**presets, preset_id: preset})
        return preset_id

    def update_dedicated_preset(self, mode: str, preset_id: str, name: str = None, affixes: List[str] = None,
                                required_affixes=None, blacklist_exceptions=None,
                                required_affix_groups=None, affix_tiers=None,
                                negative_tiers=None, excluded_affixes=None,
                                official_scores=None):
        """更新专用预设"""
        presets = self.get_dedicated_presets(mode)

        if preset_id not in presets:
            raise ValueError(f"预设不存在: {preset_id}")

        # 先验证完整改动，失败时不修改正在使用的预设。
        preset = presets[preset_id].copy()
        useful = list(affixes) if affixes is not None else preset["affixes"]
        grouped_existing = "required_affix_groups" in preset
        if required_affix_groups is not None:
            groups = self._validate_required_groups(required_affix_groups)
            required = [a for group in groups for a in group]
        elif required_affixes is not None:
            required = list(required_affixes)
            groups = [[a] for a in required]
        elif grouped_existing:
            groups = self._validate_required_groups(preset.get("required_affix_groups"))
            required = [a for group in groups for a in group]
        else:
            required = list(preset.get("required_affixes", []))
            groups = [[a] for a in required]
        excluded = list(dict.fromkeys(excluded_affixes if excluded_affixes is not None
                                       else preset.get("excluded_affixes", [])))
        allowed_affixes = (set(useful) | self._active_general_affixes(mode)) - set(excluded)
        if not set(required) <= allowed_affixes:
            raise ValueError("必须词条必须属于有效词条，且不能排除")
        if name is not None:
            preset["name"] = name
        preset["affixes"] = useful
        grades = self._preset_tiers(useful, affix_tiers, self._active_general_affixes(mode))
        preset["affix_tiers"] = (grades if grades is not None else
                                 {a: t for a, t in preset.get("affix_tiers", {}).items()
                                  if a in set(useful) | self._active_general_affixes(mode)})
        preset["required_affixes"] = required
        if required_affix_groups is not None or grouped_existing:
            preset["required_affix_groups"] = groups
        if blacklist_exceptions is not None:
            preset["blacklist_exceptions"] = list(blacklist_exceptions) if mode == "deepnight" else []
        if negative_tiers is not None and mode == "deepnight":
            preset["negative_tiers"] = self._checked_negative_tiers(negative_tiers)
        if mode == 'normal' and official_scores is not None:
            preset['official_scores'] = self._checked_official_scores(official_scores)
        if set(excluded) & set(useful) or (excluded_affixes is not None and
                                           not set(excluded) <= self._active_general_affixes(mode)):
            raise ValueError("排除词条必须来自通用预设，且不能同时作为专属词条")
        if excluded_affixes is not None:
            preset["excluded_affixes"] = excluded

        commit_dedicated(self, mode, {**presets, preset_id: preset})

    @staticmethod
    def _checked_official_scores(scores):
        if scores is None:
            return {}
        if not isinstance(scores, dict) or any(
                not str(key).isdigit() or isinstance(value, bool) or
                not isinstance(value, int) or not -999 <= value <= 999
                for key, value in scores.items()):
            raise ValueError('官方遗物分数无效')
        return {str(key): value for key, value in scores.items()}

    @staticmethod
    def _validate_required_groups(groups):
        if not isinstance(groups, list):
            raise ValueError("必须词条组格式无效")
        result = []
        for group in groups:
            if not isinstance(group, list) or not group:
                raise ValueError("必须词条组不能为空")
            if not all(isinstance(entry, str) and entry for entry in group):
                raise ValueError("必须词条组包含无效词条")
            result.append(list(dict.fromkeys(group)))
        return result

    def _active_general_affixes(self, mode: str) -> set:
        general = self.get_general_preset(mode)
        if not general or not general.get("is_active", True):
            return set()
        affixes = general.get("affixes", [])
        return set(affixes) if isinstance(affixes, list) else set()

    def delete_dedicated_preset(self, mode: str, preset_id: str):
        """删除专用预设"""
        presets = self.get_dedicated_presets(mode)

        if preset_id in presets:
            updated = presets.copy()
            del updated[preset_id]
            commit_dedicated(self, mode, updated)

    def toggle_preset_active(self, mode: str, preset_id: str):
        """切换预设激活状态"""
        presets = self.get_dedicated_presets(mode)

        if preset_id in presets:
            changed = dict(presets[preset_id], is_active=not presets[preset_id].get("is_active", True))
            commit_dedicated(self, mode, {**presets, preset_id: changed})

    def move_preset(self, mode: str, preset_id: str, direction: str):
        """
        移动预设位置

        Args:
            mode: 预设模式 ("normal" 或 "deepnight")
            preset_id: 预设ID
            direction: 移动方向 ("up" 或 "down")
        """
        presets = self.get_dedicated_presets(mode)
        preset_ids = list(presets.keys())

        if preset_id not in preset_ids:
            return

        current_index = preset_ids.index(preset_id)

        if direction == "up" and current_index > 0:
            # 交换位置
            preset_ids[current_index], preset_ids[current_index - 1] = preset_ids[current_index - 1], preset_ids[current_index]
        elif direction == "down" and current_index < len(preset_ids) - 1:
            # 交换位置
            preset_ids[current_index], preset_ids[current_index + 1] = preset_ids[current_index + 1], preset_ids[current_index]
        else:
            return

        commit_dedicated(self, mode, {pid: presets[pid] for pid in preset_ids})

    # ==================== 黑名单预设操作 ====================

    def get_blacklist_preset(self) -> Optional[Dict]:
        """获取黑名单预设"""
        return self.deepnight_blacklist

    def update_blacklist_preset(self, affixes: List[str]):
        """更新黑名单预设的词条"""
        _commit(self, deepnight_blacklist=dict(self.deepnight_blacklist, affixes=list(affixes)))
