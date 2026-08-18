"""User-scoped OpenCode and DevEco Code plugin installation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Sequence

from remeloc import __version__
from remeloc.repository import ReMeLocError

SUPPORTED_HOSTS = ("opencode", "deveco")
MANIFEST_NAME = "remeloc-install.json"
PLUGIN_API = "opencode-v1"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _package_assets() -> tuple[Path, list[Path]]:
    assets = Path(__file__).resolve().parent / "assets"
    plugin = assets / "remeloc.ts"
    commands = sorted((assets / "commands").glob("remeloc-*.md"))
    if not plugin.exists():
        raise FileNotFoundError("packaged ReMeLoc plugin asset was not found")
    if not commands:
        raise FileNotFoundError("packaged ReMeLoc slash-command assets were not found")
    return plugin, commands


def host_config_dir(host: str) -> Path:
    if host not in SUPPORTED_HOSTS:
        raise ReMeLocError(f"unsupported plugin host: {host}")
    override = os.environ.get(
        "OPENCODE_CONFIG_DIR" if host == "opencode" else "DEVECO_CONFIG_DIR"
    )
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return (base / host).resolve()


def normalize_hosts(hosts: Sequence[str]) -> list[str]:
    requested = list(hosts) or ["both"]
    if "both" in requested:
        return list(SUPPORTED_HOSTS)
    unknown = set(requested) - set(SUPPORTED_HOSTS)
    if unknown:
        raise ReMeLocError("unsupported plugin hosts: " + ", ".join(sorted(unknown)))
    return list(dict.fromkeys(requested))


def _host_major_version(host: str) -> int | None:
    executable = shutil.which(host)
    if not executable:
        return None
    result = subprocess.run(
        [executable, "--version"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    text = f"{result.stdout}\n{result.stderr}"
    match = re.search(r"(?<!\d)(\d+)\.\d+", text)
    return int(match.group(1)) if match else None


def _load_manifest(root: Path) -> Dict[str, Any]:
    path = root / MANIFEST_NAME
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ReMeLocError(f"invalid ReMeLoc install manifest {path}: {error}") from error
    return payload if isinstance(payload, dict) else {}


def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    shutil.copyfile(source, temporary)
    temporary.replace(destination)


def _write_manifest(root: Path, payload: Dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / MANIFEST_NAME
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _asset_targets(root: Path) -> Iterable[tuple[Path, Path]]:
    plugin, commands = _package_assets()
    yield plugin, root / "plugins" / "remeloc.ts"
    for command in commands:
        yield command, root / "commands" / command.name


def _owned_relative_paths(root: Path) -> set[str]:
    return {destination.relative_to(root).as_posix() for _, destination in _asset_targets(root)}


def install_global_plugin(
    hosts: Sequence[str], *, force: bool = False
) -> Dict[str, Any]:
    installed: Dict[str, Any] = {}
    for host in normalize_hosts(hosts):
        major = _host_major_version(host)
        if host == "opencode" and major is not None and major >= 2:
            raise ReMeLocError(
                "OpenCode V2 uses an incompatible plugin API; this package targets "
                "the tested OpenCode 1.x/DevEco plugin API"
            )
        root = host_config_dir(host)
        previous = _load_manifest(root)
        owned = {
            str(item.get("path")): str(item.get("sha256"))
            for item in previous.get("files", [])
            if isinstance(item, dict)
        }
        files = []
        changed = []
        for source, destination in _asset_targets(root):
            relative = destination.relative_to(root).as_posix()
            source_hash = _sha256(source)
            if destination.exists():
                destination_hash = _sha256(destination)
                known_hash = owned.get(relative)
                if destination_hash != source_hash and known_hash != destination_hash and not force:
                    raise ReMeLocError(
                        f"refusing to overwrite unmanaged global file {destination}; "
                        "move it or rerun with --force"
                    )
                if destination_hash == source_hash:
                    files.append({"path": relative, "sha256": source_hash})
                    continue
            _atomic_copy(source, destination)
            changed.append(str(destination))
            files.append({"path": relative, "sha256": source_hash})
        unchanged_install = (
            not changed
            and previous.get("package_version") == __version__
            and previous.get("plugin_api") == PLUGIN_API
            and previous.get("files") == files
        )
        manifest = {
            "schema_version": 1,
            "package_version": __version__,
            "plugin_api": PLUGIN_API,
            "host": host,
            "installed_at": (
                previous.get("installed_at") if unchanged_install else _now()
            ),
            "files": files,
        }
        _write_manifest(root, manifest)
        installed[host] = {
            "config_dir": str(root),
            "manifest": str(root / MANIFEST_NAME),
            "changed": changed,
            "files": [str(root / item["path"]) for item in files],
            "host_version_major": major,
            "restart_required": bool(changed),
        }
    return {"ok": True, "scope": "global", "installed": installed}


def global_plugin_status(hosts: Sequence[str]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for host in normalize_hosts(hosts):
        root = host_config_dir(host)
        manifest = _load_manifest(root)
        allowed = _owned_relative_paths(root)
        files = []
        for item in manifest.get("files", []):
            relative = str(item.get("path", ""))
            owned = relative in allowed
            path = root / relative
            actual = _sha256(path) if owned and path.is_file() else ""
            files.append(
                {
                    "path": str(path),
                    "exists": bool(owned and path.is_file()),
                    "checksum_ok": bool(actual and actual == item.get("sha256")),
                    "owned_path": owned,
                }
            )
        result[host] = {
            "config_dir": str(root),
            "installed": bool(manifest),
            "package_version": manifest.get("package_version"),
            "plugin_api": manifest.get("plugin_api"),
            "files": files,
        }
    return {"ok": True, "scope": "global", "hosts": result}


def uninstall_global_plugin(
    hosts: Sequence[str], *, force: bool = False
) -> Dict[str, Any]:
    removed: Dict[str, Any] = {}
    for host in normalize_hosts(hosts):
        root = host_config_dir(host)
        manifest = _load_manifest(root)
        allowed = _owned_relative_paths(root)
        deleted: list[str] = []
        preserved: list[str] = []
        for item in manifest.get("files", []):
            relative = str(item.get("path", ""))
            path = root / relative
            if relative not in allowed:
                preserved.append(f"unowned manifest entry: {relative}")
                continue
            if not path.is_file():
                continue
            checksum_ok = _sha256(path) == item.get("sha256")
            if checksum_ok or force:
                path.unlink()
                deleted.append(str(path))
            else:
                preserved.append(str(path))
        manifest_path = root / MANIFEST_NAME
        if not preserved and manifest_path.exists():
            manifest_path.unlink()
        removed[host] = {"deleted": deleted, "preserved_modified": preserved}
    return {"ok": True, "scope": "global", "removed": removed}
