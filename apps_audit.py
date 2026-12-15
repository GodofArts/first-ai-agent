import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

try:
    import winreg
except ImportError:  # pragma: no cover - только для не-Windows сред
    winreg = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
REG_BACKUPS_DIR = BASE_DIR / "reg_backups"
CLEANUP_HISTORY_FILE = BASE_DIR / "apps_cleanup_history.json"
MAX_HISTORY_SESSIONS = 30
ABSURD_SIZE_GB = 250.0

PROTECTED_PUBLISHER_KEYWORDS = (
    "microsoft",
    "nvidia",
    "advanced micro devices",
    "amd",
    "intel",
    "realtek",
    "micro-star",
    "adguard",
    "google",
    "python software foundation",
    "the git development community",
    "ollama",
)

PROTECTED_NAME_KEYWORDS = (
    "windows",
    "microsoft",
    "defender",
    "securityhealth",
    "visual c++",
    ".net",
    "webview2",
    "redistributable",
    "directx",
    "vulkan",
    "driver",
    "драйвер",
    "runtime",
    "sdk",
    "adguard",
    "antivirus",
    "firewall",
    "onedrive",
    "google chrome",
    "copilot",
    "ollama",
    "python ",
    "git ",
)

PROTECTED_WORD_RE = re.compile(r"\b(msi|amd|intel|nvidia|sdk|git)\b", re.IGNORECASE)
EXE_PATH_RE = re.compile(r'^([A-Za-z]:\\[^"\r\n]*?\.(?:exe|bat|cmd|msi|vbs|com|ico))', re.IGNORECASE)
DRIVE_RE = re.compile(r"^([A-Za-z]:\\)")


def _build_uninstall_roots() -> dict[str, dict[str, object]]:
    if winreg is None:
        return {}
    return {
        "HKLM64": {
            "hive": winreg.HKEY_LOCAL_MACHINE,
            "subpath": r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            "access": winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            "reg_prefix": r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            "requires_uac": True,
        },
        "HKLM32": {
            "hive": winreg.HKEY_LOCAL_MACHINE,
            "subpath": r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            "access": winreg.KEY_READ | winreg.KEY_WOW64_32KEY,
            "reg_prefix": r"HKLM\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
            "requires_uac": True,
        },
        "HKCU": {
            "hive": winreg.HKEY_CURRENT_USER,
            "subpath": r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
            "access": winreg.KEY_READ,
            "reg_prefix": r"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall",
            "requires_uac": False,
        },
    }


UNINSTALL_ROOTS = _build_uninstall_roots()


def _decode_win_bytes(raw: bytes | None) -> str:
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    cand_866 = raw.decode("cp866", errors="replace")
    cand_1251 = raw.decode("cp1251", errors="replace")

    def _cyr_score(text: str) -> int:
        return sum(1 for ch in text if "А" <= ch <= "я" or ch in "Ёё")

    return cand_1251 if _cyr_score(cand_1251) > _cyr_score(cand_866) else cand_866


def _get_system_disk_total_gb() -> float:
    try:
        sys_drive = os.environ.get("SystemDrive", "C:") + "\\"
        usage = shutil.disk_usage(sys_drive)
        return round(usage.total / (1024**3), 2)
    except OSError:
        return 500.0


def extract_executable_path(command: str) -> str:
    s = (command or "").strip()
    if not s:
        return ""
    if s.startswith('"'):
        end = s.find('"', 1)
        if end != -1:
            return os.path.expandvars(s[1:end]).strip()
    match = EXE_PATH_RE.match(s)
    if match:
        return os.path.expandvars(match.group(1)).strip()
    first = s.split()[0].strip('"')
    return os.path.expandvars(first).strip()


def extract_icon_path(display_icon: str) -> str:
    s = (display_icon or "").strip()
    if not s:
        return ""
    if s.startswith('"'):
        end = s.find('"', 1)
        if end != -1:
            return os.path.expandvars(s[1:end]).strip()
    # Убираем индекс ресурса вида ",0" или ",-101"
    s = re.sub(r",\s*-?\d+\s*$", "", s).strip().strip('"')
    return os.path.expandvars(s).strip()


def _extract_drive_root(*paths: str) -> str:
    for raw in paths:
        if not raw:
            continue
        m = DRIVE_RE.match(raw.strip().strip('"'))
        if m:
            return m.group(1).upper()
    return ""


def make_app_id(scope: str, subkey: str) -> str:
    return f"{scope}::{subkey}"


def parse_app_id(app_id: str) -> tuple[str, str] | None:
    if not isinstance(app_id, str) or "::" not in app_id:
        return None
    scope, subkey = app_id.split("::", 1)
    if scope not in UNINSTALL_ROOTS:
        return None
    if not subkey or len(subkey) > 255:
        return None
    # В реестре Windows разделитель веток — только обратный слэш '\'; прямой '/' допустим в имени ключа
    if any(bad in subkey for bad in ("\\", "..", "\x00", "\r", "\n")):
        return None
    return scope, subkey


def is_protected_entry(entry: dict[str, object]) -> tuple[bool, str]:
    if entry.get("system_component") == 1:
        return True, "Системный компонент Windows (SystemComponent=1)"
    if entry.get("windows_installer") == 1:
        return True, "Управляется Windows Installer (MSI)"
    if str(entry.get("parent_key_name") or "").strip():
        return True, "Обновление/патч родительского продукта"

    uninst = str(entry.get("uninstall_string") or "")
    uninst_low = uninst.lower()
    install_loc = str(entry.get("install_location") or "").strip()

    if "msiexec" in uninst_low:
        return True, "Деинсталлятор Windows Installer (msiexec)"
    if "programdata\\package cache" in uninst_low and not install_loc:
        return True, "Кэш установщика WiX/Burn (без явной папки установки)"

    publisher = str(entry.get("publisher") or "").strip()
    name = str(entry.get("name") or "").strip()
    pub_low = publisher.lower()
    name_low = name.lower()

    for kw in PROTECTED_PUBLISHER_KEYWORDS:
        if kw in pub_low:
            return True, f"Защищённый издатель ({publisher})"
    for kw in PROTECTED_NAME_KEYWORDS:
        if kw in name_low:
            return True, f"Защищённое системное/базовое ПО ({kw.strip()})"
    if PROTECTED_WORD_RE.search(publisher) or PROTECTED_WORD_RE.search(name):
        return True, "Защищённый системный компонент или драйвер"

    return False, ""


def classify_app_entry(
    raw: dict[str, object],
    *,
    system_disk_gb: float = 500.0,
    path_exists_fn: Callable[[str], bool] = os.path.exists,
) -> dict[str, object]:
    scope = str(raw.get("scope", ""))
    subkey = str(raw.get("subkey", ""))
    name = str(raw.get("name", "")).strip()
    publisher = str(raw.get("publisher") or "").strip()
    version = str(raw.get("version") or "").strip()
    install_date = str(raw.get("install_date") or "").strip()
    size_kb = raw.get("size_kb")
    install_loc_raw = str(raw.get("install_location") or "").strip().strip('"')
    install_loc = os.path.expandvars(install_loc_raw) if install_loc_raw else ""
    uninstall_str = str(raw.get("uninstall_string") or "").strip()
    display_icon = str(raw.get("display_icon") or "").strip()

    exe_path = extract_executable_path(uninstall_str)
    icon_path = extract_icon_path(display_icon)

    size_gb: float | None = None
    if isinstance(size_kb, int) and size_kb > 0:
        size_gb = round(size_kb / (1024 * 1024), 2)

    size_anomaly = bool(
        size_gb is not None and (size_gb > max(system_disk_gb, 100.0) or size_gb > ABSURD_SIZE_GB)
    )

    protected, protected_reason = is_protected_entry(raw)

    loc_exists = bool(install_loc and path_exists_fn(install_loc))
    exe_has_path = bool(exe_path and (":" in exe_path or "\\" in exe_path))
    exe_exists = bool(exe_has_path and path_exists_fn(exe_path))
    icon_has_path = bool(icon_path and (":" in icon_path or "\\" in icon_path))
    icon_exists = bool(icon_has_path and path_exists_fn(icon_path))

    drive_root = _extract_drive_root(install_loc, exe_path, icon_path)
    drive_mounted = True if not drive_root else bool(path_exists_fn(drive_root))

    status = "ok"
    status_label = "ОК"
    can_clean = False
    reason = "Приложение найдено на диске"

    if protected:
        status = "protected"
        status_label = "Защищено"
        reason = protected_reason
        if size_anomaly:
            reason += f"; аномальный вес в реестре ({size_gb} ГБ)"
    elif not drive_mounted:
        status = "external_drive"
        status_label = "Внешний диск"
        reason = f"Диск {drive_root} сейчас не подключён — очистка запрещена"
    elif install_loc and not loc_exists and not exe_exists and not icon_exists:
        status = "ghost"
        status_label = "Призрак"
        can_clean = True
        reason = "Папка установки и деинсталлятор отсутствуют на диске"
        if size_anomaly:
            reason += f"; фейковый вес в реестре ({size_gb} ГБ)"
    elif size_anomaly:
        status = "anomaly"
        status_label = "Аномалия размера"
        reason = (
            f"Папка на диске существует ({install_loc or 'подтверждена'}), "
            f"но в реестре записан нереалистичный размер ({size_gb} ГБ)"
        )
    elif not install_loc and not exe_exists and not icon_exists:
        status = "ok"
        status_label = "ОК (без папки)"
        reason = "В реестре не указана папка установки — автоматическая очистка отключена"

    root_info = UNINSTALL_ROOTS.get(scope, {})
    reg_prefix = str(root_info.get("reg_prefix", ""))
    full_reg_path = f"{reg_prefix}\\{subkey}" if reg_prefix and subkey else ""

    return {
        "id": make_app_id(scope, subkey),
        "scope": scope,
        "subkey": subkey,
        "full_reg_path": full_reg_path,
        "requires_uac": bool(root_info.get("requires_uac", True)),
        "name": name,
        "publisher": publisher,
        "version": version,
        "install_date": install_date,
        "size_kb": size_kb if isinstance(size_kb, int) else None,
        "size_gb": size_gb,
        "size_anomaly": size_anomaly,
        "install_location": install_loc,
        "uninstall_exe": exe_path,
        "loc_exists": loc_exists,
        "exe_exists": exe_exists,
        "status": status,
        "status_label": status_label,
        "can_clean": can_clean,
        "reason": reason,
    }


def _read_registry_raw_entries() -> tuple[list[dict[str, object]], list[str]]:
    entries: list[dict[str, object]] = []
    warnings: list[str] = []
    if winreg is None:
        return entries, ["Модуль winreg недоступен на этой ОС."]

    for scope, cfg in UNINSTALL_ROOTS.items():
        hive = cfg["hive"]
        subpath = str(cfg["subpath"])
        access = int(cfg["access"])
        try:
            root_key = winreg.OpenKey(hive, subpath, 0, access)
        except OSError as err:
            warnings.append(f"Ветка {scope} недоступна для чтения: {err}")
            continue

        with root_key:
            idx = 0
            while True:
                try:
                    subkey = winreg.EnumKey(root_key, idx)
                    idx += 1
                except OSError:
                    break

                try:
                    sk = winreg.OpenKey(root_key, subkey, 0, access)
                except OSError:
                    continue

                with sk:
                    def _qv(val_name: str) -> object:
                        try:
                            val, _ = winreg.QueryValueEx(sk, val_name)
                            return val
                        except OSError:
                            return None

                    display_name = _qv("DisplayName")
                    if not display_name or not str(display_name).strip():
                        continue

                    entries.append(
                        {
                            "scope": scope,
                            "subkey": subkey,
                            "name": str(display_name).strip(),
                            "publisher": str(_qv("Publisher") or "").strip(),
                            "version": str(_qv("DisplayVersion") or "").strip(),
                            "install_date": str(_qv("InstallDate") or "").strip(),
                            "size_kb": _qv("EstimatedSize"),
                            "install_location": str(_qv("InstallLocation") or "").strip(),
                            "uninstall_string": str(_qv("UninstallString") or "").strip(),
                            "display_icon": str(_qv("DisplayIcon") or "").strip(),
                            "system_component": _qv("SystemComponent"),
                            "windows_installer": _qv("WindowsInstaller"),
                            "parent_key_name": str(_qv("ParentKeyName") or "").strip(),
                        }
                    )
    return entries, warnings


def load_cleanup_history(history_file: Path | None = None) -> list[dict[str, object]]:
    path = history_file or CLEANUP_HISTORY_FILE
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_cleanup_history(entries: list[dict[str, object]], history_file: Path | None = None) -> None:
    path = history_file or CLEANUP_HISTORY_FILE
    trimmed = entries[-MAX_HISTORY_SESSIONS:]
    path.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")


def collect_apps_audit(
    *,
    raw_entries: list[dict[str, object]] | None = None,
    system_disk_gb: float | None = None,
    path_exists_fn: Callable[[str], bool] = os.path.exists,
) -> dict[str, object]:
    if raw_entries is None:
        raw_list, warnings = _read_registry_raw_entries()
    else:
        raw_list, warnings = list(raw_entries), []

    disk_gb = system_disk_gb if system_disk_gb is not None else _get_system_disk_total_gb()
    apps = [
        classify_app_entry(item, system_disk_gb=disk_gb, path_exists_fn=path_exists_fn)
        for item in raw_list
    ]

    status_rank = {
        "ghost": 0,
        "anomaly": 1,
        "external_drive": 2,
        "ok": 3,
        "protected": 4,
    }
    apps.sort(
        key=lambda a: (
            0 if (a["status"] == "ghost" and a["size_anomaly"]) else 1,
            status_rank.get(str(a["status"]), 9),
            -(float(a["size_gb"]) if isinstance(a["size_gb"], (int, float)) else -1.0),
            str(a["name"]).lower(),
        )
    )

    ghost_count = sum(1 for a in apps if a["status"] == "ghost")
    anomaly_count = sum(1 for a in apps if a["size_anomaly"])
    protected_count = sum(1 for a in apps if a["status"] == "protected")
    live_count = len(apps) - ghost_count

    declared_total_gb = round(
        sum(float(a["size_gb"]) for a in apps if isinstance(a["size_gb"], (int, float))), 2
    )
    anomaly_declared_gb = round(
        sum(
            float(a["size_gb"])
            for a in apps
            if a["size_anomaly"] and isinstance(a["size_gb"], (int, float))
        ),
        2,
    )
    realistic_total_gb = round(declared_total_gb - anomaly_declared_gb, 2)

    return {
        "scanned_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "system_disk_gb": disk_gb,
        "total_apps": len(apps),
        "ghost_count": ghost_count,
        "anomaly_count": anomaly_count,
        "protected_count": protected_count,
        "live_count": live_count,
        "declared_total_gb": declared_total_gb,
        "anomaly_declared_gb": anomaly_declared_gb,
        "realistic_total_gb": realistic_total_gb,
        "warnings": warnings,
        "backups_dir": str(REG_BACKUPS_DIR),
        "recent_cleanups": load_cleanup_history()[-5:],
        "apps": apps,
    }


def format_apps_audit_text(audit: dict[str, object], query: str = "") -> str:
    apps = audit.get("apps")
    if not isinstance(apps, list):
        return "Не удалось получить список приложений."

    q = (query or "").strip().lower()
    lines = [
        f"Аудит приложений Windows ({audit.get('scanned_at', '')}):",
        f"- Всего записей: {audit.get('total_apps', 0)} | Призраков (удалённые папки): {audit.get('ghost_count', 0)} "
        f"| Аномалий размера: {audit.get('anomaly_count', 0)} | Защищённых: {audit.get('protected_count', 0)}",
        f"- Заявленный вес в реестре: {audit.get('declared_total_gb', 0)} ГБ "
        f"(из них фейковые аномалии: {audit.get('anomaly_declared_gb', 0)} ГБ; реалистично: {audit.get('realistic_total_gb', 0)} ГБ)",
    ]

    if q and q not in ("все", "all", "призраки", "призрак", "аномалии", "аномалия", "тяжелые", "тяжёлые"):
        matched = [
            a
            for a in apps
            if q in str(a.get("name", "")).lower()
            or q in str(a.get("publisher", "")).lower()
            or q in str(a.get("install_location", "")).lower()
        ]
        if matched:
            lines.append(f"\nНайдено по запросу '{query}' ({len(matched)}):")
            for a in matched[:12]:
                sz = f"{a['size_gb']} ГБ" if a.get("size_gb") is not None else "н/д"
                lines.append(
                    f"  * {a['name']} [{a['status_label']}] — {sz} | {a['reason']} | папка: {a['install_location'] or '-'}"
                )
            return "\n".join(lines)
        lines.append(f"\nПо запросу '{query}' совпадений в реестре приложений не найдено.")
        return "\n".join(lines)

    anomalies = [a for a in apps if a.get("size_anomaly")]
    if anomalies:
        lines.append("\nАномалии размера (фейковые ГБ/ТБ в реестре):")
        for a in anomalies[:8]:
            lines.append(
                f"  * {a['name']} — {a['size_gb']} ГБ [{a['status_label']}] ({a['reason']})"
            )

    ghosts = [a for a in apps if a.get("status") == "ghost"]
    if ghosts:
        lines.append(f"\nПризрачные записи (показано до 12 из {len(ghosts)}):")
        for a in ghosts[:12]:
            sz = f"{a['size_gb']} ГБ" if a.get("size_gb") is not None else "н/д"
            lines.append(f"  * {a['name']} ({a['publisher'] or 'н/д'}) — {sz} | нет папки: {a['install_location']}")
        if len(ghosts) > 12:
            lines.append(f"  ... и ещё {len(ghosts) - 12} призрачных записей (см. вкладку «Приложения»).")

    heavy_live = [
        a
        for a in apps
        if a.get("status") != "ghost"
        and not a.get("size_anomaly")
        and isinstance(a.get("size_gb"), (int, float))
    ]
    heavy_live.sort(key=lambda a: float(a["size_gb"]), reverse=True)
    if heavy_live:
        lines.append("\nКрупнейшие живые приложения (по данным реестра):")
        for a in heavy_live[:6]:
            lines.append(f"  * {a['name']} — {a['size_gb']} ГБ [{a['status_label']}]")

    lines.append(
        "\nОчистка призраков доступна ТОЛЬКО вручную во вкладке «Приложения» (галочки + .reg-бэкап + UAC)."
    )
    return "\n".join(lines)


def preview_ghost_cleanup(
    app_ids: list[str],
    *,
    audit: dict[str, object] | None = None,
) -> dict[str, object]:
    if not isinstance(app_ids, list) or not app_ids:
        return {"ok": False, "error": "Выберите хотя бы одну призрачную запись для проверки плана."}

    unique_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in app_ids:
        sid = str(raw_id).strip()
        if sid and sid not in seen:
            seen.add(sid)
            unique_ids.append(sid)

    current_audit = audit if audit is not None else collect_apps_audit()
    by_id = {
        str(a["id"]): a
        for a in (current_audit.get("apps") or [])
        if isinstance(a, dict) and "id" in a
    }

    approved: list[dict[str, object]] = []
    rejected: list[dict[str, str]] = []

    for app_id in unique_ids:
        parsed = parse_app_id(app_id)
        if parsed is None:
            rejected.append({"id": app_id, "reason": "Некорректный или небезопасный идентификатор ключа реестра"})
            continue
        item = by_id.get(app_id)
        if item is None:
            rejected.append({"id": app_id, "reason": "Запись уже отсутствует в реестре"})
            continue
        if item.get("status") != "ghost" or not item.get("can_clean"):
            rejected.append(
                {
                    "id": app_id,
                    "name": str(item.get("name", "")),
                    "reason": f"Очистка запрещена ({item.get('status_label')}): {item.get('reason')}",
                }
            )
            continue
        approved.append(
            {
                "id": item["id"],
                "scope": item["scope"],
                "subkey": item["subkey"],
                "name": item["name"],
                "full_reg_path": item["full_reg_path"],
                "requires_uac": bool(item["requires_uac"]),
                "install_location": item["install_location"],
                "size_gb": item["size_gb"],
            }
        )

    if not approved:
        reasons_tail = "; ".join(f"{r.get('name') or r.get('id')}: {r.get('reason')}" for r in rejected[:3])
        err_msg = "Ни одна из выбранных записей не прошла проверку безопасности как подтверждённый призрак."
        if reasons_tail:
            err_msg += f" Причина: {reasons_tail}"
        return {
            "ok": False,
            "error": err_msg,
            "approved": [],
            "rejected": rejected,
            "requires_uac": False,
        }

    requires_uac = any(bool(a["requires_uac"]) for a in approved)
    return {
        "ok": True,
        "approved": approved,
        "rejected": rejected,
        "approved_count": len(approved),
        "requires_uac": requires_uac,
        "backups_dir": str(REG_BACKUPS_DIR),
        "message": (
            f"План очистки проверен: {len(approved)} подтверждённых призраков. "
            + (
                "Для системной ветки HKLM Windows покажет одно окно UAC после создания .reg-бэкапов."
                if requires_uac
                else "Все записи в пользовательской ветке HKCU (UAC не требуется)."
            )
        ),
    }


def _safe_filename(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-zА-Яа-яЁё0-9._-]+", "_", text).strip("._-")
    return (cleaned[:48] or "entry")


def _ps_single_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _export_reg_key(full_reg_path: str, target_file: Path) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["reg.exe", "export", full_reg_path, str(target_file), "/y"],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return False, str(err)

    if proc.returncode != 0:
        err_text = _decode_win_bytes(proc.stderr or proc.stdout).strip()
        return False, err_text or f"reg.exe export вернул код {proc.returncode}"
    if not target_file.exists() or target_file.stat().st_size < 20:
        return False, "Файл бэкапа .reg пуст или не создан"
    return True, ""


def _delete_hkcu_key_recursive(subkey: str) -> tuple[bool, str]:
    if winreg is None:
        return False, "winreg недоступен"
    base_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    full_subpath = f"{base_path}\\{subkey}"

    def _del_tree(path: str) -> None:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            children: list[str] = []
            idx = 0
            while True:
                try:
                    children.append(winreg.EnumKey(k, idx))
                    idx += 1
                except OSError:
                    break
        for child in children:
            _del_tree(f"{path}\\{child}")
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)

    try:
        _del_tree(full_subpath)
        return True, ""
    except OSError as err:
        return False, str(err)


def _delete_hklm_via_uac(items: list[dict[str, object]], session_dir: Path) -> dict[str, object]:
    script_path = session_dir / "_cleanup_uac.ps1"
    result_path = session_dir / "_cleanup_uac_result.json"

    ps_lines = [
        "$ErrorActionPreference = 'Continue'",
        "$results = @()",
    ]
    for item in items:
        reg_path = str(item["full_reg_path"])
        app_id = str(item["id"])
        ps_lines.extend(
            [
                f"& reg.exe delete {_ps_single_quote(reg_path)} /f | Out-Null",
                f"$results += @{{ id = {_ps_single_quote(app_id)}; reg_path = {_ps_single_quote(reg_path)}; code = $LASTEXITCODE }}",
            ]
        )
    ps_lines.append(
        f"$results | ConvertTo-Json -Compress | Set-Content -Path {_ps_single_quote(str(result_path))} -Encoding UTF8"
    )
    script_path.write_text("\r\n".join(ps_lines) + "\r\n", encoding="utf-8-sig")

    launcher_cmd = (
        f"$p = Start-Process -FilePath 'powershell.exe' "
        f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File',{_ps_single_quote(str(script_path))}) "
        f"-Verb RunAs -Wait -PassThru; exit $p.ExitCode"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", launcher_cmd],
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return {"ok": False, "cancelled": False, "error": f"Ошибка запуска UAC: {err}", "items": []}

    stderr_text = _decode_win_bytes(proc.stderr or proc.stdout).strip()
    if not result_path.exists():
        cancelled = proc.returncode != 0
        msg = (
            "Очистка системных веток (HKLM) отменена в окне UAC. Реестр не изменён, бэкапы .reg сохранены."
            if cancelled
            else f"UAC-скрипт не вернул отчёт: {stderr_text}"
        )
        return {"ok": False, "cancelled": cancelled, "error": msg, "items": []}

    try:
        raw_res = json.loads(result_path.read_text(encoding="utf-8-sig"))
        res_list = raw_res if isinstance(raw_res, list) else [raw_res]
    except (OSError, json.JSONDecodeError) as err:
        return {"ok": False, "cancelled": False, "error": f"Не удалось прочитать отчёт UAC: {err}", "items": []}
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except OSError:
            pass

    return {"ok": True, "cancelled": False, "error": "", "items": res_list}


def execute_ghost_cleanup(
    app_ids: list[str],
    *,
    backups_root: Path | None = None,
    history_file: Path | None = None,
    export_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
    delete_hkcu_fn: Callable[[str], tuple[bool, str]] | None = None,
    delete_hklm_fn: Callable[[list[dict[str, object]], Path], dict[str, object]] | None = None,
    audit_fn: Callable[[], dict[str, object]] | None = None,
) -> dict[str, object]:
    get_audit = audit_fn or collect_apps_audit
    before_audit = get_audit()
    preview = preview_ghost_cleanup(app_ids, audit=before_audit)
    if not preview.get("ok"):
        return {
            "ok": False,
            "error": preview.get("error", "Проверка плана не пройдена."),
            "rejected": preview.get("rejected", []),
            "audit": before_audit,
        }

    approved = list(preview["approved"])
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    root_dir = backups_root or REG_BACKUPS_DIR
    session_dir = root_dir / stamp
    session_dir.mkdir(parents=True, exist_ok=True)

    exporter = export_fn or _export_reg_key
    backup_files: list[dict[str, str]] = []
    for idx, item in enumerate(approved, start=1):
        fname = f"{idx:02d}_{_safe_filename(str(item['name']))}.reg"
        target_file = session_dir / fname
        ok, err_msg = exporter(str(item["full_reg_path"]), target_file)
        if not ok:
            return {
                "ok": False,
                "error": (
                    f"Очистка ОТМЕНЕНА до внесения изменений: не удалось создать .reg-бэкап для "
                    f"«{item['name']}» ({err_msg})."
                ),
                "backup_dir": str(session_dir),
                "audit": before_audit,
            }
        backup_files.append({"id": str(item["id"]), "name": str(item["name"]), "file": fname})

    # Создаём удобный restore_all.bat для отката всех удалённых в сессии записей
    restore_lines = ["@echo off", "chcp 65001 >nul"]
    for bf in backup_files:
        restore_lines.append(f'reg.exe import "%~dp0{bf["file"]}"')
    restore_lines.append("echo Все ключи из бэкапа восстановлены.")
    restore_lines.append("pause")
    (session_dir / "restore_all.bat").write_text("\r\n".join(restore_lines) + "\r\n", encoding="utf-8")

    hkcu_items = [item for item in approved if not item["requires_uac"]]
    hklm_items = [item for item in approved if item["requires_uac"]]

    deleted_ids: list[str] = []
    failed: list[dict[str, str]] = []
    uac_cancelled = False

    del_hkcu = delete_hkcu_fn or _delete_hkcu_key_recursive
    for item in hkcu_items:
        ok, err = del_hkcu(str(item["subkey"]))
        if ok:
            deleted_ids.append(str(item["id"]))
        else:
            failed.append({"id": str(item["id"]), "name": str(item["name"]), "error": err})

    if hklm_items:
        del_hklm = delete_hklm_fn or _delete_hklm_via_uac
        uac_res = del_hklm(hklm_items, session_dir)
        if not uac_res.get("ok"):
            uac_cancelled = bool(uac_res.get("cancelled"))
            failed.append({"id": "HKLM", "name": "Системные ветки HKLM", "error": str(uac_res.get("error", ""))})
        else:
            code_map = {str(r.get("id")): int(r.get("code", 1)) for r in (uac_res.get("items") or []) if isinstance(r, dict)}
            for item in hklm_items:
                sid = str(item["id"])
                code = code_map.get(sid, 1)
                if code == 0:
                    deleted_ids.append(sid)
                else:
                    failed.append({"id": sid, "name": str(item["name"]), "error": f"reg.exe delete вернул код {code}"})

    after_audit = get_audit()
    history = load_cleanup_history(history_file)
    history.append(
        {
            "cleaned_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "backup_dir": str(session_dir),
            "requested_count": len(approved),
            "deleted_count": len(deleted_ids),
            "failed_count": len(failed),
            "uac_cancelled": uac_cancelled,
            "names": [str(item["name"]) for item in approved if str(item["id"]) in deleted_ids],
        }
    )
    save_cleanup_history(history, history_file)

    if uac_cancelled and not deleted_ids:
        return {
            "ok": False,
            "cancelled": True,
            "error": "Очистка отменена в окне UAC. Реестр не изменён, бэкапы .reg сохранены.",
            "backup_dir": str(session_dir),
            "deleted_count": 0,
            "failed": failed,
            "audit": after_audit,
        }

    ok_overall = len(deleted_ids) > 0 and len(failed) == 0
    msg = (
        f"Удалено призрачных записей: {len(deleted_ids)} из {len(approved)}. "
        f"Резервные копии .reg сохранены в: {session_dir}"
    )
    if failed:
        msg += f" (ошибок: {len(failed)})."
    return {
        "ok": ok_overall or len(deleted_ids) > 0,
        "cancelled": uac_cancelled,
        "message": msg,
        "backup_dir": str(session_dir),
        "deleted_count": len(deleted_ids),
        "deleted_ids": deleted_ids,
        "failed": failed,
        "before_ghosts": before_audit.get("ghost_count", 0),
        "after_ghosts": after_audit.get("ghost_count", 0),
        "audit": after_audit,
    }


def open_backups_folder() -> dict[str, object]:
    REG_BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(str(REG_BACKUPS_DIR))  # type: ignore[attr-defined]
        return {"ok": True, "path": str(REG_BACKUPS_DIR), "message": f"Открыта папка бэкапов: {REG_BACKUPS_DIR}"}
    except OSError as err:
        return {"ok": False, "path": str(REG_BACKUPS_DIR), "error": f"Не удалось открыть папку бэкапов: {err}"}
