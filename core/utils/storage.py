"""同目录暂存；写入或同步失败时保留原文件。"""
import json
import os
import tempfile


def write_json(path, data):
    try:
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2).encode('utf-8')
    except (TypeError, ValueError) as exc:
        raise OSError(f"无法保存 {path}：{exc}") from exc
    write_atomic(path, payload)


def write_atomic(path, payload, *, overwrite=True):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=directory, prefix='.nr-',
                                         suffix='.tmp', delete=False) as handle:
            temp = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if overwrite:
            os.replace(temp, path)
            temp = None
        else:
            try:
                os.link(temp, path)
            except FileExistsError:
                pass  # 只创建，不替换并发创建的预设。
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)
