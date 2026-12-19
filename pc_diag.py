import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import tools

HISTORY_FILE = tools.BASE_DIR / "pc_history.json"
MAX_HISTORY_RECORDS = 30
OLLAMA_PS_URL = os.getenv("OLLAMA_PS_URL", "http://127.0.0.1:11434/api/ps")


def _decode_win_bytes(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    cand_866 = raw.decode("cp866", errors="replace")
    cand_1251 = raw.decode("cp1251", errors="replace")
    cyr_866 = sum("А" <= ch <= "я" or ch in "Ёё" for ch in cand_866)
    cyr_1251 = sum("А" <= ch <= "я" or ch in "Ёё" for ch in cand_1251)
    return cand_1251 if cyr_1251 > cyr_866 else cand_866


def _safe_call(fn, default):
    try:
        return fn()
    except Exception:
        return default


def get_gpu_info() -> dict[str, object] | None:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    stdout = _decode_win_bytes(proc.stdout).strip()
    if proc.returncode != 0 or not stdout:
        return None

    first_line = stdout.splitlines()[0]
    parts = [p.strip() for p in first_line.split(",")]
    if len(parts) < 5:
        return None
    try:
        vram_used = float(parts[1])
        vram_total = float(parts[2])
        util_pct = float(parts[3])
        temp_c = float(parts[4])
    except ValueError:
        return None

    vram_pct = round((vram_used / vram_total * 100.0), 1) if vram_total > 0 else 0.0
    return {
        "name": parts[0],
        "vram_used_mb": round(vram_used, 1),
        "vram_total_mb": round(vram_total, 1),
        "vram_percent": vram_pct,
        "util_percent": round(util_pct, 1),
        "temp_c": round(temp_c, 1),
    }


def get_ollama_runtime_status(ps_url: str = OLLAMA_PS_URL) -> dict[str, object]:
    try:
        req = urllib.request.Request(ps_url, method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return {"online": False, "models": []}

    models_out: list[dict[str, object]] = []
    for item in raw.get("models", []) if isinstance(raw, dict) else []:
        if not isinstance(item, dict):
            continue
        size = float(item.get("size", 0) or 0)
        size_vram = float(item.get("size_vram", 0) or 0)
        gpu_pct = round((size_vram / size * 100.0), 1) if size > 0 else 0.0
        models_out.append(
            {
                "name": str(item.get("name", "")),
                "size_mb": round(size / (1024 * 1024), 1),
                "vram_mb": round(size_vram / (1024 * 1024), 1),
                "gpu_percent": gpu_pct,
                "context_length": int(item.get("context_length", 0) or 0),
            }
        )
    return {"online": True, "models": models_out}


def get_power_scheme() -> str:
    if os.name != "nt":
        return "Не применимо"
    try:
        proc = subprocess.run(
            ["powercfg", "/GETACTIVESCHEME"],
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "Не удалось определить"
    if proc.returncode != 0:
        return "Не удалось определить"
    out = _decode_win_bytes(proc.stdout).strip()
    match = re.search(r"\(([^()]+)\)\s*$", out)
    if match:
        return match.group(1).strip()
    return out or "Не удалось определить"


def aggregate_processes(raw_items: list[dict[str, object]], limit: int = 10) -> list[dict[str, object]]:
    grouped: dict[str, dict[str, object]] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        if not name or name.lower() in ("idle", "memory compression"):
            continue
        ws = float(item.get("WorkingSet64") or item.get("working_set") or 0)
        cpu = float(item.get("CPU") or item.get("cpu") or 0)
        key = name.lower()
        if key not in grouped:
            grouped[key] = {"name": name, "count": 0, "ram_bytes": 0.0, "cpu_sec": 0.0}
        grouped[key]["count"] = int(grouped[key]["count"]) + 1
        grouped[key]["ram_bytes"] = float(grouped[key]["ram_bytes"]) + ws
        grouped[key]["cpu_sec"] = float(grouped[key]["cpu_sec"]) + cpu

    rows = [
        {
            "name": str(v["name"]),
            "count": int(v["count"]),
            "ram_mb": round(float(v["ram_bytes"]) / (1024 * 1024), 1),
            "cpu_sec": round(float(v["cpu_sec"]), 1),
        }
        for v in grouped.values()
    ]
    rows.sort(key=lambda r: (float(r["ram_mb"]), float(r["cpu_sec"])), reverse=True)
    return rows[:limit]


def get_top_processes(limit: int = 10) -> list[dict[str, object]]:
    if os.name != "nt":
        return []
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Get-Process | Select-Object Name,WorkingSet64,CPU | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    stdout = _decode_win_bytes(proc.stdout).strip()
    if proc.returncode != 0 or not stdout:
        return []
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    return aggregate_processes(data, limit=limit)


def _parse_startup_approved_enabled(raw_val: object) -> bool:
    """
    В Windows (Explorer\\StartupApproved\\Run и StartupFolder) статус в Диспетчере задач
    хранится в первом байте бинарного значения: чётный (обычно 0x02 / 0x06) = включена,
    нечётный (обычно 0x03 / 0x07) = отключена пользователем.
    """
    if isinstance(raw_val, (bytes, bytearray)) and len(raw_val) > 0:
        return (raw_val[0] % 2) == 0
    return True


def _read_startup_approved_map(winreg_mod, hive: int, approved_subkey: str) -> dict[str, bool]:
    out: dict[str, bool] = {}
    try:
        with winreg_mod.OpenKey(hive, approved_subkey, 0, winreg_mod.KEY_READ) as key:
            count = winreg_mod.QueryInfoKey(key)[1]
            for i in range(count):
                name, val, _ = winreg_mod.EnumValue(key, i)
                out[str(name).casefold()] = _parse_startup_approved_enabled(val)
    except OSError:
        pass
    return out


def get_startup_items() -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    if os.name != "nt":
        return items

    try:
        import winreg

        reg_targets = [
            (
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run",
                "HKCU Run",
            ),
            (
                winreg.HKEY_LOCAL_MACHINE,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run",
                "HKLM Run",
            ),
            (
                winreg.HKEY_LOCAL_MACHINE,
                r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run32",
                "HKLM32 Run",
            ),
        ]
        for hive, subkey, approved_key, source in reg_targets:
            approved = _read_startup_approved_map(winreg, hive, approved_key)
            try:
                with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                    count = winreg.QueryInfoKey(key)[1]
                    for i in range(count):
                        name, val, _ = winreg.EnumValue(key, i)
                        is_enabled = approved.get(str(name).casefold(), True)
                        items.append(
                            {
                                "name": str(name),
                                "command": str(val)[:180],
                                "source": source,
                                "enabled": is_enabled,
                                "status": "Включена" if is_enabled else "Отключена в Диспетчере задач",
                            }
                        )
            except OSError:
                continue

        folder_approved_user = _read_startup_approved_map(
            winreg,
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder",
        )
        folder_approved_sys = _read_startup_approved_map(
            winreg,
            winreg.HKEY_LOCAL_MACHINE,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder",
        )
    except ImportError:
        folder_approved_user = {}
        folder_approved_sys = {}

    startup_dirs = [
        (
            Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup",
            "Папка Startup (пользователь)",
            folder_approved_user,
        ),
        (
            Path(r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\StartUp"),
            "Папка Startup (система)",
            folder_approved_sys,
        ),
    ]
    for folder, source, approved in startup_dirs:
        try:
            if not folder.is_dir():
                continue
            for entry in folder.iterdir():
                if entry.name.lower() == "desktop.ini":
                    continue
                is_enabled = approved.get(entry.name.casefold(), True)
                items.append(
                    {
                        "name": entry.stem,
                        "command": str(entry),
                        "source": source,
                        "enabled": is_enabled,
                        "status": "Включена" if is_enabled else "Отключена в Диспетчере задач",
                    }
                )
        except OSError:
            continue

    items.sort(key=lambda x: (not bool(x.get("enabled", True)), str(x["source"]), str(x["name"]).lower()))
    return items


def get_temp_dir_summary(time_budget: float = 1.5) -> dict[str, object]:
    temp_path = Path(tempfile.gettempdir())
    total_bytes = 0
    file_count = 0
    timed_out = False
    deadline = time.monotonic() + time_budget

    stack: list[Path] = [temp_path]
    while stack:
        if time.monotonic() > deadline:
            timed_out = True
            break
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if time.monotonic() > deadline:
                        timed_out = True
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            file_count += 1
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue

    return {
        "path": str(temp_path),
        "size_mb": round(total_bytes / (1024 * 1024), 1),
        "files": file_count,
        "partial": timed_out,
    }


def build_alerts(snapshot: dict[str, object]) -> list[str]:
    alerts: list[str] = []
    sys_m = snapshot.get("sysinfo")
    if isinstance(sys_m, dict):
        ram = sys_m.get("ram")
        if isinstance(ram, dict) and float(ram.get("percent", 0)) >= 75.0:
            alerts.append(
                f"Высокая загрузка RAM ({ram['percent']:.0f}% — занято {ram['used_gb']} из {ram['total_gb']} ГБ): "
                "проверь вкладки браузера и тяжёлые фоновые программы."
            )
        disks = sys_m.get("disks")
        if isinstance(disks, list):
            for d in disks:
                if isinstance(d, dict) and float(d.get("used_percent", 0)) >= 85.0:
                    alerts.append(
                        f"Мало места на диске {d['drive']} (занято {d['used_percent']:.0f}%, свободно {d['free_gb']} ГБ)."
                    )

    gpu = snapshot.get("gpu")
    if isinstance(gpu, dict):
        if float(gpu.get("vram_percent", 0)) >= 85.0:
            alerts.append(
                f"VRAM видеокарты почти заполнена ({gpu['vram_used_mb']:.0f} / {gpu['vram_total_mb']:.0f} МБ, "
                f"{gpu['vram_percent']:.0f}%): возможен сброс слоёв LLM в ОЗУ."
            )
        if float(gpu.get("temp_c", 0)) >= 82.0:
            alerts.append(f"Высокая температура GPU ({gpu['temp_c']:.1f} °C): проверь охлаждение ноутбука.")

    ollama = snapshot.get("ollama_runtime")
    if isinstance(ollama, dict) and ollama.get("online"):
        for m in ollama.get("models", []):
            if isinstance(m, dict) and float(m.get("gpu_percent", 100)) < 100.0:
                alerts.append(
                    f"Модель Ollama '{m['name']}' выгружена на GPU только на {m['gpu_percent']:.0f}% "
                    "(переполнение VRAM / num_ctx — возможны тормоза)."
                )

    temp = snapshot.get("temp_summary")
    if isinstance(temp, dict) and float(temp.get("size_mb", 0)) >= 1024.0:
        alerts.append(f"В папке %TEMP% накопилось {temp['size_mb']:.0f} МБ временных файлов.")

    startup = snapshot.get("startup_items")
    if isinstance(startup, list) and len(startup) >= 12:
        alerts.append(f"В автозагрузке {len(startup)} программ — стоит проверить и отключить лишние.")

    return alerts


def load_pc_history(history_file: Path | None = None) -> list[dict[str, object]]:
    target = history_file or HISTORY_FILE
    if not target.exists():
        return []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def record_and_compare_history(
    snapshot: dict[str, object],
    *,
    save_history: bool = True,
    history_file: Path | None = None,
) -> dict[str, object] | None:
    target = history_file or HISTORY_FILE
    history = load_pc_history(target)
    prev = history[-1] if history else None

    sys_m = snapshot.get("sysinfo") if isinstance(snapshot.get("sysinfo"), dict) else {}
    ram = sys_m.get("ram") if isinstance(sys_m.get("ram"), dict) else {}
    disks = sys_m.get("disks") if isinstance(sys_m.get("disks"), list) else []
    disk_c_free = None
    for d in disks:
        if isinstance(d, dict) and str(d.get("drive", "")).upper().startswith("C:"):
            disk_c_free = float(d.get("free_gb", 0))
            break
    if disk_c_free is None and disks and isinstance(disks[0], dict):
        disk_c_free = float(disks[0].get("free_gb", 0))

    gpu = snapshot.get("gpu") if isinstance(snapshot.get("gpu"), dict) else None
    entry: dict[str, object] = {
        "timestamp": snapshot.get("timestamp"),
        "cpu_percent": sys_m.get("cpu_percent"),
        "ram_percent": ram.get("percent"),
        "ram_used_gb": ram.get("used_gb"),
        "disk_c_free_gb": disk_c_free,
        "gpu_temp_c": gpu.get("temp_c") if gpu else None,
        "gpu_vram_mb": gpu.get("vram_used_mb") if gpu else None,
    }

    delta: dict[str, object] | None = None
    if isinstance(prev, dict):
        delta = {"prev_timestamp": prev.get("timestamp")}
        if isinstance(entry["ram_percent"], (int, float)) and isinstance(prev.get("ram_percent"), (int, float)):
            delta["ram_delta_pct"] = round(float(entry["ram_percent"]) - float(prev["ram_percent"]), 1)
        if isinstance(entry["disk_c_free_gb"], (int, float)) and isinstance(prev.get("disk_c_free_gb"), (int, float)):
            delta["disk_c_delta_gb"] = round(float(entry["disk_c_free_gb"]) - float(prev["disk_c_free_gb"]), 2)
        if isinstance(entry["gpu_temp_c"], (int, float)) and isinstance(prev.get("gpu_temp_c"), (int, float)):
            delta["gpu_temp_delta_c"] = round(float(entry["gpu_temp_c"]) - float(prev["gpu_temp_c"]), 1)

    if save_history:
        history.append(entry)
        history = history[-MAX_HISTORY_RECORDS:]
        try:
            target.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    return delta


def collect_diagnostics(
    *,
    save_history: bool = True,
    history_file: Path | None = None,
) -> dict[str, object]:
    snapshot: dict[str, object] = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "sysinfo": _safe_call(tools.get_system_metrics_dict, {"os": "Windows", "cpu_cores": 0, "cpu_percent": None, "ram": None, "disks": []}),
        "gpu": _safe_call(get_gpu_info, None),
        "ollama_runtime": _safe_call(get_ollama_runtime_status, {"online": False, "models": []}),
        "power_scheme": _safe_call(get_power_scheme, "Не удалось определить"),
        "top_processes": _safe_call(lambda: get_top_processes(limit=10), []),
        "startup_items": _safe_call(get_startup_items, []),
        "temp_summary": _safe_call(get_temp_dir_summary, {"path": "", "size_mb": 0.0, "files": 0, "partial": True}),
    }
    snapshot["alerts"] = _safe_call(lambda: build_alerts(snapshot), [])
    snapshot["delta"] = _safe_call(
        lambda: record_and_compare_history(
            snapshot,
            save_history=save_history,
            history_file=history_file,
        ),
        None,
    )
    return snapshot


def format_diagnostics_text(snapshot: dict[str, object]) -> str:
    lines: list[str] = [f"Диагностика ПК ({snapshot.get('timestamp', '')}):"]
    sys_m = snapshot.get("sysinfo")
    if isinstance(sys_m, dict):
        cpu_p = sys_m.get("cpu_percent")
        cpu_str = f"{sys_m.get('cpu_cores')} ядер, загрузка ~{cpu_p:.1f}%" if isinstance(cpu_p, (int, float)) else f"{sys_m.get('cpu_cores')} ядер"
        lines.append(f"- ОС: {sys_m.get('os')} | CPU: {cpu_str}")
        ram = sys_m.get("ram")
        if isinstance(ram, dict):
            lines.append(
                f"- RAM: {ram['used_gb']} / {ram['total_gb']} ГБ ({ram['percent']:.0f}%), свободно {ram['avail_gb']} ГБ"
            )
        for d in sys_m.get("disks", []):
            if isinstance(d, dict):
                lines.append(
                    f"- Диск {d['drive']}: свободно {d['free_gb']} из {d['total_gb']} ГБ (занято {d['used_percent']:.0f}%)"
                )

    gpu = snapshot.get("gpu")
    if isinstance(gpu, dict):
        lines.append(
            f"- GPU: {gpu['name']} | VRAM {gpu['vram_used_mb']:.0f} / {gpu['vram_total_mb']:.0f} МБ "
            f"({gpu['vram_percent']:.0f}%) | Загрузка {gpu['util_percent']:.0f}% | {gpu['temp_c']:.1f} °C"
        )

    ollama = snapshot.get("ollama_runtime")
    if isinstance(ollama, dict):
        if ollama.get("online"):
            models = ollama.get("models", [])
            if models:
                m_str = ", ".join(
                    f"{m['name']} ({m['vram_mb']:.0f} МБ VRAM, GPU {m['gpu_percent']:.0f}%)"
                    for m in models
                    if isinstance(m, dict)
                )
                lines.append(f"- Ollama: активна ({m_str})")
            else:
                lines.append("- Ollama: запущена (модели сейчас выгружены из памяти)")
        else:
            lines.append("- Ollama: не отвечает")

    lines.append(f"- Схема питания: {snapshot.get('power_scheme')}")

    temp = snapshot.get("temp_summary")
    if isinstance(temp, dict):
        part = " (частичный подсчёт)" if temp.get("partial") else ""
        lines.append(f"- %TEMP%: {temp.get('size_mb')} МБ ({temp.get('files')} файлов){part}")

    delta = snapshot.get("delta")
    if isinstance(delta, dict) and delta.get("prev_timestamp"):
        parts: list[str] = []
        if "ram_delta_pct" in delta:
            parts.append(f"RAM {delta['ram_delta_pct']:+.1f}%")
        if "disk_c_delta_gb" in delta:
            parts.append(f"Диск C {delta['disk_c_delta_gb']:+.2f} ГБ")
        if parts:
            lines.append(f"- Динамика с прошлого замера ({delta['prev_timestamp']}): {', '.join(parts)}")

    procs = snapshot.get("top_processes")
    if isinstance(procs, list) and procs:
        lines.append("Топ процессов по RAM:")
        for i, p in enumerate(procs[:7], start=1):
            if isinstance(p, dict):
                cnt = f" (x{p['count']})" if int(p.get("count", 1)) > 1 else ""
                lines.append(f"  {i}. {p['name']}{cnt}: {p['ram_mb']} МБ RAM, CPU {p['cpu_sec']} сек")

    startup = snapshot.get("startup_items")
    if isinstance(startup, list):
        if startup:
            active_st = [s for s in startup if isinstance(s, dict) and s.get("enabled", True) is not False]
            disabled_st = [s for s in startup if isinstance(s, dict) and s.get("enabled", True) is False]
            if active_st:
                names = ", ".join(str(s["name"]) for s in active_st[:10])
                more = f" и ещё {len(active_st) - 10}" if len(active_st) > 10 else ""
                lines.append(f"Автозагрузка активная ({len(active_st)}): {names}{more}")
            else:
                lines.append("Автозагрузка активная (0): все записи отключены в Диспетчере задач")
            if disabled_st:
                d_names = ", ".join(str(s["name"]) for s in disabled_st[:8])
                d_more = f" и ещё {len(disabled_st) - 8}" if len(disabled_st) > 8 else ""
                lines.append(f"Отключено в Диспетчере задач ({len(disabled_st)}): {d_names}{d_more}")
        else:
            lines.append("Автозагрузка: список пуст или ограничен правами доступа")

    alerts = snapshot.get("alerts")
    if isinstance(alerts, list) and alerts:
        lines.append("Предупреждения:")
        for a in alerts:
            lines.append(f"  ! {a}")

    return "\n".join(lines)
