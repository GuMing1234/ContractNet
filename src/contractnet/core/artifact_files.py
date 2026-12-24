"""任务输入文件与 CLI 成果物导出共用的类型映射。"""

import json
import re

from contractnet.core.types import Artifact
from contractnet.tools.sandbox import ToolSandbox

ARTIFACT_EXTENSIONS = {'code': '.py', 'data': '.json', 'report': '.md', 'text': '.txt'}


def materialize_inputs(sandbox: ToolSandbox, inputs: list[Artifact]) -> None:
    """在中标者的任务沙箱内提供输入，保护 Store 中的原件。"""
    materialize = getattr(sandbox, 'materialize_inputs', None)
    if materialize is not None:
        materialize([art.model_copy(deep=True) for art in inputs])
        return

    # 兼容 W5 沙箱，仍由沙箱检查路径、符号链接和单文件限额。
    files = {}
    entries = []
    reserved = {'inputs/manifest.json'}
    for art in inputs:
        if not re.fullmatch(r'[\w-]+', art.artifact_id):
            raise ValueError(f'非法输入成果物 ID：{art.artifact_id!r}')
        suffix = ARTIFACT_EXTENSIONS.get(art.artifact_type, '.txt')
        path = f'inputs/{art.artifact_id}{suffix}'
        if path.casefold() in reserved:
            raise ValueError(f'输入文件重名：{path}')
        reserved.add(path.casefold())
        files[path] = art.content
        entries.append({
            'artifact_id': art.artifact_id,
            'task_id': art.task_id,
            'artifact_type': art.artifact_type,
            'path': path,
        })

    files['inputs/manifest.json'] = json.dumps({'artifacts': entries}, ensure_ascii=False)
    for path, content in files.items():
        result = sandbox.execute('file_write', {'path': path, 'content': content})
        if not result.success:
            raise ValueError(f'写入 {path} 失败：{result.content}')
