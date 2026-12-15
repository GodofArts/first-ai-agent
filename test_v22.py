import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
import apps_audit


class TestAppsAuditClassification(unittest.TestCase):
    def test_south_park_ghost_and_size_anomaly(self) -> None:
        raw = {
            "scope": "HKLM32",
            "subkey": "{9D49448D}_dixen18_is1",
            "name": "South Park - The Fractured But whole",
            "publisher": "dixen18",
            "size_kb": 1392508928,  # ~1328 GB
            "install_location": r"C:\Games\South Park - The Fractured But whole\\",
            "uninstall_string": r'"C:\Games\South Park - The Fractured But whole\Uninstall\unins000.exe"',
            "display_icon": "",
            "system_component": None,
            "windows_installer": None,
            "parent_key_name": "",
        }
        existing = {"C:\\"}
        item = apps_audit.classify_app_entry(raw, system_disk_gb=454.6, path_exists_fn=lambda p: p in existing)
        self.assertEqual(item["status"], "ghost")
        self.assertTrue(item["can_clean"])
        self.assertTrue(item["size_anomaly"])
        self.assertTrue(item["requires_uac"])
        self.assertIn("WOW6432Node", item["full_reg_path"])

    def test_star_wars_live_folder_with_fake_size_is_not_ghost(self) -> None:
        raw = {
            "scope": "HKLM32",
            "subkey": "{7C9FFADE}_dixen18_is1",
            "name": "Star Wars Jedi Fallen Order",
            "publisher": "dixen18",
            "size_kb": 1837105152,  # ~1752 GB
            "install_location": r"C:\Games\Star Wars Jedi Fallen Order",
            "uninstall_string": r'"C:\Games\Star Wars Jedi Fallen Order\Uninstall\unins000.exe"',
            "display_icon": "",
        }
        existing = {"C:\\", r"C:\Games\Star Wars Jedi Fallen Order"}
        item = apps_audit.classify_app_entry(raw, system_disk_gb=454.6, path_exists_fn=lambda p: p in existing)
        self.assertEqual(item["status"], "anomaly")
        self.assertFalse(item["can_clean"])
        self.assertTrue(item["size_anomaly"])

    def test_adguard_package_cache_empty_install_location_is_protected(self) -> None:
        raw = {
            "scope": "HKLM32",
            "subkey": "{bd40a80d}",
            "name": "AdGuard",
            "publisher": "Adguard Software Limited",
            "size_kb": 120000,
            "install_location": "",
            "uninstall_string": r'"C:\ProgramData\Package Cache\{bd40a80d}\adGuardSetup.exe" /uninstall',
            "display_icon": "",
        }
        item = apps_audit.classify_app_entry(raw, system_disk_gb=454.6, path_exists_fn=lambda p: p == "C:\\")
        self.assertEqual(item["status"], "protected")
        self.assertFalse(item["can_clean"])

    def test_unplugged_external_drive_is_never_ghost(self) -> None:
        raw = {
            "scope": "HKLM32",
            "subkey": "ExternalGame_is1",
            "name": "Cyberpunk External",
            "publisher": "GOG.com",
            "size_kb": 70000000,
            "install_location": r"E:\Games\Cyberpunk",
            "uninstall_string": r'"E:\Games\Cyberpunk\unins000.exe"',
            "display_icon": "",
        }
        # Подключён только C:\, диск E:\ отсутствует
        item = apps_audit.classify_app_entry(raw, system_disk_gb=454.6, path_exists_fn=lambda p: p == "C:\\")
        self.assertEqual(item["status"], "external_drive")
        self.assertFalse(item["can_clean"])

    def test_protected_system_and_driver_entries(self) -> None:
        for raw in (
            {
                "scope": "HKLM64",
                "subkey": "NVDisplay",
                "name": "NVIDIA Graphics Driver",
                "publisher": "NVIDIA Corporation",
                "install_location": r"C:\NVIDIA\Deleted",
                "uninstall_string": r'"C:\NVIDIA\Deleted\setup.exe"',
            },
            {
                "scope": "HKLM64",
                "subkey": "{MSI-GUID}",
                "name": "Some MSI App",
                "publisher": "Vendor",
                "install_location": r"C:\Apps\Deleted",
                "uninstall_string": "MsiExec.exe /X{MSI-GUID}",
                "windows_installer": 1,
            },
        ):
            item = apps_audit.classify_app_entry(raw, system_disk_gb=454.6, path_exists_fn=lambda p: p == "C:\\")
            self.assertEqual(item["status"], "protected")
            self.assertFalse(item["can_clean"])


class TestAppsCleanupSafety(unittest.TestCase):
    def _sample_audit(self) -> dict[str, object]:
        raw_entries = [
            {
                "scope": "HKLM32",
                "subkey": "SouthPark_is1",
                "name": "South Park",
                "publisher": "dixen18",
                "size_kb": 1392508928,
                "install_location": r"C:\Games\South Park",
                "uninstall_string": r'"C:\Games\South Park\unins000.exe"',
            },
            {
                "scope": "HKCU",
                "subkey": "OldUserGame",
                "name": "Old User Game",
                "publisher": "Indie",
                "size_kb": 500000,
                "install_location": r"C:\Games\OldUserGame",
                "uninstall_string": r'"C:\Games\OldUserGame\unins.exe"',
            },
            {
                "scope": "HKLM32",
                "subkey": "StarWars_is1",
                "name": "Star Wars Live",
                "publisher": "dixen18",
                "size_kb": 1837105152,
                "install_location": r"C:\Games\Star Wars Live",
                "uninstall_string": r'"C:\Games\Star Wars Live\unins000.exe"',
            },
        ]
        existing = {"C:\\", r"C:\Games\Star Wars Live"}
        return apps_audit.collect_apps_audit(
            raw_entries=raw_entries,
            system_disk_gb=454.6,
            path_exists_fn=lambda p: p in existing,
        )

    def test_preview_rejects_injections_and_live_apps(self) -> None:
        audit = self._sample_audit()
        prev = apps_audit.preview_ghost_cleanup(
            [
                "HKLM32::SouthPark_is1",
                "HKLM32::StarWars_is1",
                r"HKLM32::..\Windows",
                "UNKNOWN::Foo",
            ],
            audit=audit,
        )
        self.assertTrue(prev["ok"])
        self.assertEqual(prev["approved_count"], 1)
        self.assertEqual(prev["approved"][0]["id"], "HKLM32::SouthPark_is1")
        self.assertEqual(len(prev["rejected"]), 3)

    def test_preview_allows_forward_slash_in_registry_subkey_name(self) -> None:
        raw_entries = [
            {
                "scope": "HKLM32",
                "subkey": "Mount and Blade II Bannerlord WS v1.0.5 / BL v1.3.9_is1",
                "name": "Mount and Blade II Bannerlord",
                "publisher": "TaleWorlds Entertainment",
                "size_kb": 92204032,
                "install_location": r"C:\Games\Mount and Blade II Bannerlord\\",
                "uninstall_string": r'"C:\Games\Mount and Blade II Bannerlord\[Uninstall]\unins000.exe"',
            }
        ]
        audit = apps_audit.collect_apps_audit(
            raw_entries=raw_entries,
            system_disk_gb=454.6,
            path_exists_fn=lambda p: p == "C:\\",
        )
        app_id = "HKLM32::Mount and Blade II Bannerlord WS v1.0.5 / BL v1.3.9_is1"
        prev = apps_audit.preview_ghost_cleanup([app_id, r"HKLM32::Bad\Nested"], audit=audit)
        self.assertTrue(prev["ok"])
        self.assertEqual(prev["approved_count"], 1)
        self.assertEqual(prev["approved"][0]["id"], app_id)
        self.assertEqual(len(prev["rejected"]), 1)

    def test_execute_aborts_if_backup_fails(self) -> None:
        audit = self._sample_audit()
        delete_called = {"hkcu": False, "hklm": False}

        def fake_export_fail(_reg_path: str, _out: Path) -> tuple[bool, str]:
            return False, "mock export error"

        def fake_del_hkcu(_sub: str) -> tuple[bool, str]:
            delete_called["hkcu"] = True
            return True, ""

        def fake_del_hklm(_items: list[dict[str, object]], _dir: Path) -> dict[str, object]:
            delete_called["hklm"] = True
            return {"ok": True, "items": []}

        with tempfile.TemporaryDirectory() as tmp:
            res = apps_audit.execute_ghost_cleanup(
                ["HKLM32::SouthPark_is1", "HKCU::OldUserGame"],
                backups_root=Path(tmp) / "reg_backups",
                history_file=Path(tmp) / "history.json",
                export_fn=fake_export_fail,
                delete_hkcu_fn=fake_del_hkcu,
                delete_hklm_fn=fake_del_hklm,
                audit_fn=lambda: audit,
            )
            self.assertFalse(res["ok"])
            self.assertIn("ОТМЕНЕНА", str(res["error"]))
            self.assertFalse(delete_called["hkcu"])
            self.assertFalse(delete_called["hklm"])

    def test_execute_creates_backups_restore_bat_and_deletes_both_scopes(self) -> None:
        audit = self._sample_audit()
        deleted_hkcu: list[str] = []
        deleted_hklm: list[str] = []

        def fake_export_ok(reg_path: str, out: Path) -> tuple[bool, str]:
            out.write_text(f"Windows Registry Editor Version 5.00\n\n[{reg_path}]\n", encoding="utf-8")
            return True, ""

        def fake_del_hkcu(sub: str) -> tuple[bool, str]:
            deleted_hkcu.append(sub)
            return True, ""

        def fake_del_hklm(items: list[dict[str, object]], _dir: Path) -> dict[str, object]:
            out = []
            for it in items:
                deleted_hklm.append(str(it["subkey"]))
                out.append({"id": it["id"], "reg_path": it["full_reg_path"], "code": 0})
            return {"ok": True, "cancelled": False, "error": "", "items": out}

        with tempfile.TemporaryDirectory() as tmp:
            broot = Path(tmp) / "reg_backups"
            hfile = Path(tmp) / "history.json"
            res = apps_audit.execute_ghost_cleanup(
                ["HKLM32::SouthPark_is1", "HKCU::OldUserGame"],
                backups_root=broot,
                history_file=hfile,
                export_fn=fake_export_ok,
                delete_hkcu_fn=fake_del_hkcu,
                delete_hklm_fn=fake_del_hklm,
                audit_fn=lambda: audit,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["deleted_count"], 2)
            self.assertEqual(deleted_hkcu, ["OldUserGame"])
            self.assertEqual(deleted_hklm, ["SouthPark_is1"])
            backup_dir = Path(str(res["backup_dir"]))
            self.assertTrue((backup_dir / "restore_all.bat").exists())
            reg_files = list(backup_dir.glob("*.reg"))
            self.assertEqual(len(reg_files), 2)
            self.assertEqual(len(apps_audit.load_cleanup_history(hfile)), 1)


class TestAgentAppsIntegration(unittest.TestCase):
    def test_chat_has_readonly_apps_audit_and_no_registry_delete_tool(self) -> None:
        self.assertIn("apps_audit", agent.TOOLS)
        for name in agent.TOOLS:
            self.assertNotIn("delete", name)
            self.assertNotIn("clean", name)
            self.assertNotIn("reg", name)
        enum_actions = agent.ROUTER_JSON_SCHEMA["properties"]["action"]["enum"]
        self.assertIn("apps_audit", enum_actions)

    def test_rules_router_detects_apps_queries(self) -> None:
        self.assertEqual(agent.choose_action_rules("Проверь установленные приложения")[0], "apps_audit")
        self.assertEqual(agent.choose_action_rules("Почему South Park весит 1.3 ТБ?"), ("apps_audit", "South Park"))
        self.assertEqual(agent.choose_action_rules("Найди игры-призраки"), ("apps_audit", "призраки"))

    def test_advise_apps_offline_fallback(self) -> None:
        audit = apps_audit.collect_apps_audit(
            raw_entries=[
                {
                    "scope": "HKLM32",
                    "subkey": "SP",
                    "name": "South Park",
                    "publisher": "dixen18",
                    "size_kb": 1392508928,
                    "install_location": r"C:\Games\South Park",
                    "uninstall_string": r'"C:\Games\South Park\unins000.exe"',
                }
            ],
            system_disk_gb=454.6,
            path_exists_fn=lambda p: p == "C:\\",
        )
        with patch("agent.call_ollama", side_effect=OSError("offline")):
            res = agent.advise_apps_llm(audit)
            self.assertEqual(res["source"], "rules")
            self.assertIn("South Park", res["advice"])
            self.assertIn(".reg", res["advice"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
