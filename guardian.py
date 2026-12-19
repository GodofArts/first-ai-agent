"""
Хранитель дома (Qwen Agent v2.6):
- Лёгкий фоновый мониторинг ноутбука без вызовов LLM/GPU.
- Адаптивные интервалы для питания от сети и от батареи.
- Защита от спама (дедупликация + cooldown + автоснятие решённых тревог).
- Тихий режим игр-призраков: при 0 призраках — тишина; при >= 1 — тревога и блок безопасного удаления.
- Системные всплывающие уведомления Windows (без сторонних библиотек).
"""

from __future__ import annotations

import base64
import ctypes
import datetime
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import apps_audit
import memory_store
import pc_diag
import tools

# Пороги тревог (можно менять в тестах)
GPU_TEMP_WARN_C = 83.0
GPU_TEMP_CRIT_C = 90.0
RAM_WARN_PCT = 88.0
RAM_CRIT_PCT = 95.0
DISK_C_WARN_GB = 20.0
DISK_C_CRIT_GB = 10.0
TEMP_WARN_MB = 2000.0

# Интервалы (в секундах): от сети и от батареи
HEALTH_INTERVAL_AC_SEC = 5 * 60
TEMP_INTERVAL_AC_SEC = 60 * 60
GHOSTS_INTERVAL_AC_SEC = 6 * 60 * 60

HEALTH_INTERVAL_BATTERY_SEC = 15 * 60
TEMP_INTERVAL_BATTERY_SEC = 3 * 60 * 60
GHOSTS_INTERVAL_BATTERY_SEC = 12 * 60 * 60

TICK_SLEEP_SEC = 15
ALERT_COOLDOWN_MINUTES = 60
PRUNE_INTERVAL_SEC = 12 * 60 * 60

META_KEY_ENABLED = "guardian_enabled"
META_KEY_TOAST = "guardian_toast_enabled"


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


def get_power_status() -> dict[str, object]:
    """Определяет, работает ли ноутбук от сети или от батареи (Windows ctypes, 0 зависимостей)."""
    if os.name != "nt":
        return {"on_battery": False, "battery_percent": None, "label": "Сеть"}
    try:
        status = _SYSTEM_POWER_STATUS()
        ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
        if not ok:
            return {"on_battery": False, "battery_percent": None, "label": "Не определено"}
        on_battery = status.ACLineStatus == 0
        pct = int(status.BatteryLifePercent) if status.BatteryLifePercent <= 100 else None
        if on_battery:
            label = f"От батареи ({pct}%)" if pct is not None else "От батареи"
        elif status.ACLineStatus == 1:
            label = f"От сети ({pct}%)" if pct is not None else "От сети"
        else:
            label = "Не определено"
        return {"on_battery": on_battery, "battery_percent": pct, "label": label}
    except Exception:
        return {"on_battery": False, "battery_percent": None, "label": "Не определено"}


def collect_light_health() -> dict[str, object]:
    """
    Лёгкий срез состояния ноутбука (RAM, диск C:, GPU temp/VRAM, питание).
    НЕ запускает тяжёлый PowerShell Get-Process и НЕ обращается к Ollama/LLM.
    """
    sysinfo = pc_diag._safe_call(
        tools.get_system_metrics_dict,
        {"os": "Windows", "cpu_cores": 0, "cpu_percent": None, "ram": None, "disks": []},
    )
    gpu = pc_diag._safe_call(pc_diag.get_gpu_info, None)
    power = get_power_status()
    return {
        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "sysinfo": sysinfo,
        "gpu": gpu,
        "power": power,
    }


def collect_ghost_apps_only() -> dict[str, object]:
    """Собирает срез игр-призраков через apps_audit без вызова LLM."""
    audit = apps_audit.collect_apps_audit()
    all_apps = audit.get("apps") if isinstance(audit.get("apps"), list) else []
    ghosts = [a for a in all_apps if isinstance(a, dict) and a.get("status") == "ghost"]
    return {
        "timestamp": audit.get("timestamp") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ghost_count": len(ghosts),
        "ghosts": ghosts,
        "total_apps": len(all_apps),
        "is_admin": bool(audit.get("is_admin", False)),
    }


def _ps_single_quote(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def build_windows_toast_command(title: str, message: str) -> list[str]:
    """
    Собирает команду PowerShell с UTF-16LE Base64 (-EncodedCommand) для системного
    всплывающего уведомления Windows (BalloonTip -> нативный Toast в Windows 10/11).
    Кодировка Base64 полностью исключает проблемы cp866/cp1251 с русским текстом.
    """
    clean_title = (title or "Qwen Agent — Хранитель дома").strip()[:120]
    clean_msg = (message or "").strip()[:240]
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Warning; "
        f"$n.BalloonTipTitle = {_ps_single_quote(clean_title)}; "
        f"$n.BalloonTipText = {_ps_single_quote(clean_msg)}; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(7000); "
        "Start-Sleep -Milliseconds 1200; "
        "$n.Dispose()"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    return [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-EncodedCommand",
        encoded,
    ]


def send_windows_toast(title: str, message: str) -> bool:
    """Асинхронно показывает системное уведомление Windows в углу экрана (не блокирует сервер)."""
    if os.name != "nt":
        return False
    try:
        cmd = build_windows_toast_command(title, message)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        return True
    except OSError:
        return False


def evaluate_checks(
    *,
    health: dict[str, object] | None = None,
    temp_summary: dict[str, object] | None = None,
    ghost_info: dict[str, object] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """
    Оценивает метрики по порогам.
    Возвращает (triggered_events, resolved_dedup_keys):
      - triggered_events: список словарей {event_type, severity, dedup_key, title, details}
      - resolved_dedup_keys: ключи проверок, которые сейчас в норме (можно автоматически закрыть)
    """
    triggered: list[dict[str, str]] = []
    ok_keys: list[str] = []

    if isinstance(health, dict):
        # 1. GPU температура
        gpu = health.get("gpu")
        if isinstance(gpu, dict) and isinstance(gpu.get("temp_c"), (int, float)):
            temp_c = float(gpu["temp_c"])
            if temp_c >= GPU_TEMP_CRIT_C:
                triggered.append(
                    {
                        "event_type": "gpu_temp",
                        "severity": "critical",
                        "dedup_key": "gpu_temp",
                        "title": f"Критическая температура GPU: {temp_c:.0f} °C",
                        "details": f"{gpu.get('name', 'GPU')}: {temp_c:.1f} °C (VRAM {gpu.get('vram_used_mb', 0):.0f}/{gpu.get('vram_total_mb', 0):.0f} МБ). Проверьте охлаждение.",
                    }
                )
            elif temp_c >= GPU_TEMP_WARN_C:
                triggered.append(
                    {
                        "event_type": "gpu_temp",
                        "severity": "warn",
                        "dedup_key": "gpu_temp",
                        "title": f"Повышенная температура GPU: {temp_c:.0f} °C",
                        "details": f"{gpu.get('name', 'GPU')}: {temp_c:.1f} °C (загрузка {gpu.get('util_percent', 0):.0f}%).",
                    }
                )
            else:
                ok_keys.append("gpu_temp")

        sysinfo = health.get("sysinfo") if isinstance(health.get("sysinfo"), dict) else {}

        # 2. RAM
        ram = sysinfo.get("ram")
        if isinstance(ram, dict) and isinstance(ram.get("percent"), (int, float)):
            pct = float(ram["percent"])
            if pct >= RAM_CRIT_PCT:
                triggered.append(
                    {
                        "event_type": "ram_high",
                        "severity": "critical",
                        "dedup_key": "ram_high",
                        "title": f"Память RAM почти заполнена: {pct:.0f}%",
                        "details": f"Занято {ram.get('used_gb')} из {ram.get('total_gb')} ГБ (свободно {ram.get('avail_gb')} ГБ). Закройте лишние вкладки или приложения.",
                    }
                )
            elif pct >= RAM_WARN_PCT:
                triggered.append(
                    {
                        "event_type": "ram_high",
                        "severity": "warn",
                        "dedup_key": "ram_high",
                        "title": f"Высокая загрузка RAM: {pct:.0f}%",
                        "details": f"Занято {ram.get('used_gb')} из {ram.get('total_gb')} ГБ (свободно {ram.get('avail_gb')} ГБ).",
                    }
                )
            else:
                ok_keys.append("ram_high")

        # 3. Диск C:
        disks = sysinfo.get("disks") if isinstance(sysinfo.get("disks"), list) else []
        disk_c = None
        for d in disks:
            if isinstance(d, dict) and str(d.get("drive", "")).upper().startswith("C:"):
                disk_c = d
                break
        if disk_c is not None and isinstance(disk_c.get("free_gb"), (int, float)):
            free_gb = float(disk_c["free_gb"])
            if free_gb < DISK_C_CRIT_GB:
                triggered.append(
                    {
                        "event_type": "disk_c_low",
                        "severity": "critical",
                        "dedup_key": "disk_c_low",
                        "title": f"Критически мало места на диске C: ({free_gb:.1f} ГБ)",
                        "details": f"На системном диске C: осталось {free_gb:.1f} из {disk_c.get('total_gb')} ГБ.",
                    }
                )
            elif free_gb < DISK_C_WARN_GB:
                triggered.append(
                    {
                        "event_type": "disk_c_low",
                        "severity": "warn",
                        "dedup_key": "disk_c_low",
                        "title": f"Мало места на диске C: ({free_gb:.1f} ГБ)",
                        "details": f"На системном диске C: осталось {free_gb:.1f} из {disk_c.get('total_gb')} ГБ.",
                    }
                )
            else:
                ok_keys.append("disk_c_low")

    # 4. %TEMP%
    if isinstance(temp_summary, dict) and isinstance(temp_summary.get("size_mb"), (int, float)):
        size_mb = float(temp_summary["size_mb"])
        if size_mb >= TEMP_WARN_MB:
            triggered.append(
                {
                    "event_type": "temp_large",
                    "severity": "warn",
                    "dedup_key": "temp_large",
                    "title": f"Накопились временные файлы: {size_mb:.0f} МБ в %TEMP%",
                    "details": f"Папка {temp_summary.get('path', '%TEMP%')}: {size_mb:.0f} МБ ({temp_summary.get('files', 0)} файлов).",
                }
            )
        else:
            ok_keys.append("temp_large")

    # 5. Игры-призраки (тихий режим: при 0 — полная тишина и автоснятие старой тревоги)
    if isinstance(ghost_info, dict):
        ghosts = ghost_info.get("ghosts") if isinstance(ghost_info.get("ghosts"), list) else []
        if ghosts:
            names = [str(g.get("name", "Без имени")) for g in ghosts[:5] if isinstance(g, dict)]
            more = f" и ещё {len(ghosts) - 5}" if len(ghosts) > 5 else ""
            names_str = ", ".join(names) + more
            triggered.append(
                {
                    "event_type": "ghost_apps",
                    "severity": "warn",
                    "dedup_key": "ghost_apps",
                    "title": f"Найдены игры/приложения-призраки ({len(ghosts)})",
                    "details": f"Удалённые программы остались в списке Windows: {names_str}. Безопасная очистка с .reg-бэкапом доступна на вкладке «ПК и порядок».",
                }
            )
        else:
            ok_keys.append("ghost_apps")

    return triggered, ok_keys


class GuardianService:
    """Фоновый сервис «Хранителя дома», живущий внутри процесса web.py."""

    def __init__(
        self,
        *,
        db_paths_provider: Callable[[], tuple[Path, Path | None]] | None = None,
        health_collector: Callable[[], dict[str, object]] = collect_light_health,
        temp_collector: Callable[[], dict[str, object]] = pc_diag.get_temp_dir_summary,
        ghosts_collector: Callable[[], dict[str, object]] = collect_ghost_apps_only,
        toast_sender: Callable[[str, str], bool] = send_windows_toast,
        cooldown_minutes: int = ALERT_COOLDOWN_MINUTES,
    ) -> None:
        self._db_paths_provider = db_paths_provider
        self._health_collector = health_collector
        self._temp_collector = temp_collector
        self._ghosts_collector = ghosts_collector
        self._toast_sender = toast_sender
        self._cooldown_minutes = cooldown_minutes

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._last_health: dict[str, object] | None = None
        self._last_temp: dict[str, object] | None = None
        self._last_ghosts: dict[str, object] | None = None
        self._last_health_ts: float = 0.0
        self._last_temp_ts: float = 0.0
        self._last_ghosts_ts: float = 0.0
        self._last_prune_ts: float = 0.0
        self._last_toast_sent_at: str = ""

    def _get_db_paths(self) -> tuple[Path, Path | None]:
        if self._db_paths_provider is not None:
            return self._db_paths_provider()
        return memory_store.DEFAULT_DB_FILE, memory_store.LEGACY_JSON_FILE

    def get_settings(self) -> dict[str, bool]:
        db_path, legacy = self._get_db_paths()
        enabled_raw = memory_store.get_meta_value(META_KEY_ENABLED, "1", db_path=db_path, legacy_json=legacy)
        toast_raw = memory_store.get_meta_value(META_KEY_TOAST, "1", db_path=db_path, legacy_json=legacy)
        return {
            "enabled": enabled_raw != "0",
            "toast_enabled": toast_raw != "0",
        }

    def update_settings(
        self,
        *,
        enabled: bool | None = None,
        toast_enabled: bool | None = None,
    ) -> dict[str, bool]:
        db_path, legacy = self._get_db_paths()
        if enabled is not None:
            memory_store.set_meta_value(META_KEY_ENABLED, "1" if enabled else "0", db_path=db_path, legacy_json=legacy)
        if toast_enabled is not None:
            memory_store.set_meta_value(META_KEY_TOAST, "1" if toast_enabled else "0", db_path=db_path, legacy_json=legacy)
        return self.get_settings()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="qwen-guardian", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _current_intervals(self, on_battery: bool) -> tuple[int, int, int]:
        if on_battery:
            return HEALTH_INTERVAL_BATTERY_SEC, TEMP_INTERVAL_BATTERY_SEC, GHOSTS_INTERVAL_BATTERY_SEC
        return HEALTH_INTERVAL_AC_SEC, TEMP_INTERVAL_AC_SEC, GHOSTS_INTERVAL_AC_SEC

    def _loop(self) -> None:
        # Первая лёгкая проверка спустя пару секунд после старта, чтобы не тормозить открытие UI
        if self._stop_event.wait(2.0):
            return
        while not self._stop_event.is_set():
            try:
                settings = self.get_settings()
                if settings["enabled"]:
                    now = time.monotonic()
                    on_battery = bool((self._last_health or {}).get("power", {}).get("on_battery", False)) if isinstance(self._last_health, dict) else False
                    h_int, t_int, g_int = self._current_intervals(on_battery)

                    need_health = (self._last_health_ts == 0.0) or ((now - self._last_health_ts) >= h_int)
                    need_temp = (self._last_temp_ts == 0.0) or ((now - self._last_temp_ts) >= t_int)
                    need_ghosts = (self._last_ghosts_ts == 0.0) or ((now - self._last_ghosts_ts) >= g_int)

                    if need_health or need_temp or need_ghosts:
                        self.run_check_now(
                            include_health=need_health,
                            include_temp=need_temp,
                            include_ghosts=need_ghosts,
                            notify=True,
                        )
                    if (self._last_prune_ts == 0.0) or ((now - self._last_prune_ts) >= PRUNE_INTERVAL_SEC):
                        db_path, legacy = self._get_db_paths()
                        memory_store.prune_observability(db_path=db_path, legacy_json=legacy)
                        self._last_prune_ts = now
            except Exception:
                pass
            self._stop_event.wait(TICK_SLEEP_SEC)

    def run_check_now(
        self,
        *,
        include_health: bool = True,
        include_temp: bool = True,
        include_ghosts: bool = True,
        notify: bool = True,
    ) -> dict[str, object]:
        """Выполняет синхронную проверку выбранных подсистем, обновляет SQLite и при необходимости шлёт Toast."""
        now = time.monotonic()
        health = self._health_collector() if include_health else None
        temp = self._temp_collector() if include_temp else None
        ghosts = self._ghosts_collector() if include_ghosts else None

        with self._lock:
            if health is not None:
                self._last_health = health
                self._last_health_ts = now
            if temp is not None:
                self._last_temp = temp
                self._last_temp_ts = now
            if ghosts is not None:
                self._last_ghosts = ghosts
                self._last_ghosts_ts = now

        triggered, ok_keys = evaluate_checks(health=health, temp_summary=temp, ghost_info=ghosts)
        db_path, legacy = self._get_db_paths()
        settings = self.get_settings()

        for key in ok_keys:
            memory_store.resolve_guardian_events(key, db_path=db_path, legacy_json=legacy)

        notified_events: list[dict[str, object]] = []
        for ev in triggered:
            saved, should_notify = memory_store.record_guardian_event(
                event_type=ev["event_type"],
                dedup_key=ev["dedup_key"],
                title=ev["title"],
                details=ev["details"],
                severity=ev["severity"],
                cooldown_minutes=self._cooldown_minutes,
                db_path=db_path,
                legacy_json=legacy,
            )
            if should_notify and notify and settings["toast_enabled"] and ev["severity"] in ("warn", "critical"):
                notified_events.append(saved)

        if notified_events:
            if len(notified_events) == 1:
                ev0 = notified_events[0]
                sent = self._toast_sender(
                    f"Qwen Agent · {ev0['title']}",
                    str(ev0.get("details") or ev0["title"]),
                )
            else:
                titles = "; ".join(str(e["title"]) for e in notified_events[:3])
                sent = self._toast_sender(
                    f"Qwen Agent · Внимание ({len(notified_events)})",
                    titles,
                )
            if sent:
                with self._lock:
                    self._last_toast_sent_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        status = self.get_status()
        status["newly_notified"] = len(notified_events)
        return status

    def refresh_ghosts_from_audit(self, audit: dict[str, object] | None = None) -> dict[str, object]:
        """Обновляет кэш призраков после ручной проверки или безопасного удаления."""
        if isinstance(audit, dict):
            all_apps = audit.get("apps") if isinstance(audit.get("apps"), list) else []
            ghosts = [a for a in all_apps if isinstance(a, dict) and a.get("status") == "ghost"]
            ghost_info: dict[str, object] = {
                "timestamp": audit.get("timestamp") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ghost_count": len(ghosts),
                "ghosts": ghosts,
                "total_apps": len(all_apps),
                "is_admin": bool(audit.get("is_admin", False)),
            }
        else:
            ghost_info = self._ghosts_collector()

        with self._lock:
            self._last_ghosts = ghost_info
            self._last_ghosts_ts = time.monotonic()

        triggered, ok_keys = evaluate_checks(ghost_info=ghost_info)
        db_path, legacy = self._get_db_paths()
        for key in ok_keys:
            memory_store.resolve_guardian_events(key, db_path=db_path, legacy_json=legacy)
        for ev in triggered:
            memory_store.record_guardian_event(
                event_type=ev["event_type"],
                dedup_key=ev["dedup_key"],
                title=ev["title"],
                details=ev["details"],
                severity=ev["severity"],
                cooldown_minutes=self._cooldown_minutes,
                db_path=db_path,
                legacy_json=legacy,
            )
        return ghost_info

    def get_cached_ghosts(self, *, max_age_sec: int = GHOSTS_INTERVAL_AC_SEC, allow_collect: bool = True) -> dict[str, object]:
        """Возвращает свежий кэш призраков (используется Системным инженером в тихом режиме)."""
        now = time.monotonic()
        with self._lock:
            cached = self._last_ghosts
            age = now - self._last_ghosts_ts if self._last_ghosts_ts > 0 else float("inf")
        if cached is not None and age <= max_age_sec:
            return cached
        if allow_collect:
            return self.refresh_ghosts_from_audit(None)
        return {"timestamp": "", "ghost_count": 0, "ghosts": [], "total_apps": 0, "is_admin": False}

    def get_status(self) -> dict[str, object]:
        db_path, legacy = self._get_db_paths()
        settings = self.get_settings()
        active_alerts = memory_store.list_guardian_events(only_active=True, limit=20, db_path=db_path, legacy_json=legacy)
        unacked_alerts = [a for a in active_alerts if not a["acknowledged"]]
        with self._lock:
            health = self._last_health
            temp = self._last_temp
            ghosts = self._last_ghosts
            running = bool(self._thread is not None and self._thread.is_alive())
            last_toast = self._last_toast_sent_at

        power = health.get("power") if isinstance(health, dict) and isinstance(health.get("power"), dict) else get_power_status()
        on_battery = bool(power.get("on_battery", False))
        h_int, t_int, g_int = self._current_intervals(on_battery)
        ghost_list = ghosts.get("ghosts") if isinstance(ghosts, dict) and isinstance(ghosts.get("ghosts"), list) else []

        return {
            "running": running,
            "enabled": settings["enabled"],
            "toast_enabled": settings["toast_enabled"],
            "power": power,
            "intervals_min": {
                "health": h_int // 60,
                "temp": t_int // 60,
                "ghosts": g_int // 60,
            },
            "last_health": health,
            "last_temp": temp,
            "ghosts": ghost_list,
            "ghost_count": len(ghost_list),
            "ghosts_checked_at": ghosts.get("timestamp", "") if isinstance(ghosts, dict) else "",
            "is_admin": bool(ghosts.get("is_admin", False)) if isinstance(ghosts, dict) else apps_audit.is_user_admin(),
            "active_alerts": active_alerts,
            "unacked_alerts": unacked_alerts,
            "active_count": len(active_alerts),
            "unacked_count": len(unacked_alerts),
            "last_toast_sent_at": last_toast,
        }


def format_silent_ghosts_notice(ghost_info: dict[str, object] | None) -> str:
    """
    Тихий режим игр-призраков для чата:
    - Если призраков 0 -> возвращает пустую строку (даже не упоминаем!).
    - Если >= 1 -> формирует понятное проактивное предупреждение с предложением удаления.
    """
    if not isinstance(ghost_info, dict):
        return ""
    ghosts = ghost_info.get("ghosts")
    if not isinstance(ghosts, list) or not ghosts:
        return ""
    lines = [f"Обнаружены игры/приложения-призраки ({len(ghosts)}):"]
    for g in ghosts[:8]:
        if not isinstance(g, dict):
            continue
        size = g.get("size_gb")
        size_txt = f" — указано {size} ГБ" if isinstance(size, (int, float)) and size > 0 else ""
        lines.append(f"  ! {g.get('name', 'Без имени')}{size_txt} ({g.get('reason', 'папка отсутствует на диске')})")
    if len(ghosts) > 8:
        lines.append(f"  ... и ещё {len(ghosts) - 8}")
    lines.append("Предложение: их можно безопасно удалить с автоматическим .reg-бэкапом на вкладке «ПК и порядок».")
    return "\n".join(lines)
