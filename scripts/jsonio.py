"""JSONの読み書きの共通関数。

- 読み: ファイルが無ければ既定値。ファイルがあるのにJSONとして読めなければ、既定値で続けずに例外で止める
  (基準ファイルが壊れたまま歯止めが無効になる・商品ページが黙って消える、を防ぐ)。
- 書き: 同じディレクトリの一時ファイルに書いてから os.replace で置き換える(途中で失敗しても元のファイルが残る)。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class BrokenJsonError(RuntimeError):
    """既存のJSONファイルが壊れていて読めない。"""


def load_json(path: Path, default):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise BrokenJsonError(f"JSONが壊れています: {path} ({e})") from e


def write_text_atomic(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def save_json(path: Path, obj, **kw) -> None:
    kw.setdefault("ensure_ascii", False)
    kw.setdefault("indent", 1)
    write_text_atomic(path, json.dumps(obj, **kw))
