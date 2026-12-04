import asyncio
import glob
import json
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import decky
    LOGGER = decky.logger
    SETTINGS_DIR = decky.DECKY_PLUGIN_SETTINGS_DIR
except ImportError:
    import logging
    LOGGER = logging.getLogger("winbox")
    SETTINGS_DIR = os.path.expanduser("~/.config/winbox-decky")

HOME = os.path.expanduser("~")
STEAM_DIR = os.path.join(HOME, ".steam", "steam")
DEFAULT_SETTINGS = {
    "scanDirs": [
        os.path.join(HOME, "Downloads"),
        os.path.join(HOME, "Downloads", "FreedeckCoffee"),
    ],
    "installDir": os.path.join(HOME, "Games", "WinBox"),
    "defaultProton": "proton_experimental",
}

ARCHIVE_EXTS = (".zip", ".7z", ".rar")
SPLIT_FIRST_RE = re.compile(r"^(.+?)(?:\.(zip|7z|rar))?\.001$", re.IGNORECASE)
SPLIT_PART_RE = re.compile(r"^(.+?)(?:\.(zip|7z|rar))?\.(\d{3})$", re.IGNORECASE)

LOW_PRIORITY_EXE_KEYWORDS = (
    "unins",
    "crashreport",
    "crashhandler",
    "unitycrashhandler",
    "ue4prereq",
    "ueprereq",
    "vc_redist",
    "vcredist",
    "dxsetup",
    "dotnet",
    "easyanticheat",
    "battleye",
    "redist",
)
INSTALLER_EXE_KEYWORDS = ("setup", "install")


def _find_7z_binary() -> Optional[str]:
    candidates = [
        os.path.join(HOME, "homebrew", "plugins", "freedeck-coffee", "bin", "7zz"),
        shutil.which("7zz"),
        shutil.which("7z"),
        "/usr/bin/7z",
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def _clean_game_name(filename: str) -> str:
    name = filename
    m = SPLIT_FIRST_RE.match(name)
    if m:
        name = m.group(1)
    else:
        for ext in ARCHIVE_EXTS:
            if name.lower().endswith(ext):
                name = name[: -len(ext)]
                break
    return name.strip(" ._-") or "Game"


def _score_exe(rel_path: str) -> tuple:
    lower_name = os.path.basename(rel_path).lower()
    depth = rel_path.count(os.sep)
    is_low = any(k in lower_name for k in LOW_PRIORITY_EXE_KEYWORDS)
    is_installer = any(k in lower_name for k in INSTALLER_EXE_KEYWORDS)
    return (
        1 if is_low else 0,
        1 if is_installer else 0,
        depth,
        len(lower_name),
        lower_name,
    )


def _find_exes(game_dir: str) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    if not os.path.isdir(game_dir):
        return results
    for root, dirs, files in os.walk(game_dir, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for f in files:
            if f.lower().endswith(".exe"):
                full = os.path.join(root, f)
                rel = os.path.relpath(full, game_dir)
                lower = f.lower()
                results.append(
                    {
                        "name": f,
                        "relPath": rel,
                        "fullPath": full,
                        "startDir": os.path.dirname(full),
                        "isInstaller": any(k in lower for k in INSTALLER_EXE_KEYWORDS),
                        "isUtility": any(k in lower for k in LOW_PRIORITY_EXE_KEYWORDS),
                    }
                )
    results.sort(key=lambda item: _score_exe(item["relPath"]))
    return results


def _proton_tool_id_from_dir(folder_name: str, is_custom: bool) -> str:
    if is_custom:
        return folder_name
    low = folder_name.lower()
    if "experimental" in low:
        return "proton_experimental"
    if "hotfix" in low:
        return "proton_hotfix"
    m = re.search(r"proton\s+(\d+)", low)
    if m:
        return f"proton_{m.group(1)}"
    return folder_name


def _read_steam_shortcuts() -> List[Dict[str, Any]]:
    """Parse Steam binary shortcuts.vdf files and return [{appId, appName, exe, startDir}]."""
    results: List[Dict[str, Any]] = []
    pattern = os.path.join(STEAM_DIR, "userdata", "*", "config", "shortcuts.vdf")
    for vdf_path in glob.glob(pattern):
        try:
            data = open(vdf_path, "rb").read()
        except OSError:
            continue
        pos = 0
        n = len(data)
        # Walk binary VDF: top-level \x00shortcuts\x00 then numbered objects \x00<idx>\x00 ... \x08
        idx = data.lower().find(b"\x00shortcuts\x00")
        if idx == -1:
            continue
        pos = idx + len(b"\x00shortcuts\x00")
        while pos < n:
            t = data[pos]
            pos += 1
            if t == 0x08:
                break
            if t != 0x00:
                break
            # Entry key (e.g. "0\x00")
            end_k = data.find(b"\x00", pos)
            if end_k == -1:
                break
            pos = end_k + 1
            entry: Dict[str, Any] = {"appId": 0, "appName": "", "exe": "", "startDir": ""}
            depth = 1
            while pos < n and depth > 0:
                ft = data[pos]
                pos += 1
                if ft == 0x08:
                    depth -= 1
                    continue
                ek = data.find(b"\x00", pos)
                if ek == -1:
                    break
                key = data[pos:ek].decode("utf-8", errors="ignore").lower()
                pos = ek + 1
                if ft == 0x00:
                    depth += 1
                elif ft == 0x01:
                    ev = data.find(b"\x00", pos)
                    if ev == -1:
                        break
                    val = data[pos:ev].decode("utf-8", errors="ignore")
                    pos = ev + 1
                    if depth == 1:
                        if key == "appname":
                            entry["appName"] = val
                        elif key == "exe":
                            entry["exe"] = val.strip().strip('"')
                        elif key == "startdir":
                            entry["startDir"] = val.strip().strip('"')
                elif ft == 0x02:
                    if pos + 4 > n:
                        break
                    val_int = struct.unpack("<I", data[pos : pos + 4])[0]
                    pos += 4
                    if depth == 1 and key == "appid":
                        entry["appId"] = val_int
                else:
                    break
            if entry["exe"] or entry["appId"]:
                results.append(entry)
    return results


def _normalize_path(p: str) -> str:
    return os.path.normpath(p.strip().strip('"')) if p else ""


def _find_proton_dir(tool_id: str) -> Optional[str]:
    for base, is_custom in [
        (os.path.join(STEAM_DIR, "compatibilitytools.d"), True),
        (os.path.join(STEAM_DIR, "steamapps", "common"), False),
    ]:
        if not os.path.isdir(base):
            continue
        for entry in os.listdir(base):
            full = os.path.join(base, entry)
            if not os.path.isdir(full):
                continue
            if not is_custom and not entry.startswith("Proton"):
                continue
            if _proton_tool_id_from_dir(entry, is_custom) == tool_id or entry == tool_id:
                if os.path.isfile(os.path.join(full, "proton")):
                    return full
    return None


class Plugin:
    def __init__(self) -> None:
        self._extract_task: Optional[asyncio.Task] = None
        self._extract_state: Dict[str, Any] = {
            "status": "idle",
            "archivePath": "",
            "gameName": "",
            "targetDir": "",
            "progress": 0,
            "message": "",
            "exes": [],
        }

    async def _main(self) -> None:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        settings = self._load_settings()
        os.makedirs(settings["installDir"], exist_ok=True)
        LOGGER.info("WinBox plugin started")

    async def _unload(self) -> None:
        if self._extract_task and not self._extract_task.done():
            self._extract_task.cancel()
        LOGGER.info("WinBox plugin unloaded")

    def _settings_path(self) -> str:
        return os.path.join(SETTINGS_DIR, "settings.json")

    def _load_settings(self) -> Dict[str, Any]:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        path = self._settings_path()
        data = dict(DEFAULT_SETTINGS)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data.update(loaded)
            except Exception as e:
                LOGGER.warning(f"Failed to read settings: {e}")
        return data

    async def get_settings(self) -> Dict[str, Any]:
        return self._load_settings()

    async def save_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        current = self._load_settings()
        if isinstance(settings, dict):
            current.update(settings)
        os.makedirs(current["installDir"], exist_ok=True)
        with open(self._settings_path(), "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
        return current

    async def scan_archives(self, folder: Optional[str] = None) -> List[Dict[str, Any]]:
        settings = self._load_settings()
        dirs = [folder] if folder else settings.get("scanDirs", [])
        items: List[Dict[str, Any]] = []
        seen_paths = set()

        for d in dirs:
            if not d or not os.path.isdir(d):
                continue
            try:
                entries = sorted(os.listdir(d))
            except OSError:
                continue

            split_groups: Dict[str, List[tuple]] = {}
            for name in entries:
                full = os.path.join(d, name)
                if not os.path.isfile(full):
                    continue
                m = SPLIT_PART_RE.match(name)
                if m:
                    base = m.group(1) + (f".{m.group(2)}" if m.group(2) else "")
                    part_num = int(m.group(3))
                    split_groups.setdefault(base.lower(), []).append((part_num, name, full))

            for _, parts in split_groups.items():
                parts.sort(key=lambda x: x[0])
                first_num, first_name, first_full = parts[0]
                if first_num != 1:
                    continue
                if first_full in seen_paths:
                    continue
                seen_paths.add(first_full)
                total_size = sum(os.path.getsize(p[2]) for p in parts)
                items.append(
                    {
                        "name": first_name,
                        "gameName": _clean_game_name(first_name),
                        "path": first_full,
                        "dir": d,
                        "isSplit": True,
                        "partsCount": len(parts),
                        "sizeBytes": total_size,
                    }
                )

            for name in entries:
                full = os.path.join(d, name)
                if not os.path.isfile(full) or full in seen_paths:
                    continue
                if name.lower().endswith(ARCHIVE_EXTS):
                    seen_paths.add(full)
                    items.append(
                        {
                            "name": name,
                            "gameName": _clean_game_name(name),
                            "path": full,
                            "dir": d,
                            "isSplit": False,
                            "partsCount": 1,
                            "sizeBytes": os.path.getsize(full),
                        }
                    )

        return items

    async def start_extract(
        self, archive_path: str, game_name: Optional[str] = None, password: str = ""
    ) -> Dict[str, Any]:
        if self._extract_task and not self._extract_task.done():
            return {"ok": False, "error": "已有解压任务正在进行中"}

        if not os.path.isfile(archive_path):
            return {"ok": False, "error": f"文件不存在: {archive_path}"}

        seven_z = _find_7z_binary()
        if not seven_z:
            return {"ok": False, "error": "未找到 7z / 7zz 解压工具"}

        settings = self._load_settings()
        clean_name = (game_name or _clean_game_name(os.path.basename(archive_path))).strip()
        target_dir = os.path.join(settings["installDir"], clean_name)
        os.makedirs(target_dir, exist_ok=True)

        self._extract_state = {
            "status": "running",
            "archivePath": archive_path,
            "gameName": clean_name,
            "targetDir": target_dir,
            "progress": 5,
            "message": "正在启动解压...",
            "exes": [],
        }

        self._extract_task = asyncio.create_task(
            self._run_extract(seven_z, archive_path, target_dir, clean_name, password or "")
        )
        return {"ok": True, "targetDir": target_dir, "gameName": clean_name}

    async def _run_extract(
        self, seven_z: str, archive_path: str, target_dir: str, game_name: str, password: str = ""
    ) -> None:
        try:
            cmd = [seven_z, "x", archive_path, f"-o{target_dir}", f"-p{password}", "-y", "-bsp1"]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            assert proc.stdout is not None
            buf = b""
            full_tail = ""
            while True:
                chunk = await proc.stdout.read(256)
                if not chunk:
                    break
                buf += chunk
                text = buf.decode("utf-8", errors="ignore")
                full_tail = (full_tail + chunk.decode("utf-8", errors="ignore"))[-4096:]
                matches = re.findall(r"(\d{1,3})%", text)
                if matches:
                    pct = min(99, max(5, int(matches[-1])))
                    self._extract_state["progress"] = pct
                    self._extract_state["message"] = f"正在解压... {pct}%"
                if len(buf) > 4096:
                    buf = buf[-1024:]

            rc = await proc.wait()
            if rc != 0:
                if "Wrong password" in full_tail or "Cannot open encrypted archive" in full_tail:
                    self._extract_state["status"] = "error"
                    self._extract_state["message"] = "需要解压密码或密码错误"
                else:
                    self._extract_state["status"] = "error"
                    self._extract_state["message"] = f"解压失败 (退出码 {rc})"
                return

            exes = _find_exes(target_dir)
            meta_path = os.path.join(target_dir, ".winbox.json")
            if not os.path.isfile(meta_path):
                default_exe = exes[0]["fullPath"] if exes else ""
                default_start = exes[0]["startDir"] if exes else target_dir
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "name": game_name,
                            "exe": default_exe,
                            "startDir": default_start,
                            "appId": 0,
                            "protonTool": self._load_settings().get("defaultProton", "proton_experimental"),
                            "launchOptions": "",
                        },
                        f,
                        ensure_ascii=False,
                        indent=2,
                    )

            self._extract_state["status"] = "done"
            self._extract_state["progress"] = 100
            self._extract_state["exes"] = exes
            self._extract_state["message"] = f"解压完成，发现 {len(exes)} 个可执行文件"
        except asyncio.CancelledError:
            self._extract_state["status"] = "error"
            self._extract_state["message"] = "解压已取消"
        except Exception as e:
            self._extract_state["status"] = "error"
            self._extract_state["message"] = f"解压出错: {e}"

    async def get_extract_status(self) -> Dict[str, Any]:
        return dict(self._extract_state)

    async def find_existing_shortcuts(
        self, exe_path: str = "", game_dir: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        shortcuts = _read_steam_shortcuts()
        norm_exe = _normalize_path(exe_path)
        norm_dir = _normalize_path(game_dir) if game_dir else ""
        matched: List[Dict[str, Any]] = []
        for s in shortcuts:
            s_exe = _normalize_path(s.get("exe", ""))
            if not s_exe:
                continue
            if norm_exe and s_exe == norm_exe:
                matched.append(s)
            elif norm_dir and (s_exe == norm_dir or s_exe.startswith(norm_dir + os.sep)):
                matched.append(s)
        return matched

    async def list_games(self) -> List[Dict[str, Any]]:
        settings = self._load_settings()
        install_dir = settings["installDir"]
        games: List[Dict[str, Any]] = []
        if not os.path.isdir(install_dir):
            return games

        all_shortcuts = _read_steam_shortcuts()

        for entry in sorted(os.listdir(install_dir)):
            full_dir = os.path.join(install_dir, entry)
            if not os.path.isdir(full_dir) or os.path.islink(full_dir):
                continue
            exes = _find_exes(full_dir)
            meta_path = os.path.join(full_dir, ".winbox.json")
            meta: Dict[str, Any] = {
                "name": entry,
                "exe": exes[0]["fullPath"] if exes else "",
                "startDir": exes[0]["startDir"] if exes else full_dir,
                "appId": 0,
                "protonTool": settings.get("defaultProton", "proton_experimental"),
                "launchOptions": "",
            }
            if os.path.isfile(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        meta.update(loaded)
                except Exception:
                    pass

            norm_dir = _normalize_path(full_dir)
            matched_shortcuts = [
                s
                for s in all_shortcuts
                if _normalize_path(s.get("exe", "")).startswith(norm_dir + os.sep)
            ]
            if matched_shortcuts:
                meta["appId"] = matched_shortcuts[0]["appId"]
            elif meta.get("appId"):
                # Verify saved appId still exists in shortcuts.vdf
                if not any(s.get("appId") == meta["appId"] for s in all_shortcuts):
                    meta["appId"] = 0

            games.append(
                {
                    "gameDir": full_dir,
                    "folderName": entry,
                    "meta": meta,
                    "exes": exes,
                    "steamShortcuts": matched_shortcuts,
                    "duplicateCount": len(matched_shortcuts),
                }
            )
        return games

    async def save_game_meta(self, game_dir: str, meta: Dict[str, Any]) -> Dict[str, Any]:
        meta_path = os.path.join(game_dir, ".winbox.json")
        current: Dict[str, Any] = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    current = json.load(f)
            except Exception:
                current = {}
        current.update(meta)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
        return {"ok": True, "meta": current}

    async def list_protons(self) -> List[Dict[str, str]]:
        protons: List[Dict[str, str]] = []
        seen = set()

        custom_dir = os.path.join(STEAM_DIR, "compatibilitytools.d")
        if os.path.isdir(custom_dir):
            for entry in sorted(os.listdir(custom_dir)):
                full = os.path.join(custom_dir, entry)
                if os.path.isdir(full) and os.path.isfile(os.path.join(full, "proton")):
                    tid = _proton_tool_id_from_dir(entry, True)
                    if tid not in seen:
                        seen.add(tid)
                        protons.append({"id": tid, "label": f"{entry} (自定义)"})

        common_dir = os.path.join(STEAM_DIR, "steamapps", "common")
        if os.path.isdir(common_dir):
            for entry in sorted(os.listdir(common_dir)):
                if not entry.startswith("Proton"):
                    continue
                full = os.path.join(common_dir, entry)
                if os.path.isdir(full) and os.path.isfile(os.path.join(full, "proton")):
                    tid = _proton_tool_id_from_dir(entry, False)
                    if tid not in seen:
                        seen.add(tid)
                        protons.append({"id": tid, "label": entry})

        return protons

    async def run_in_prefix(
        self, app_id: int, exe_path: str, proton_tool: str = "proton_experimental"
    ) -> Dict[str, Any]:
        if not app_id or int(app_id) <= 0:
            return {"ok": False, "error": "无效的 Steam AppID，请先添加到 Steam"}
        if not os.path.isfile(exe_path):
            return {"ok": False, "error": f"找不到可执行文件: {exe_path}"}

        proton_dir = _find_proton_dir(proton_tool) or _find_proton_dir("proton_experimental")
        if not proton_dir:
            return {"ok": False, "error": "未找到可用的 Proton 兼容层"}

        compat_data = os.path.join(STEAM_DIR, "steamapps", "compatdata", str(app_id))
        os.makedirs(compat_data, exist_ok=True)
        env = os.environ.copy()
        env["STEAM_COMPAT_DATA_PATH"] = compat_data
        env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = STEAM_DIR

        proton_bin = os.path.join(proton_dir, "proton")
        try:
            subprocess.Popen(
                [proton_bin, "run", exe_path],
                cwd=os.path.dirname(exe_path),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return {"ok": True, "message": f"已在前缀 {app_id} 中启动 {os.path.basename(exe_path)}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def delete_game(self, game_dir: str) -> Dict[str, Any]:
        settings = self._load_settings()
        install_dir = os.path.realpath(settings["installDir"])
        target = os.path.realpath(game_dir)
        if target == install_dir or not target.startswith(install_dir + os.sep):
            return {"ok": False, "error": "只能删除 WinBox 游戏目录内的文件夹"}
        if not os.path.isdir(target):
            return {"ok": False, "error": "目录不存在"}

        app_id = 0
        meta_path = os.path.join(target, ".winbox.json")
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    app_id = int(json.load(f).get("appId", 0) or 0)
            except Exception:
                pass

        try:
            shutil.rmtree(target)
            return {"ok": True, "appId": app_id}
        except Exception as e:
            return {"ok": False, "error": str(e)}
