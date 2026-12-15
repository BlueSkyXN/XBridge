"""从明确列出的文件构建单插件和双宿主插件市场。"""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE = "xbridge-marketplace"
PLUGIN_PATH = "plugins/xbridge"
FILES = (
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    "skills/xbridge/SKILL.md",
    "skills/xbridge/scripts/run.py",
    "docs/contract.md",
    "docs/design.md",
    "README.md",
    "LICENSE",
    "src/xbridge/__init__.py",
    "src/xbridge/__main__.py",
    "src/xbridge/cli.py",
    "src/xbridge/client.py",
    "src/xbridge/config.py",
    "src/xbridge/controls.py",
    "src/xbridge/doctor.py",
    "src/xbridge/errors.py",
    "src/xbridge/faults.py",
    "src/xbridge/rpc.py",
    "src/xbridge/service.py",
    "src/xbridge/store.py",
    "src/xbridge/util.py",
    "src/xbridge/views.py",
    "src/xbridge/adapters/__init__.py",
    "src/xbridge/adapters/acp.py",
    "src/xbridge/adapters/base.py",
    "src/xbridge/adapters/codex.py",
    "src/xbridge/adapters/desktop.py",
    "src/xbridge/adapters/queue_protocol.py",
)


def catalogs(files: dict[str, bytes]) -> dict[str, bytes]:
    claude = json.loads(files[".claude-plugin/plugin.json"])
    codex = json.loads(files[".codex-plugin/plugin.json"])
    if claude["name"] != "xbridge" or any(
        claude[k] != codex[k] for k in ("name", "version", "author", "description")
    ):
        raise ValueError("请核对两个插件清单的名称、版本、作者和说明。")
    path = "./" + PLUGIN_PATH
    catalogs = {
        ".claude-plugin/marketplace.json": {
            "name": MARKETPLACE,
            "owner": claude["author"],
            "description": claude["description"],
            "plugins": [
                {
                    "name": claude["name"],
                    "source": path,
                    "description": claude["description"],
                    "version": claude["version"],
                    "category": "productivity",
                }
            ],
        },
        ".agents/plugins/marketplace.json": {
            "name": MARKETPLACE,
            "interface": {"displayName": "XBridge"},
            "plugins": [
                {
                    "name": codex["name"],
                    "source": {"source": "local", "path": path},
                    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                    "category": codex["interface"]["category"],
                }
            ],
        },
    }
    return {key: (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode() for key, data in catalogs.items()}


def write_zip(path: Path, files: dict[str, bytes]) -> None:
    with ZipFile(path, "w") as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(name)
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED)
    print(path)


def build(out: Path, *, sync_marketplace: bool = False) -> None:
    files = {}
    for name in FILES:
        source = ROOT / name
        if source.resolve() != source:
            raise ValueError(f"插件文件必须是仓库内的普通文件：{name}")
        files[name] = source.read_bytes()
    market = catalogs(files)
    market.update({f"{PLUGIN_PATH}/{name}": data for name, data in files.items()})
    if sync_marketplace:
        for name, data in market.items():
            target = ROOT / name
            if target.resolve() != target:
                raise ValueError(f"插件市场目标路径包含符号链接：{name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or target.read_bytes() != data:
                target.write_bytes(data)
    out.mkdir(parents=True, exist_ok=True)
    write_zip(out / "xbridge.zip", files)
    write_zip(out / f"{MARKETPLACE}.zip", {f"{MARKETPLACE}/{name}": data for name, data in market.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--sync-marketplace", action="store_true", help="同步仓库内的两个市场清单和 plugins/xbridge")
    args = parser.parse_args()
    build(args.out_dir, sync_marketplace=args.sync_marketplace)
