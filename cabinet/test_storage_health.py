from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from host_agent import storage
from .models import StorageReport
from .storage_health import overview, validate

ZPOOL = """
  pool: main
 state: DEGRADED
  scan: resilver in progress since Tue Nov 17
config:

        NAME                     STATE     READ WRITE CKSUM
        main                     DEGRADED     0     0     0
          raidz1-0               DEGRADED     0     0     0
            ata-secret-serial    FAULTED      3    17   202  too many errors
            sdb2                 ONLINE       0     0     0
            sdc2                 ONLINE       0     0     0

errors: No known data errors
"""
SECRET = "abc123" * 10


def report(raw=7, serial="secret-serial"):
    disk = storage.smart({
        "model_name": "Test Model", "serial_number": serial,
        "smart_status": {"passed": True}, "temperature": {"current": 30},
        "ata_smart_attributes": {"table": [{"id": 5, "name": "Reallocated_Sector_Ct",
                                            "value": 97, "raw": {"value": raw}}]},
    }, 0, "sdb")
    return {"disks": [disk], "pools": storage.pools(ZPOOL), "smart_ok": True, "zfs_ok": True}


@override_settings(HOST_STORAGE_DIGEST=sha256(SECRET.encode()).hexdigest())
class StorageTests(TestCase):
    def send(self, payload, token=SECRET):
        return self.client.post(reverse("cabinet:host-storage"), payload, content_type="application/json",
                                HTTP_AUTHORIZATION="Bearer " + token).status_code

    def test_zfs_and_redaction(self):
        data = report()
        validate(data)
        self.assertNotIn("secret-serial", str(data))
        pool, = data["pools"]
        self.assertEqual(pool["state"], "DEGRADED")
        self.assertEqual(pool["scan"], "resilver")
        self.assertFalse(pool["errors"])
        self.assertEqual(pool["members"][2]["values"], {"read": 3, "write": 17, "checksum": 202})
        self.assertEqual(pool["members"][3]["label"], "sdb2")
        self.assertEqual(len(storage.pools(ZPOOL + ZPOOL.replace("main", "other"))), 2)

    def test_unavailable_and_failing_disks(self):
        self.assertEqual(storage.smart({}, -1, "sda")["state"], "UNKNOWN")
        self.assertEqual(storage.smart({}, 8, "sda")["state"], "FAILED")
        nvme = storage.smart({"smart_status": {"passed": True}, "nvme_smart_health_information_log": {
            "percentage_used": 100, "media_errors": 15, "data_units_written": 2**65,
        }}, 0, "nvme0")
        self.assertEqual(nvme["state"], "WARNING")
        self.assertEqual(nvme["values"]["written"], 2**65)
        sas = storage.smart({"scsi_error_counter_log": {"read": {"total_uncorrected_errors": 8}}}, 0, "sda")
        self.assertEqual(sas["values"]["sas_read"], 8)

    def test_ingress_and_retention(self):
        self.assertEqual(self.send(report(), "wrong"), 401)
        with self.settings(HOST_STORAGE_DIGEST=""):
            self.assertEqual(self.send(report()), 404)
        self.assertEqual(self.send(report() | {"command": "x"}), 400)
        data = report()
        data["disks"][0]["values"]["crc"] = True
        self.assertEqual(self.send(data), 400)
        self.assertEqual(self.send(report()), 204)
        StorageReport.objects.update(received=timezone.now()-timedelta(hours=27))
        self.assertTrue(overview()["stale"])
        self.send(report())
        self.assertEqual(StorageReport.objects.count(), 1)

    def test_deltas_replacement_and_reset(self):
        self.send(report())
        self.send(report(10))
        disk = overview()["storage"]["disks"][0]
        self.assertTrue(disk["alert"])
        self.assertIn(("Переназначенные сектора", 10, "+3"), disk["rows"])
        self.send(report(0))
        self.assertIn(("Переназначенные сектора", 0, "сброс"), overview()["storage"]["disks"][0]["rows"])
        self.send(report(99, "new"))
        self.assertFalse(overview()["storage"]["disks"][0]["alert"])
        self.assertEqual(overview()["missing"], 1)

    @patch("cabinet.node_status.snapshot", return_value={"node_metrics": None, "node_status_fresh": False})
    def test_render_and_permissions(self, snapshot):
        self.send(report())
        url = reverse("cabinet:node-storage")
        self.assertEqual(self.client.get(url).status_code, 302)
        user = get_user_model().objects.create_user("alice")
        self.client.force_login(user)
        page = self.client.get(reverse("cabinet:node-status"))
        self.assertContains(page, "RAIDZ1")
        self.assertNotContains(page, "Test Model")
        self.assertNotContains(page, "secret-serial")
        self.assertNotContains(page, "Reallocated_Sector_Ct")
        user.is_superuser = True
        user.save()
        page = self.client.get(url)
        self.assertContains(page, "Test Model")
        self.assertContains(page, "Reallocated_Sector_Ct")

    def test_empty_or_corrupt_zfs(self):
        with patch.object(storage, "devices", return_value=([], False)), patch.object(storage, "run") as run:
            for result in [(-1, ""), (0, "no pools available"), (0, "pool: tank\n")]:
                run.return_value = result
                data = storage.snapshot()
                validate(data)
                self.assertFalse(data["zfs_ok"])

    def test_zfs_checksum_increase_on_online_pool(self):
        data = report()
        data["pools"] = storage.pools(ZPOOL.replace("DEGRADED", "ONLINE").replace("FAULTED", "ONLINE"))
        self.send(data)
        data["pools"][0]["members"][2]["values"]["checksum"] += 2
        self.send(data)
        pool, = overview()["storage"]["pools"]
        self.assertTrue(pool["alert"])
        self.assertIn(("Контрольная сумма", 204, "+2"), pool["members"][2]["rows"])

    @patch("host_agent.storage.Path.glob", return_value=[])
    @patch("host_agent.storage.run")
    def test_scan_and_partial_response(self, run, glob):
        run.side_effect = [(0, '{"devices":[{"name":"/dev/sda","type":"scsi"},{"name":"/dev/nvme0","type":"nvme"}]}'),
                           (0, '{"smart_status":{"passed":true},"serial_number":"sn"}'), (-1, "")]
        disks, ok = storage.devices()
        self.assertTrue(ok)
        self.assertEqual([disk["state"] for disk in disks], ["PASSED", "UNKNOWN"])
        self.assertIn("standby", run.call_args.args)
