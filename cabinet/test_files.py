import asyncio
import io
import json
import socket
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from compute import volume_files as files
from .management.commands.volume_imports import import_one
from .task_models import TaskVolume, VolumeImport
from .task_volumes import create_volume, volume_path


class FileBrowserTests(TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(self.settings(TASK_VOLUME_RELIABLE_ROOT=Path(tmp)/"r",
                                        TASK_VOLUME_BULK_ROOT=Path(tmp)/"b", VOLUME_COMPUTE_HOST=""))
        self.user = get_user_model().objects.create_user("alice")
        self.other = get_user_model().objects.create_user("bob")
        self.volume = create_volume(self.user, {"name": "workspace", "storage": "bulk"})
        self.path = volume_path(self.volume)
        self.url = reverse("cabinet:volume-files", args=[self.volume.pk])
        self.client.force_login(self.user)

    def test_create_upload_browse_download_and_remove(self):
        self.client.post(self.url, {"action": "mkdir", "name": "данные"})
        payload = b"hello\n\x00" * 50000
        self.client.post(self.url, {"action": "upload", "path": "данные",
                                    "file": SimpleUploadedFile("one.bin", payload)})
        self.assertContains(self.client.get(self.url, {"path": "данные"}), "one.bin")
        response = self.client.get(self.url, {"path": "данные", "download": "one.bin"})
        self.assertIn("attachment", response["Content-Disposition"])

        async def read():
            return b"".join([block async for block in response.streaming_content])
        self.assertEqual(asyncio.run(read()), payload)
        self.client.post(self.url, {"action": "remove", "name": "данные"})
        self.assertTrue((self.path/"данные").exists())
        self.client.post(self.url, {"action": "remove", "name": "данные", "confirm": "yes"})
        self.assertFalse((self.path/"данные").exists())
        self.client.post(self.url, {"action": "drop", "confirm": "yes"})
        self.assertFalse(TaskVolume.objects.exists())

    def test_shared_readonly_and_private(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.volume.access = "shared"
        self.volume.save()
        self.assertContains(self.client.get(self.url), "Только чтение")
        for action in ("remove", "drop", "mkdir", "url", "model", "upload"):
            self.assertEqual(self.client.post(self.url, {"action": action}).status_code, 404)

    def test_links_and_traversal(self):
        (self.path/"link").symlink_to(self.path.parent)
        for name in ("..", "../outside", "/tmp", "link"):
            self.assertEqual(self.client.get(self.url, {"path": name}).status_code, 302)
        self.client.post(self.url, {"action": "mkdir", "name": "outside", "path": "link"})
        self.assertFalse((self.path.parent/"outside").exists())

    def test_import_and_cancel(self):
        self.client.post(self.url, {"action": "model", "source": "https://huggingface.co/org/model"})
        job = VolumeImport.objects.get()
        self.assertEqual(job.source, "org/model")
        self.assertContains(self.client.get(self.url), "Отменить")
        self.client.post(self.url, {"action": "mkdir", "name": "test"})
        self.assertFalse((self.path/"test").exists())
        self.client.post(self.url, {"action": "cancel", "job": job.pk})
        self.assertFalse(import_one())
        self.client.post(self.url, {"action": "url", "source": "https://127.0.0.1/file"})
        self.assertTrue(import_one())
        self.assertEqual(VolumeImport.objects.latest("pk").status, "failed")

    @patch("cabinet.task_volumes.rpc")
    def test_remote_volume_never_falls_back_to_local(self, rpc):
        with self.settings(VOLUME_COMPUTE_HOST="192.168.100.101"):
            v = create_volume(self.user, {"name": "remote", "storage": "bulk"})
            self.assertTrue(v.on_compute)
            rpc.assert_called_once_with(v, "create")
            self.assertFalse((self.path.parent/str(v.pk)).exists())
        self.assertRedirects(self.client.get(reverse("cabinet:volume-files", args=[v.pk])),
                             reverse("cabinet:task-volumes"))


class Reply(io.BytesIO):
    def getheader(self, name):
        return str(len(self.getvalue()))


class HelperTests(SimpleTestCase):
    def test_reject_private_and_mixed_dns(self):
        for host in ["127.0.0.1", "::1", "169.254.169.254", "192.168.100.1", "::ffff:10.1.2.3"]:
            with self.assertRaises(files.Problem):
                files.public_address(host)
        with patch.object(socket, "getaddrinfo", return_value=[
                (2, 1, 6, "", ("8.8.8.8", 443)), (2, 1, 6, "", ("10.0.0.1", 443))]):
            with self.assertRaises(files.Problem):
                files.public_address("public.example")

    @patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(socket.EAI_AGAIN, "temporary"))
    @patch.object(socket, "socket")
    def test_system_resolver_fallback_and_address_validation(self, client, lookup):
        sock = client.return_value.__enter__.return_value
        def reply(*addresses):
            records = [{"family": socket.AF_INET, "address": address} for address in addresses]
            payload = json.dumps({"parameters": {"addresses": records}}).encode()
            sock.recv.side_effect = [payload[:7], payload[7:], b"\0"]

        reply([8, 8, 8, 8])
        self.assertEqual(files.public_address("public.example"), "8.8.8.8")
        sock.connect.assert_called_once_with("/run/systemd/resolve/io.systemd.Resolve")
        self.assertEqual(json.loads(sock.sendall.call_args.args[0][:-1])["parameters"]["name"], "public.example")
        reply([8, 8, 8, 8], [192, 168, 100, 1])
        with self.assertRaisesRegex(files.Problem, "публичные"):
            files.public_address("mixed.example")
        sock.recv.side_effect = [b""]
        with self.assertRaisesRegex(files.Problem, "DNS"):
            files.public_address("broken.example")
        sock.connect.side_effect = FileNotFoundError
        with self.assertRaisesRegex(files.Problem, "DNS"):
            files.public_address("unavailable.example")

    def test_model_repository_pinned_and_partial_hidden(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(files, "notify") as progress:
            root = Path(tmp)
            req = {"storage": "bulk", "id": str(uuid4()), "action": "model", "source": "org/model", "name": "model"}
            roots = {"bulk": root}
            files.execute(req | {"action": "create"}, roots)
            result = root/req["id"]/"model"
            meta = json.dumps({"sha": "a"*40, "siblings": [{"rfilename": "1"}, {"rfilename": "x/2"}]}).encode()
            with patch.object(files, "fetch", side_effect=[Reply(meta), Reply(b"1"), OSError]):
                with self.assertRaises(OSError):
                    files.execute(req, roots)
            self.assertFalse(result.exists())
            with patch.object(files, "fetch", side_effect=[Reply(meta), Reply(b"1"), Reply(b"2")]) as fetch:
                self.assertEqual(files.execute(req, roots)["bytes"], 2)
                self.assertIn("/resolve/" + "a"*40 + "/x/2", fetch.call_args.args[0])
            self.assertEqual((result/"x/2").read_bytes(), b"2")
            self.assertTrue(progress.called)

    def test_cancel_before_publish_discards_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req = {"storage": "bulk", "id": str(uuid4()), "action": "url",
                   "source": "https://example.org/file", "name": "file"}
            roots = {"bulk": root}
            files.execute(req | {"action": "create"}, roots)
            with patch.object(files, "fetch", return_value=Reply(b"ok")), \
                    patch.object(files, "notify", side_effect=[None, files.Problem("cancel")]):
                with self.assertRaises(files.Problem):
                    files.execute(req, roots)
            self.assertEqual(list(root.iterdir()), [root / req["id"]])
            self.assertFalse(list((root / req["id"]).iterdir()))

    def test_storage_mount_required(self):
        with patch("os.path.ismount", return_value=False):
            with self.assertRaises(files.Problem):
                files.execute({"action": "create", "storage": "bulk", "id": str(uuid4())})
