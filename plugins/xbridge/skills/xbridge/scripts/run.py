"""从当前插件加载 XBridge，保留用户的工作目录。"""

import sys
from pathlib import Path


def run() -> int:
    # 宿主直接调用系统 Python，插件启动时没有 pip 检查 requires-python。
    if sys.version_info < (3, 11):  # noqa: UP036
        sys.exit("XBridge 需要 Python 3.11 或更高版本。请用符合要求的解释器运行此脚本。")
    src = Path(__file__).resolve().parents[3] / "src"
    if not (src / "xbridge" / "__init__.py").is_file():
        sys.exit("找不到 XBridge 运行代码。请加载完整的插件目录，并保留其中的 src/ 和 skills/。")
    sys.path.insert(0, str(src))
    from xbridge.cli import main

    return main()


if __name__ == "__main__":
    sys.exit(run())
