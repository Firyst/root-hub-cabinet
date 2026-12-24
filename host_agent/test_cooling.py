from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, call

from . import cooling as fan


def hwmon(root, name, labels):
    root.mkdir(parents=True)
    (root / "name").write_text(name)
    for i, (label, reading) in enumerate(labels, 1):
        (root / f"temp{i}_label").write_text(label)
        (root / f"temp{i}_input").write_text(str(reading))


class FanTests(unittest.TestCase):
    def test_curve_and_invalid(self):
        for temp, duty in [(10000, 64), (25000, 64), (32000, 102), (42500, 159),
                           (53000, 217), (60000, 255), (85000, 255),
                           (None, 255), (0, 255), (-1000, 255), (True, 255)]:
            self.assertEqual(fan.pwm(temp), duty)
        values = [fan.pwm(t) for t in range(1, 75000)]
        self.assertEqual(values, sorted(values))

    def test_two_sockets_smt_and_missing_sensor(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for i in range(8):
                topology = root / f"cpu{i}" / "topology"
                topology.mkdir(parents=True)
                (topology / "physical_package_id").write_text(str(i // 4))
                (topology / "core_id").write_text(str(i % 2))
            for i in range(2):
                hwmon(root / f"hwmon{i}", "coretemp", [
                    (f"Package id {i}", 98000), ("Core 0", 25000), ("Core 1", 40000 + i * 5000),
                ])
            self.assertEqual(fan.cpu_readings(root, root), (25000, 40000, 25000, 45000))
            (root / "hwmon1/temp3_label").unlink()
            with self.assertRaises(ValueError):
                fan.cpu_readings(root, root)

    def test_all_gpu_channels(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for i, card in enumerate(("0000:03:00.0", "0000:04:00.0")):
                hw = root / card / "hwmon" / f"hwmon{i}"
                hwmon(hw, "amdgpu", [("junction", 45000), ("mem", 46000 + i * 5000), ("edge", 29000)])
                (root / card / "vendor").write_text("0x1002")
                (root / card / "device").write_text("0x66a1" if i else "0x66af")
            self.assertEqual(fan.gpu_readings(root), (29000, 45000, 46000, 29000, 45000, 51000))
            (hw / "temp2_fault").write_text("1")
            with self.assertRaises(ValueError):
                fan.gpu_readings(root)
            (hw / "temp2_fault").unlink()
            (hw / "temp1_input").unlink()
            with self.assertRaises(OSError):
                fan.gpu_readings(root)

    def test_response_validation(self):
        secret, nonce = b"x" * 32, b"n" * 16
        body = nonce + fan.READINGS.pack(*([29000] * 6))
        reply = fan.sign(secret, body)
        self.assertEqual(fan.decode(secret, nonce, reply), (29000,) * 6)
        for packet in (reply[:-1], fan.sign(b"bad", body), fan.sign(secret, b"y" * 16 + body[16:]),
                       fan.sign(secret, nonce + fan.READINGS.pack(0, *([25000] * 5)))):
            with self.assertRaises(ValueError):
                fan.decode(secret, nonce, packet)

    @patch.object(fan, "write")
    @patch.object(fan, "cpu_readings", return_value=(20000, 32000))
    @patch.object(fan, "poll", side_effect=TimeoutError)
    def test_independent_failures_and_recovery(self, gpu, cpu, write):
        previous = {}
        self.assertFalse(fan.cycle(previous, True, rpm_error=""))
        self.assertEqual(write.call_args_list, [call(fan.CPU, 102), call(fan.GPU, 255)])
        write.reset_mock()
        cpu.side_effect = OSError("sensor")
        gpu.side_effect = None
        gpu.return_value = (10000,) * 5 + (53000,)
        self.assertFalse(fan.cycle(previous, True, rpm_error=""))
        self.assertEqual(write.call_args_list, [call(fan.CPU, 255), call(fan.GPU, 217)])
        write.reset_mock()
        fan.cycle({}, False, rpm_error="")
        write.assert_not_called()

    @patch.object(fan, "write", side_effect=[OSError("ipmi"), None])
    def test_both_max_even_if_first_fails(self, write):
        with self.assertLogs(level="CRITICAL"), self.assertRaises(RuntimeError):
            fan.full_speed()
        self.assertEqual(write.call_args_list, [call(fan.CPU, 255), call(fan.GPU, 255)])

    @patch.object(subprocess, "run")
    def test_commands(self, run):
        fan.write(fan.GPU, 64)
        self.assertEqual(run.call_args.args[0], ["/usr/bin/ipmitool", "-I", "open", "raw",
                                                 "0x30", "0x91", "0x5a", "0x03", "0x11", "0x40"])
        fan.write(fan.CPU, 255)
        self.assertEqual(run.call_args.args[0][-2:], ["0x10", "0xff"])

    @patch.object(fan, "measure", return_value=(64, (20000,), ""))
    @patch.object(fan, "write")
    def test_refreshes_unchanged_pwm(self, write, measure):
        previous = {}
        with patch.object(fan.time, "monotonic", side_effect=[0, 0, 1, 1, 30, 30]):
            for _ in range(3):
                self.assertTrue(fan.cycle(previous, True, rpm_error=""))
        self.assertEqual(write.call_args_list, [call(fan.CPU, 64), call(fan.GPU, 64)] * 2)

    @patch.object(fan, "write")
    @patch.object(fan, "cycle", side_effect=OSError("IPMI"))
    @patch.object(fan.signal, "signal")
    def test_start_and_exception_request_full_speed(self, signal, cycle, write):
        with patch("sys.argv", ["cooling", "auto"]), patch.object(fan.threading.Thread, "start"), self.assertRaises(OSError):
            fan.main()
        self.assertEqual(write.call_args_list, [call(fan.CPU, 255), call(fan.GPU, 255)] * 2)


SDR = """FAN1             | 41h | ok  | 29.1 | 750 RPM
FAN2             | 42h | ok  | 29.2 | 750 RPM
FAN3             | 43h | ok  | 29.3 | 1050 RPM
FAN4             | 44h | ns  | 29.4 | No Reading
FAN5             | 45h | ok  | 29.5 | 900 RPM
FAN6             | 46h | ns  | 29.6 | No Reading
FANA             | 47h | ok  | 29.7 | 975 RPM
FANB             | 48h | ns  | 29.8 | No Reading"""


class TachometerTests(unittest.TestCase):
    def test_real_sdr(self):
        self.assertEqual(fan.parse_rpm(SDR), dict(FAN1=750, FAN2=750, FAN3=1050, FAN5=900, FANA=975))

    def test_missing_zero_invalid_duplicate(self):
        for bad in ("", SDR.replace("FANA", "FAN7"), SDR.replace("750 RPM", "0 RPM"),
                    SDR.replace("975 RPM", "No Reading"), SDR.replace("ok", "cr"), SDR + "\n" + SDR):
            with self.assertRaises(ValueError):
                fan.parse_rpm(bad)

    @patch.object(fan, "read_rpm")
    def test_timeout_recovery_stale(self, read):
        ok = fan.parse_rpm(SDR)
        read.side_effect = [ok, subprocess.TimeoutExpired("ipmitool", 3), ok, ok]
        tach = fan.Tachometers()
        self.assertTrue(tach.problem())
        tach.check()
        self.assertFalse(tach.problem())
        with self.assertLogs(level="ERROR"):
            tach.check()
        self.assertTrue(tach.problem())
        tach.check()
        self.assertTrue(tach.problem())
        tach.check()
        self.assertFalse(tach.problem())
        with patch.object(fan.time, "monotonic", return_value=tach.sample[0]+11):
            self.assertTrue(tach.problem())

    @patch.object(fan, "write")
    @patch.object(fan, "measure", return_value=(64, (18000,), ""))
    def test_both_zones_on_fault(self, measure, write):
        self.assertFalse(fan.cycle({}, True, rpm_error="FAN3: 0 RPM"))
        self.assertEqual(write.call_args_list, [call(fan.CPU, 255), call(fan.GPU, 255)])
