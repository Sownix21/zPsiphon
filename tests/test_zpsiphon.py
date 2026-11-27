"""Boot-selection, migration, and region regressions. Run with unittest discover."""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
loader = SourceFileLoader("zpsiphon", str(ROOT / "zpsiphon"))
app = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
sys.modules[loader.name] = app
loader.exec_module(app)


class ManagerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.paths = app.Paths(root / "core", root / "configs", root / "data", root / "logs",
                               root / "run", root / app.SERVICE_NAME, root / "token",
                               root / app.API_SERVICE_NAME, "/usr/local/bin/zpsiphon")
        self.paths.conf_dir.mkdir()
        for code in ("AUTO", "DE", "US", "EE"):
            self.add_config(code)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.stack.enter_context(patch.object(app, "build_paths", return_value=self.paths))
        self.stack.enter_context(patch.object(app, "require_root"))
        self.stack.enter_context(patch.object(app, "api_running_as_root", return_value=True))
        self.stack.enter_context(patch.object(app, "systemd_available", return_value=True))
        self.ctl = self.stack.enter_context(patch.object(app, "systemctl", return_value=CompletedProcess([], 0, "", "")))
        if os.name != "posix":
            # flock is Linux-specific. Exercise selection I/O and CLI/API logic on Windows.
            self.stack.enter_context(patch.object(app, "lifecycle_lock", side_effect=lambda _: contextlib.nullcontext()))
        self.live = set()
        self.stack.enter_context(patch.object(app, "running_pids", side_effect=lambda p, loc: [101] if loc.code in self.live else []))
        self.start = self.stack.enter_context(patch.object(app, "start_location", side_effect=self.launch))
        self.stack.enter_context(patch.object(app, "stop_location", side_effect=self.stop))

    def add_config(self, code):
        filename = f"psiphon.{code}.config"
        shutil.copyfile(ROOT / "configs" / filename, self.paths.conf_dir / filename)

    def launch(self, paths, loc):
        changed = loc.code not in self.live
        self.live.add(loc.code)
        return changed, loc.code

    def stop(self, paths, loc):
        changed = loc.code in self.live
        self.live.discard(loc.code)
        return changed, loc.code

    def cli(self, *args):
        self.assertEqual(app.main(list(args)), 0)

    def api(self, action, code):
        handler = Mock()
        handler.require_paths.return_value = self.paths
        app.ApiRequestHandler.endpoint_lifecycle(handler, action, code)
        return handler.send_json.call_args.args

    def test_reboot_and_shutdown_preserve_only_selected_locations(self):
        self.cli("start", "DE")
        self.cli("autostart", "on")
        self.assertEqual(self.api("restart", "US")[0], 200)
        self.api("stop", "DE")
        self.cli("start", "AUTO")
        self.add_config("BR")
        self.live.clear()
        shutil.rmtree(self.paths.run_dir, ignore_errors=True)
        self.cli("restore")
        self.assertEqual(self.live, {"AUTO", "US"})
        self.assertEqual(app.read_selection(self.paths), self.live)
        unit = self.paths.service_path.read_text()
        self.assertIn('ExecStart="/usr/local/bin/zpsiphon" restore', unit)
        self.assertIn("prepare-dirs", unit)
        self.assertNotIn("stop all", unit)
        self.assertNotIn("start all", unit)

    def test_all_empty_off_and_reenable(self):
        self.cli("start", "all")
        self.assertEqual(app.read_selection(self.paths), {"AUTO", "DE", "EE", "US"})
        self.cli("autostart", "on")
        self.cli("autostart", "off")
        self.assertEqual(self.live, app.read_selection(self.paths))
        self.live.clear()
        self.api("stop", "all")
        self.live.add("EE")  # A stray process must not replace a saved empty selection.
        self.cli("autostart", "on")
        self.live.clear()
        self.cli("restore")
        self.assertEqual(self.live, set())
        self.assertEqual(app.read_selection(self.paths), set())

    def test_first_upgrade_adopts_live_once_and_missing_configs_are_isolated(self):
        self.live.update(("US", "DE"))
        old = self.paths.service_path.with_name("xpsiphon.service")
        old.write_text("[Service]\nExecStart=/usr/local/bin/xpsiphon start all\n")
        self.cli("migrate-services")
        self.ctl.assert_any_call("disable", old.name, check=True)
        self.assertEqual(app.read_selection(self.paths), self.live)
        self.live.clear()
        (self.paths.conf_dir / "psiphon.DE.config").unlink()
        self.cli("restore")
        self.assertEqual(self.live, {"US"})
        self.assertEqual(app.read_selection(self.paths), {"US", "DE"})

    def test_failed_start_and_damaged_selection(self):
        def fail_de(paths, loc):
            if loc.code == "DE":
                raise RuntimeError("core exited")
            return self.launch(paths, loc)
        self.start.side_effect = fail_de
        status, body = self.api("start", "all")
        self.assertEqual(status, 500)
        self.assertFalse(body["ok"])
        self.assertEqual(app.read_selection(self.paths), {"AUTO", "EE", "US"})
        self.paths.selection_file.write_text("{")
        self.live.clear()
        self.assertEqual(app.main(["restore"]), 1)
        self.assertFalse(self.live)

    def test_api_migration_preserves_binding_token_and_boot_preference(self):
        old = self.paths.api_service_path.with_name("xpsiphon-api.service")
        old.write_text("ExecStart=/usr/local/bin/xpsiphon api serve --host 127.0.0.1 --port 8912\n")
        self.paths.api_token_file.write_text("existing-test-token")
        self.live.add("DE")
        def systemctl(action, *args, **kwargs):
            if action == "stop":
                self.live.clear()
            return CompletedProcess([], 0, "", "")
        self.ctl.side_effect = systemctl
        self.cli("migrate-services")
        unit = self.paths.api_service_path.read_text()
        self.assertIn("--host 127.0.0.1 --port 8912", unit)
        self.assertIn("prepare-dirs", unit)
        self.assertEqual(self.live, {"DE"})
        self.assertEqual(self.paths.api_token_file.read_text(), "existing-test-token")
        self.ctl.assert_any_call("disable", old.name, check=True)
        self.ctl.assert_any_call("enable", app.API_SERVICE_NAME, check=True)
        self.assertFalse(self.paths.service_path.exists())

    def test_latest_report_is_advisory(self):
        ee = app.location_map(self.paths)["EE"]
        self.assertEqual(app.region_status(ee, None), "Legacy")
        self.paths.log_dir.mkdir()
        for name, day, regions in [("US", 21, ["EE"]), ("AUTO", 22, ["US", "BR"])]:
            line = json.dumps({"noticeType": "AvailableEgressRegions", "data": {"regions": regions},
                               "timestamp": f"2026-11-{day}T00:00:00.000Z"})
            (self.paths.log_dir / f"psiphon.{name}.log").write_text(line + "\n{bad")
        self.assertEqual(app.region_status(ee, app.latest_region_notice(self.paths)), "Unlisted")
        status, body = self.api("start", "EE")
        self.assertEqual(status, 200)
        self.assertIn("warning", body["results"][0])
        self.assertEqual(self.live, {"EE"})


if __name__ == "__main__":
    unittest.main()
