"""把 ``vendor/interactioncore`` 与 ``vendor/multimodal-state-manager`` 以源码目录方式放进 ``sys.path``。

不要求 ``pip install -e``。这段引导只做路径，不导入任何 vendor 模块 ——
否则每个 import 配置的脚本都会连带拉起整个 IC 运行时（policy / runtime /
numpy…），配置模块就不再是叶子了。

⚠️ 环境里若还装着旧的 editable ``interaction``，它的 ``__editable__``
finder 位于 ``sys.meta_path``，**先于** ``sys.path`` 生效 —— 这里插路径也
盖不过，必须先 ``pip uninstall interaction``。run_orch_*.sh 已在启动时检查。
"""
from __future__ import annotations

import sys
from pathlib import Path

_VENDOR_ROOT = Path(__file__).resolve().parents[1] / "vendor"
VENDOR = _VENDOR_ROOT / "interactioncore"
STATE_MANAGER_VENDOR = _VENDOR_ROOT / "multimodal-state-manager"
VENDORS = (VENDOR, STATE_MANAGER_VENDOR)


def ensure_vendor_on_path() -> None:
    for path in reversed(VENDORS):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))
