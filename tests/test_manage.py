"""覆盖运维边界与发布回滚，不启动或终止真实服务。"""

from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

import core.runtime.manage as manage
from core.runtime.runtime_config import load_environment


class ProcessIdentityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("/tmp/quant-test-project")
        self.specs = manage.services(self.root)

    def test_internal_service_entry_is_current_and_same_checkout_root_is_legacy(self):
        spec = self.specs["auth"]
        path = "core/runtime/entrypoints/auth_service.py"
        self.assertEqual(spec.script, self.root / path)
        self.assertIn(str(spec.script), spec.command)
        command = f"python3 -u {path} --port 8890"
        self.assertTrue(manage.matches_process(spec, command, self.root, allow_legacy=False))
        self.assertFalse(manage.matches_process(spec, command, Path("/tmp/other")))
        for legacy_path in ("auth_service.py", str(self.root / "auth_service.py")):
            legacy = f"python3 -u {legacy_path} --port 8890"
            self.assertTrue(manage.matches_process(spec, legacy, self.root))
            self.assertFalse(manage.matches_process(spec, legacy, self.root, allow_legacy=False))
        self.assertFalse(manage.matches_process(
            spec, "python3 -u /tmp/other/auth_service.py --port 8890", self.root))

    def test_accepts_relative_project_python_entry(self):
        self.assertTrue(manage.matches_process(
            self.specs["auth"], "python3 -u auth_service.py --port 8890", self.root))

    def test_rejects_same_script_in_another_project(self):
        self.assertFalse(manage.matches_process(
            self.specs["auth"], "python3 auth_service.py --port 8890", Path("/tmp/other")))

    def test_rejects_script_mentioned_as_argument(self):
        self.assertFalse(manage.matches_process(
            self.specs["auth"], "python3 test.py auth_service.py", self.root))
        self.assertFalse(manage.matches_process(
            self.specs["auth"], "zsh -c 'python3 auth_service.py'", self.root))

    def test_accepts_both_freqtrade_entry_styles(self):
        bot = self.root / "bot"
        spec = self.specs["api"]
        self.assertTrue(manage.matches_process(spec,
            "python -m freqtrade trade --config user_data/config_trend_live.json", bot))
        self.assertTrue(manage.matches_process(spec,
            "python /tmp/quant-test-project/bot/.venv/bin/freqtrade trade "
            "--config user_data/config_trend_live.json", bot))

    def test_rejects_other_freqtrade_mode_or_config(self):
        bot = self.root / "bot"
        spec = self.specs["api"]
        self.assertFalse(manage.matches_process(spec,
            "python -m freqtrade webserver --config user_data/config_trend_live.json", bot))
        self.assertFalse(manage.matches_process(spec,
            "python -m freqtrade trade --config user_data/other.json", bot))

    def test_model_processes_are_never_managed(self):
        for command in ("python auto_research_daemon.py", "python auto_iterate.py --daemon",
                        "python refresh_research.py --daemon", "python monitor.py --daemon"):
            for spec in self.specs.values():
                self.assertFalse(manage.matches_process(spec, command, self.root))
                self.assertFalse(manage.matches_process(spec, command, self.root / "bot"))
        self.assertEqual(set(self.specs),
                         {"auth", "web", "api", "webserver", "sync", "market", "market-trx",
                          "market-spot", "market-breadth", "market-live", "strategy-lab",
                          "spot-basis", "integrity"})

    def test_spot_collector_has_isolated_database_stream_configuration(self):
        spec = self.specs["market-spot"]
        self.assertEqual(spec.stream_market, "spot")
        self.assertEqual(spec.stream_pairs, ("BTCUSDT", "ETHUSDT", "TRXUSDT"))
        self.assertEqual(spec.stream_kline_intervals, ("1m", "5m"))
        self.assertEqual(spec.stream_spool_dir,
                         self.root / "database/runtime/spot/market_spool")
        self.assertEqual(spec.stream_status_document, "market_stream_spot_status.json")
        self.assertIn(("--kline-intervals", "1m,5m"),
                      tuple(zip(spec.command, spec.command[1:])))

    def test_spot_collector_process_identity_checks_market_and_configuration(self):
        spec = self.specs["market-spot"]
        arguments = ["--market", "spot", "--pairs", "BTC/USDT,ETH/USDT,TRX/USDT",
                     "--kline-intervals", "1m,5m", "--spool-dir",
                     str(spec.stream_spool_dir), "--status-document-key",
                     spec.stream_status_document]
        self.assertTrue(manage.matches_stream_arguments(spec, arguments, self.root))

        for option, wrong_value in (("--market", "futures"),
                                    ("--pairs", "BTC/USDT,ETH/USDT"),
                                    ("--kline-intervals", "5m"),
                                    ("--spool-dir", str(self.root / "database/runtime/market_spool")),
                                    ("--status-document-key", "market_stream_status.json")):
            changed = list(arguments)
            changed[changed.index(option) + 1] = wrong_value
            self.assertFalse(manage.matches_stream_arguments(spec, changed, self.root), option)

    def test_breadth_collector_is_opt_in_and_uses_lower_timeframes(self):
        spec = self.specs["market-breadth"]
        self.assertEqual(spec.enable_env, "QUANT_BREADTH_STREAM_ENABLED")
        self.assertEqual(spec.stream_market, "futures")
        self.assertEqual(len(spec.stream_pairs), 17)
        self.assertIn("SOLUSDT", spec.stream_pairs)
        self.assertNotIn("BTCUSDT", spec.stream_pairs)
        self.assertEqual(spec.stream_kline_intervals, ("1m", "5m"))
        self.assertIn("--kline-intervals", spec.command)
        self.assertEqual(spec.command[spec.command.index("--kline-intervals") + 1], "1m,5m")

    def test_breadth_collector_process_identity_checks_full_allowlist(self):
        spec = self.specs["market-breadth"]
        arguments = list(spec.command[3:])
        self.assertTrue(manage.matches_stream_arguments(spec, arguments, self.root))
        changed = list(arguments)
        pairs_index = changed.index("--pairs") + 1
        changed[pairs_index] = changed[pairs_index].replace("SOL/USDT", "SOL/USDC")
        self.assertFalse(manage.matches_stream_arguments(spec, changed, self.root))

    def test_integrity_service_checks_native_timeframes_by_default(self):
        command = self.specs["integrity"].command
        self.assertEqual(
            [command[index + 1] for index, value in enumerate(command)
             if value == "--timeframe"],
            ["5m", "15m", "1h", "1d"],
        )
        self.assertEqual(sum(value == "--pair" for value in command), 20)

    def test_breadth_collector_requires_explicit_enablement(self):
        spec = self.specs["market-breadth"]
        with patch("core.runtime.manage.find_processes", return_value=[]), \
             patch("core.runtime.manage.subprocess.Popen") as spawn, \
             patch.dict("os.environ", {"QUANT_BREADTH_STREAM_ENABLED": "false"}, clear=False):
            self.assertTrue(manage.start_service(spec, self.root))
        spawn.assert_not_called()

    def test_start_reuses_existing_service(self):
        with patch("core.runtime.manage.find_processes", return_value=[42]), \
             patch("core.runtime.manage.health", return_value="HTTP 200"), \
             patch("core.runtime.manage.subprocess.Popen") as spawn:
            self.assertTrue(manage.start_service(self.specs["auth"], self.root))
            spawn.assert_not_called()

    def test_start_refuses_when_no_registered_port_is_free(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            spec = manage.services(root)["auth"]
            spec.script.parent.mkdir(parents=True)
            spec.script.touch()
            with patch("core.runtime.manage.find_processes", return_value=[]), \
                 patch("core.runtime.local_service_ports.managed_ports_required", return_value=True), \
                 patch("core.runtime.local_service_ports.registered_ports", return_value={8890, 8891}), \
                 patch("core.runtime.local_service_ports.listeners", return_value={}), \
                 patch("core.runtime.local_service_ports.bind_busy", return_value=True), \
                 patch("core.runtime.manage._spawn_service") as spawn:
                with self.assertRaisesRegex(RuntimeError, "其他进程"):
                    manage.start_service(spec, root)
                spawn.assert_not_called()

    def test_stop_rechecks_identity_before_signal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            spec = manage.services(root)["auth"]
            with patch("core.runtime.manage.find_processes", return_value=[42]), \
                 patch("core.runtime.manage.process_commands", return_value={42: "python auth_service.py"}), \
                 patch("core.runtime.manage.process_cwd", return_value=Path("/tmp/other-project")), \
                 patch("core.runtime.manage.os.kill") as kill:
                self.assertTrue(manage.stop_service(spec, root))
                kill.assert_not_called()


class FrontendDeploymentTests(unittest.TestCase):
    def prepare(self, root):
        dist = root / "vben/apps/web-antd/dist"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("new page", encoding="utf-8")
        (dist / "_app-config-test.js").write_text(
            'window.config={"VITE_GLOB_API_URL":"/api","other":"kept"}', encoding="utf-8")
        live = root / "web"
        live.mkdir()
        (live / "index.html").write_text("old page", encoding="utf-8")
        return dist, live

    def test_deployment_preserves_old_version_and_updates_runtime_api(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _dist, live = self.prepare(root)
            backup = manage.deploy_frontend(root, "http://127.0.0.1:8890/api")
            self.assertEqual((live / "index.html").read_text(), "new page")
            self.assertIsNotNone(backup)
            self.assertEqual((backup / "index.html").read_text(), "old page")
            self.assertIn('"VITE_GLOB_API_URL":"http://127.0.0.1:8890/api"',
                          (live / "_app-config-test.js").read_text())
            self.assertIn('"other":"kept"', (live / "_app-config-test.js").read_text())

    def test_deployment_defaults_to_same_origin_for_an_old_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist, live = self.prepare(root)
            filename = "_app-config-test.js"
            (dist / filename).write_text(
                'window.config={"VITE_GLOB_API_URL":"http://127.0.0.1:8890/api"}', encoding="utf-8")
            with patch.dict("os.environ", {}, clear=True):
                manage.deploy_frontend(root)
            self.assertIn('"VITE_GLOB_API_URL":"/api"', (live / filename).read_text())

    def test_invalid_artifact_never_replaces_live(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist, live = self.prepare(root)
            (dist / "_app-config-test.js").unlink()
            with self.assertRaisesRegex(RuntimeError, "缺少运行时配置"):
                manage.deploy_frontend(root)
            self.assertEqual((live / "index.html").read_text(), "old page")
            self.assertEqual(list(root.glob(".web-stage-*")), [])

    def test_failed_directory_switch_restores_previous_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _dist, live = self.prepare(root)
            original_rename = Path.rename

            def fail_stage_rename(path, destination):
                if path.name.startswith(".web-stage-"):
                    raise OSError("模拟新产物发布失败")
                return original_rename(path, destination)

            with patch.object(Path, "rename", fail_stage_rename):
                with self.assertRaisesRegex(OSError, "发布失败"):
                    manage.deploy_frontend(root)
            self.assertEqual((live / "index.html").read_text(), "old page")
            self.assertEqual(list(root.glob(".web-stage-*")), [])


class RuntimeEnvironmentTests(unittest.TestCase):
    def test_dotenv_does_not_override_existing_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".env").write_text("QUANT_TEST_ONE=file\nQUANT_TEST_TWO=file\n")
            with patch.dict("os.environ", {"QUANT_TEST_ONE": "terminal"}, clear=True):
                self.assertEqual(load_environment(root), root.resolve())
                import os
                self.assertEqual(os.environ["QUANT_TEST_ONE"], "terminal")
                self.assertEqual(os.environ["QUANT_TEST_TWO"], "file")

    def test_command_log_redacts_secrets_without_changing_subprocess_arguments(self):
        command = ["python", "data_sync.py", "--dsn", "private-connection-string",
                   "--token=private-token"]
        output = StringIO()
        with patch("core.runtime.manage.subprocess.run") as run, redirect_stdout(output):
            manage.run_command(command)
        self.assertNotIn("private-connection-string", output.getvalue())
        self.assertNotIn("private-token", output.getvalue())
        run.assert_called_once_with(command, cwd=manage.ROOT, check=True)

    def test_shot_cli_does_not_log_passthrough_arguments(self):
        extras = ["/profile?token=synthetic-route-marker", "--fe",
                  "http://127.0.0.1:8999/synthetic-origin-marker", "--out", "/tmp/synthetic-output-marker"]
        output = StringIO()
        with (patch("core.runtime.manage.load_environment"), patch("core.runtime.manage.subprocess.run") as run,
              redirect_stdout(output)):
            self.assertEqual(manage.main(["shot", *extras]), 0)
        run.assert_called_once_with([sys.executable, "-m", "tools.shot", *extras],
                                    cwd=manage.ROOT, check=True)
        for marker in ("synthetic-route-marker", "synthetic-origin-marker", "synthetic-output-marker"):
            self.assertNotIn(marker, output.getvalue())
        self.assertIn("执行：前端截图", output.getvalue())


class PrivateConfigTests(unittest.TestCase):
    def prepare(self, root):
        directory = root / "bot/config_examples"
        directory.mkdir(parents=True)
        for name in ("config_trend_live", "config_trend_webserver", "config_dashboard"):
            (directory / f"{name}.example.json").write_text(
                json.dumps({"dry_run": False, "api_server": {"listen_port": 8889}}))

    def test_generated_configs_share_credentials_and_are_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.prepare(root)
            output = StringIO()
            with redirect_stdout(output):
                manage.initialize_configs(root)
            files = sorted((root / "bot/user_data").glob("*.json"))
            self.assertEqual(len(files), 3)
            configs = [json.loads(file.read_text()) for file in files]
            for file, config in zip(files, configs):
                self.assertTrue(config["dry_run"])
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(config["api_server"]["password"],
                                 configs[0]["api_server"]["password"])
                self.assertNotIn(config["api_server"]["password"], output.getvalue())

    def test_existing_config_prevents_any_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.prepare(root)
            directory = root / "bot/user_data"
            directory.mkdir()
            existing = directory / "config_trend_live.json"
            existing.write_text("existing")
            with self.assertRaisesRegex(RuntimeError, "拒绝覆盖"):
                manage.initialize_configs(root)
            self.assertEqual(existing.read_text(), "existing")
            self.assertEqual(len(list(directory.iterdir())), 1)


class PostgresOperationsTests(unittest.TestCase):
    def initialized(self, root):
        cluster = root / "database/runtime/postgres"
        cluster.mkdir(parents=True)
        (cluster / "PG_VERSION").write_text("17")
        return cluster

    def test_initialize_refuses_existing_environment_or_cluster(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = root / ".env"
            environment.write_text("existing")
            with patch("core.runtime.manage.run_command") as run:
                with self.assertRaisesRegex(RuntimeError, "拒绝覆盖"):
                    manage.postgres_initialize(root)
                run.assert_not_called()
            environment.unlink()
            cluster = self.initialized(root)
            with patch("core.runtime.manage.run_command") as run:
                with self.assertRaisesRegex(RuntimeError, "拒绝初始化"):
                    manage.postgres_initialize(root)
                run.assert_not_called()
            self.assertEqual((cluster / "PG_VERSION").read_text(), "17")

    def test_symlink_cluster_is_never_managed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            external = root / "unrelated"
            external.mkdir()
            runtime = root / "database/runtime"
            runtime.mkdir(parents=True)
            (runtime / "postgres").symlink_to(external, target_is_directory=True)
            with patch("core.runtime.manage.run_command") as run:
                with self.assertRaisesRegex(RuntimeError, "符号链接"):
                    manage.postgres_start(root)
                run.assert_not_called()

    def test_start_and_stop_target_project_cluster_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cluster = self.initialized(root)
            with patch("core.runtime.manage.postgres_running", return_value=False), \
                 patch("core.runtime.manage.port_busy", return_value=False), \
                 patch("core.runtime.manage.postgres_binary", return_value="/pg/bin/pg_ctl"), \
                 patch("core.runtime.manage.run_command") as run:
                manage.postgres_start(root)
                self.assertEqual(run.call_args.args[0][:3], ["/pg/bin/pg_ctl", "-D", str(cluster)])
                self.assertEqual(run.call_args.args[0][-1], "start")
            with patch("core.runtime.manage.postgres_running", return_value=True), \
                 patch("core.runtime.manage.postgres_binary", return_value="/pg/bin/pg_ctl"), \
                 patch("core.runtime.manage.run_command") as run:
                manage.postgres_stop(root)
                self.assertEqual(run.call_args.args[0],
                    ["/pg/bin/pg_ctl", "-D", str(cluster), "-m", "fast", "-w", "-t", "30", "stop"])

    def test_start_rejects_unrelated_port_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.initialized(root)
            with patch("core.runtime.manage.postgres_running", return_value=False), \
                 patch("core.runtime.manage.port_busy", return_value=True), patch("core.runtime.manage.run_command") as run:
                with self.assertRaisesRegex(RuntimeError, "其他服务"):
                    manage.postgres_start(root)
                run.assert_not_called()

    def test_automatic_start_requires_local_dsn_and_owned_cluster(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.initialized(root)
            for dsn in ("postgresql://example.org:5433/db", "postgresql://localhost:5432/db",
                        "postgresql://localhost.evil:5433/db", "not a connection string",
                        "host=localhost hostaddr=203.0.113.1 port=5433 dbname=db"):
                with self.subTest(dsn=dsn), patch.dict(os.environ, {"QUANT_DATABASE_URL": dsn}), \
                     patch("core.runtime.manage.postgres_start") as start:
                    manage.ensure_local_postgres(root)
                    start.assert_not_called()
            with patch.dict(os.environ, {"QUANT_DATABASE_URL": "postgresql://127.0.0.1:5433/db"}), \
                 patch("core.runtime.manage.postgres_start") as start:
                manage.ensure_local_postgres(root)
                start.assert_called_once_with(root)

    def test_initialize_creates_private_credentials_and_separate_databases(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cluster = root / "database/runtime/postgres"
            connection = MagicMock()

            def initialize_files(_command, _cwd):
                (cluster / "PG_VERSION").write_text("17")
                (cluster / "postgresql.conf").write_text("# 默认配置\n")

            output = StringIO()
            with patch("core.runtime.manage.port_busy", return_value=False), \
                 patch("core.runtime.manage.postgres_binary", side_effect=lambda name: f"/pg/bin/{name}"), \
                 patch("core.runtime.manage.run_command", side_effect=initialize_files), \
                 patch("core.runtime.manage.postgres_start"), \
                 patch("core.runtime.manage.secrets.token_urlsafe", return_value="PRIVATE_DB_PASSWORD"), \
                 patch("psycopg.connect", return_value=connection), \
                 patch("core.runtime.manage.load_environment"), redirect_stdout(output):
                manage.postgres_initialize(root)
            self.assertEqual((root / ".env").stat().st_mode & 0o777, 0o600)
            self.assertEqual((cluster / "socket").stat().st_mode & 0o777, 0o700)
            config = (root / ".env").read_text()
            self.assertIn("/quant_terminal", config)
            self.assertIn("/quant_test", config)
            self.assertNotIn("PRIVATE_DB_PASSWORD", output.getvalue())
            self.assertEqual(connection.__enter__.return_value.execute.call_count, 3)

    def test_failed_initialization_cleans_only_new_cluster(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sentinel = root / "unrelated.txt"
            sentinel.write_text("preserved")
            with patch("core.runtime.manage.port_busy", return_value=False), \
                 patch("core.runtime.manage.postgres_binary", return_value="/pg/bin/initdb"), \
                 patch("core.runtime.manage.run_command", side_effect=subprocess.CalledProcessError(1, "initdb")):
                with self.assertRaisesRegex(RuntimeError, "初始化失败"):
                    manage.postgres_initialize(root)
            self.assertFalse((root / "database/runtime/postgres").exists())
            self.assertFalse((root / ".env").exists())
            self.assertEqual(sentinel.read_text(), "preserved")


if __name__ == "__main__":
    unittest.main()
