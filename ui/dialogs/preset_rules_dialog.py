"""自动筛选的分组要求，独立于上游的等级编辑器。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QDialogButtonBox)
from qfluentwidgets import PushButton
from core.affix_catalog import AffixCatalog, normalize_name


class PresetRulesDialog(QDialog):
    def __init__(self, selected, inherited, groups, negatives, exceptions, parent=None):
        super().__init__(parent)
        self.setWindowTitle("必须词条组与黑名单例外")
        self.resize(735, 580)
        self.available = set(selected) | set(inherited)
        self.affix_catalog = AffixCatalog()
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("商店和仓库自动筛选时，组内任选一条，不同组必须同时满足。"))
        layout.addWidget(QLabel("从已选词条和启用的通用词条中勾选，再点击新增或更新。"))
        self.required_list = QListWidget()
        self.required_groups_list = QListWidget()
        self.group_warning_label = QLabel()
        self.group_warning_label.setWordWrap(True)
        self.group_warning_label.setStyleSheet('color: #b06a00;')
        self._populate(self.required_list, list(selected) + list(inherited), [])
        for group in groups:
            item = QListWidgetItem(" 或 ".join(group))
            item.setData(Qt.UserRole, list(group))
            self.required_groups_list.addItem(item)
        self.required_groups_list.currentRowChanged.connect(self._load_group_selection)
        layout.addWidget(self.required_list, 2)
        layout.addWidget(self.required_groups_list, 1)
        layout.addWidget(self.group_warning_label)
        row = QHBoxLayout()
        for label, callback in (("新增组", self._add_required_group), ("更新选中组", self._update_required_group),
                                ("加入已验证同族候选", self._add_family_alternatives),
                                ("删除选中组", self._remove_required_group)):
            button = PushButton(label)
            button.clicked.connect(callback)
            row.addWidget(button)
        layout.addLayout(row)
        self.exceptions_list = QListWidget(self)
        if negatives or exceptions:
            layout.addWidget(QLabel("深夜黑名单例外：只容忍、不计有效数量，只作用于此预设。"))
            self._populate(self.exceptions_list, list(negatives) + list(exceptions), exceptions)
            layout.addWidget(self.exceptions_list, 1)
        else:
            self.exceptions_list.hide()
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._update_group_warnings()

    @staticmethod
    def _populate(widget, options, checked):
        for name in dict.fromkeys(options):
            item = QListWidgetItem(name)
            item.setCheckState(Qt.Checked if name in checked else Qt.Unchecked)
            widget.addItem(item)

    def accept(self):
        if self._validate_required_groups():
            super().accept()

    def rules(self):
        return self._current_required_groups(), self._checked_items(self.exceptions_list)

    @staticmethod
    def _checked_items(widget):
        if widget is None:
            return []
        return [widget.item(i).text() for i in range(widget.count())
                if widget.item(i).checkState() == Qt.Checked]

    def _current_required_groups(self):
        return [self.required_groups_list.item(i).data(Qt.UserRole)
                for i in range(self.required_groups_list.count())]

    def _add_required_group(self):
        selected = self._checked_items(self.required_list)
        if not selected:
            return
        item = QListWidgetItem(" 或 ".join(selected))
        item.setData(Qt.UserRole, list(selected))
        self.required_groups_list.addItem(item)
        for i in range(self.required_list.count()):
            self.required_list.item(i).setCheckState(Qt.Unchecked)
        self._update_group_warnings()

    def _load_group_selection(self, row):
        groups = self._current_required_groups()
        group = groups[row] if 0 <= row < len(groups) else []
        selected = {a for a in group if isinstance(a, str)} if isinstance(group, list) else set()
        for i in range(self.required_list.count()):
            item = self.required_list.item(i)
            item.setCheckState(Qt.Checked if item.text() in selected else Qt.Unchecked)

    def _update_required_group(self):
        row = self.required_groups_list.currentRow()
        if row < 0:
            return
        selected = self._checked_items(self.required_list)
        if not selected:
            return
        item = self.required_groups_list.item(row)
        item.setData(Qt.UserRole, list(selected))
        item.setText(" 或 ".join(selected))
        self._update_group_warnings()

    def _remove_required_group(self):
        row = self.required_groups_list.currentRow()
        if row >= 0:
            self.required_groups_list.takeItem(row)
            self._update_group_warnings()

    def _add_family_alternatives(self):
        row = self.required_groups_list.currentRow()
        if row < 0:
            return
        group = self._current_required_groups()[row]
        if not isinstance(group, list):
            return
        selected = self.available
        normalized_selected = {normalize_name(name): name for name in selected}
        alternatives = {
            normalized_selected[normalize_name(name)]
            for entry in group
            for name in self.affix_catalog.alternatives(normalize_name(entry))
            if normalize_name(name) in normalized_selected
        }
        additions = sorted(alternatives - set(group))
        if additions:
            group.extend(additions)
            item = self.required_groups_list.item(row)
            item.setData(Qt.UserRole, group)
            item.setText(" 或 ".join(group))
            self._load_group_selection(row)
            self._update_group_warnings()

    def _update_group_warnings(self):
        if self.required_groups_list is None:
            return
        groups = self._current_required_groups()
        if any(not isinstance(g, list) or not g or
               any(not isinstance(a, str) or not a.strip() for a in g) for g in groups):
            self._show_group_error("必须词条组格式无效，请修正或删除无效组。")
            return
        warnings = self.affix_catalog.compatibility_warnings(groups)
        if warnings:
            text = "提示：组间可能存在兼容性冲突：" + "、".join(
                f"组{left}与组{right}" for left, right in warnings
            )
            self.group_warning_label.setText(text)
            self.group_warning_label.setVisible(True)
        else:
            self.group_warning_label.clear()
            self.group_warning_label.setVisible(False)

    def _validate_required_groups(self):
        selected = self.available
        for group in self._current_required_groups():
            if not isinstance(group, list) or not group:
                self._show_group_error("必须词条组格式无效：每组至少需要一个词条。")
                return False
            if any(not isinstance(member, str) or not member.strip()
                   for member in group):
                self._show_group_error("必须词条组格式无效：词条不能为空。")
                return False
            if any(member not in selected for member in group):
                self._show_group_error("必须词条组包含未选择的词条，请修正或删除该组。")
                return False
        self._show_group_error("")
        return True

    def _show_group_error(self, text):
        self.group_warning_label.setText(text)
        self.group_warning_label.setVisible(bool(text))
