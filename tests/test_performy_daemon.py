import importlib.machinery
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOADER = importlib.machinery.SourceFileLoader("performy_daemon", str(ROOT / "performy-daemon"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
performy = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = performy
LOADER.exec_module(performy)


class FakeRunner:
    def __init__(self):
        self.commands = []

    def run(self, argv):
        self.commands.append(list(argv))
        return True


class FailingRunner(FakeRunner):
    def run(self, argv):
        self.commands.append(list(argv))
        return False


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class PerformyDaemonTests(unittest.TestCase):
    def test_detects_online_external_supply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AC" / "type", "Mains\n")
            write(root / "AC" / "online", "1\n")
            write(root / "BAT0" / "type", "Battery\n")
            write(root / "BAT0" / "status", "Discharging\n")

            self.assertTrue(performy.detect_ac_online(root))

    def test_detects_battery_when_external_supply_is_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AC" / "type", "Mains\n")
            write(root / "AC" / "online", "0\n")

            self.assertFalse(performy.detect_ac_online(root))

    def test_detects_ac_from_battery_status_without_external_supply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "BAT0" / "type", "Battery\n")
            write(root / "BAT0" / "status", "Charging\n")

            self.assertTrue(performy.detect_ac_online(root))

    def test_battery_profile_order(self):
        config = performy.Config(gnome_settle_seconds=0)
        runner = FakeRunner()

        self.assertTrue(performy.apply_battery_profile(config, runner))

        self.assertEqual(
            runner.commands,
            [
                ["powerprofilesctl", "set", "power-saver"],
                ["cpupower", "-c", "all", "frequency-set", "-g", "powersave"],
                ["cpupower", "-c", "all", "frequency-set", "-d", "300MHz", "-u", "700MHz"],
            ],
        )

    def test_static_battery_profile_keeps_normal_floor_when_adaptive_disabled(self):
        config = performy.Config(gnome_settle_seconds=0, battery_adaptive=False)
        runner = FakeRunner()

        self.assertTrue(performy.apply_battery_profile(config, runner))

        self.assertEqual(
            runner.commands,
            [
                ["powerprofilesctl", "set", "power-saver"],
                ["cpupower", "-c", "all", "frequency-set", "-g", "powersave"],
                ["cpupower", "-c", "all", "frequency-set", "-d", "650MHz", "-u", "700MHz"],
            ],
        )

    def test_battery_profile_clamps_300mhz_floor_to_hardware_minimum(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpufreq = Path(tmp)
            write(cpufreq / "policy0" / "cpuinfo_min_freq", "410959\n")
            write(cpufreq / "policy0" / "cpuinfo_max_freq", "2000000\n")
            config = performy.Config(gnome_settle_seconds=0)
            runner = FakeRunner()

            self.assertTrue(performy.apply_battery_profile(config, runner, cpufreq))

            self.assertEqual(
                runner.commands,
                [
                    ["powerprofilesctl", "set", "power-saver"],
                    ["cpupower", "-c", "all", "frequency-set", "-g", "powersave"],
                    ["cpupower", "-c", "all", "frequency-set", "-d", "410959kHz", "-u", "700000kHz"],
                ],
            )

    def test_adaptive_battery_boosts_above_base_cap_after_sustained_load(self):
        config = performy.Config(
            battery_boost_up_samples=1,
            battery_boost_step_freq="300MHz",
            battery_boost_max_freq="1300MHz",
        )
        state = performy.AdaptiveBatteryState(current_min_khz=650000, current_max_khz=700000)
        limits = performy.CpuLimits(min_khz=300000, max_khz=4700000)

        target_min, target_max, reason = performy.choose_adaptive_battery_limits(
            92.0, state, config, limits, now=100.0
        )

        self.assertEqual(target_min, 650000)
        self.assertEqual(target_max, 1000000)
        self.assertIn("boost", reason)

    def test_adaptive_battery_default_boosts_to_average_cpu_frequency(self):
        config = performy.Config()
        state = performy.AdaptiveBatteryState(current_min_khz=410959, current_max_khz=700000)
        limits = performy.CpuLimits(min_khz=410959, max_khz=2000000)

        target_min, target_max, reason = performy.choose_adaptive_battery_limits(
            80.0, state, config, limits, now=100.0
        )

        self.assertEqual(target_min, 650000)
        self.assertEqual(target_max, 1205479)
        self.assertIn("boost", reason)

    def test_adaptive_battery_uses_300mhz_floor_while_idle(self):
        config = performy.Config()
        state = performy.AdaptiveBatteryState(current_min_khz=650000, current_max_khz=700000)
        limits = performy.CpuLimits(min_khz=300000, max_khz=4700000)

        target_min, target_max, reason = performy.choose_adaptive_battery_limits(
            4.0, state, config, limits, now=100.0
        )

        self.assertEqual(target_min, 300000)
        self.assertEqual(target_max, 700000)
        self.assertIn("idle", reason)

    def test_adaptive_battery_idle_floor_respects_hardware_minimum(self):
        config = performy.Config()
        state = performy.AdaptiveBatteryState(current_min_khz=650000, current_max_khz=700000)
        limits = performy.CpuLimits(min_khz=410959, max_khz=2000000)

        target_min, target_max, reason = performy.choose_adaptive_battery_limits(
            4.0, state, config, limits, now=100.0
        )

        self.assertEqual(target_min, 410959)
        self.assertEqual(target_max, 700000)
        self.assertIn("idle", reason)

    def test_update_battery_adaptive_reads_cpu_load_and_applies_boost(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc_stat = root / "stat"
            cpufreq = root / "cpufreq"
            write(cpufreq / "policy0" / "cpuinfo_min_freq", "300000\n")
            write(cpufreq / "policy0" / "cpuinfo_max_freq", "4700000\n")
            config = performy.Config(
                enable_gnome=False,
                battery_boost_up_samples=1,
                battery_boost_step_freq="300MHz",
                battery_boost_max_freq="1300MHz",
            )
            state = performy.AdaptiveBatteryState(current_min_khz=650000, current_max_khz=700000)
            runner = FakeRunner()

            proc_stat.write_text("cpu  50 0 0 50 0 0 0 0 0 0\n", encoding="utf-8")
            self.assertTrue(
                performy.update_battery_adaptive(config, runner, cpufreq, proc_stat, state, now=1.0)
            )

            proc_stat.write_text("cpu  150 0 0 50 0 0 0 0 0 0\n", encoding="utf-8")
            self.assertTrue(
                performy.update_battery_adaptive(config, runner, cpufreq, proc_stat, state, now=2.0)
            )

            self.assertEqual(
                runner.commands,
                [["cpupower", "-c", "all", "frequency-set", "-d", "650000kHz", "-u", "1000000kHz"]],
            )

    def test_update_battery_adaptive_uses_hottest_core_load_not_aggregate_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc_stat = root / "stat"
            cpufreq = root / "cpufreq"
            write(cpufreq / "policy0" / "cpuinfo_min_freq", "410959\n")
            write(cpufreq / "policy0" / "cpuinfo_max_freq", "2000000\n")
            write(cpufreq / "policy0" / "scaling_min_freq", "410959\n")
            write(cpufreq / "policy0" / "scaling_max_freq", "700000\n")
            config = performy.Config(
                enable_gnome=False,
                frequency_limit_backend="sysfs",
            )
            state = performy.AdaptiveBatteryState(current_min_khz=410959, current_max_khz=700000)
            runner = FakeRunner()

            proc_stat.write_text(
                "\n".join(
                    [
                        "cpu  0 0 0 1600 0 0 0 0 0 0",
                        "cpu0 0 0 0 100 0 0 0 0 0 0",
                        "cpu1 0 0 0 100 0 0 0 0 0 0",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertTrue(
                performy.update_battery_adaptive(config, runner, cpufreq, proc_stat, state, now=1.0)
            )

            proc_stat.write_text(
                "\n".join(
                    [
                        "cpu  100 0 0 3100 0 0 0 0 0 0",
                        "cpu0 100 0 0 100 0 0 0 0 0 0",
                        "cpu1 0 0 0 1600 0 0 0 0 0 0",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertTrue(
                performy.update_battery_adaptive(config, runner, cpufreq, proc_stat, state, now=2.0)
            )

            policy = cpufreq / "policy0"
            self.assertEqual((policy / "scaling_min_freq").read_text(encoding="utf-8"), "650000\n")
            self.assertEqual((policy / "scaling_max_freq").read_text(encoding="utf-8"), "1205479\n")

    def test_cpupower_limit_failure_falls_back_to_sysfs_policy_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpufreq = Path(tmp)
            policy = cpufreq / "policy0"
            write(policy / "cpuinfo_min_freq", "410959\n")
            write(policy / "cpuinfo_max_freq", "2000000\n")
            write(policy / "scaling_min_freq", "410959\n")
            write(policy / "scaling_max_freq", "2000000\n")
            config = performy.Config()
            runner = FailingRunner()

            self.assertTrue(
                performy.run_cpupower_limits(config, runner, "410959kHz", "700000kHz", cpufreq)
            )

            self.assertEqual(
                runner.commands,
                [["cpupower", "-c", "all", "frequency-set", "-d", "410959kHz", "-u", "700000kHz"]],
            )
            self.assertEqual((policy / "scaling_min_freq").read_text(encoding="utf-8"), "410959\n")
            self.assertEqual((policy / "scaling_max_freq").read_text(encoding="utf-8"), "700000\n")

    def test_ac_profile_locks_minimum_to_hardware_max_after_performance_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpufreq = Path(tmp)
            write(cpufreq / "policy0" / "cpuinfo_min_freq", "400000\n")
            write(cpufreq / "policy0" / "cpuinfo_max_freq", "4700000\n")
            config = performy.Config(gnome_settle_seconds=0)
            runner = FakeRunner()

            self.assertTrue(performy.apply_ac_profile(config, runner, cpufreq))

            self.assertEqual(
                runner.commands,
                [
                    ["powerprofilesctl", "set", "performance"],
                    [
                        "cpupower",
                        "-c",
                        "all",
                        "frequency-set",
                        "-d",
                        "4700000kHz",
                        "-u",
                        "4700000kHz",
                    ],
                    ["cpupower", "-c", "all", "frequency-set", "-g", "performance"],
                ],
            )

    def test_load_config_overrides_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "performy.conf"
            path.write_text(
                "\n".join(
                    [
                        "POLL_INTERVAL_SECONDS=2.5",
                        "BATTERY_MIN_FREQ=600MHz",
                        "BATTERY_IDLE_MIN_FREQ=300MHz",
                        "BATTERY_ADAPTIVE=true",
                        "BATTERY_BOOST_MAX_FREQ=45%",
                        "BATTERY_BOOST_UP_LOAD=80",
                        "BATTERY_BOOST_UP_SAMPLES=3",
                        "ENABLE_GNOME=false",
                        "GNOME_SETTLE_SECONDS=0.25",
                    ]
                ),
                encoding="utf-8",
            )

            config = performy.load_config(path)

            self.assertEqual(config.poll_interval_seconds, 2.5)
            self.assertEqual(config.battery_min_freq, "600MHz")
            self.assertEqual(config.battery_idle_min_freq, "300MHz")
            self.assertTrue(config.battery_adaptive)
            self.assertEqual(config.battery_boost_max_freq, "45%")
            self.assertEqual(config.battery_boost_up_load, 80)
            self.assertEqual(config.battery_boost_up_samples, 3)
            self.assertFalse(config.enable_gnome)
            self.assertEqual(config.gnome_settle_seconds, 0.25)


if __name__ == "__main__":
    unittest.main()
