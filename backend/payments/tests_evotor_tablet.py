import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from django.test import override_settings
from rest_framework.test import APILiveServerTestCase, APITestCase

from evotor_queue import cloud_probe_server as server
from evotor_queue.cloud_queue import Queue
from orders.models import Order

from . import evotor_checkout as direct
from . import tests_evotor_direct
from .evotor_cloud_refunds import record_refund
from .models import EvotorCheckout, EvotorConnection, EvotorDevice, EvotorTableSelection, Payment


@override_settings(ALLOWED_HOSTS=["demo.padacha.ru"])
class TableSelectionTests(tests_evotor_direct.Fixture, APITestCase):
    def test_guest_split_and_merged_rows_survive_lost_response(self):
        extra = Order.objects.create(table="7", total="246.90")
        for order in (self.order, extra):
            order.items.all().delete()
            for guest in (None, 2):
                order.items.create(variant=self.variant, quantity=1, unit_price="123.45", guest=guest)
        for guest in (2, 0):
            rows = [[o.pk, i.pk, 1, guest] for o in (self.order, extra)
                    for i in o.items.all() if (i.guest or 0) == guest]
            body = dict(table="7", guest=guest, amount="246.90", lines=rows, route="cloud")
            url = "/api/orders/table_bill/"
            first = self.client.post(url, body, format="json", **self.headers)
            self.assertEqual(first.status_code, 200, first.data)
            body["lines"].reverse()
            again = self.client.post(url, body, format="json", **self.headers)
            self.assertEqual(again.data, first.data)
            self.assertEqual(Order.objects.get(pk=again.data["order_id"]).items.count(), 2)
            self.assertEqual(self.client.post(url, dict(body, amount="1"), format="json",
                                              **self.headers).status_code, 409)
        self.assertEqual(EvotorTableSelection.objects.count(), 2)
        self.assertFalse(Payment.objects.exists())

    def test_stale_selection_after_edit_is_refused(self):
        EvotorConnection.objects.create(device=self.device, tax="NO_VAT")
        selection = dict(table="7", guest=None, amount="246.90", route="cloud",
                         lines=[[self.order.pk, self.item.pk, 2, 0]])
        url = "/api/orders/table_bill/"
        self.assertEqual(self.client.post(url, selection, format="json", **self.headers).status_code, 200)
        self.order.items.update(guest=1)
        self.assertEqual(self.client.post(url, selection, format="json", **self.headers).status_code, 409)
        send = {"order_id": self.order.pk, "device_id": str(self.device.pk), "tax": "NO_VAT"}
        self.assertEqual(self.call("tablet-order", send).status_code, 400)
        self.assertFalse(EvotorCheckout.objects.exists())


@override_settings(ALLOWED_HOSTS=["demo.padacha.ru", "localhost"])
class TabletHttpTests(tests_evotor_direct.Fixture, APILiveServerTestCase):
    """Запросы планшета через настоящий HTTP-мост и отдельную временную SQLite."""

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.queue = Queue(Path(directory.name) / "queue.sqlite3")
        self.enterContext(patch.object(server, "QUEUE", self.queue))
        self.enterContext(patch.dict(os.environ, EVOTOR_CLOUD_BRIDGE_URL=self.live_server_url + "/api/internal/evotor-cloud"))
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)
        self.base = f"http://127.0.0.1:{http.server_port}/api/evotor-cloud/admin/"
        code = self.post("pair", {})["code"]
        pair = self.client.post("/api/evotor/pair/", {"code": code, "secret": "b" * 64, "version_code": 33},
                                format="json", HTTP_HOST=self.org.domain)
        self.assertEqual(pair.status_code, 200, pair.data)
        binding = pair.data
        self.device = EvotorDevice.objects.get(pk=UUID(binding["device_id"]))
        self.settings_body = {"device_id": binding["device_id"], "tax": "NO_VAT", "revision": 0}
        self.post("settings-save", self.settings_body)

    def post(self, action, body, expected=200):
        request = Request(self.base + action + "/", json.dumps(body).encode(), headers={
            "Host": self.org.domain, "Authorization": self.headers["HTTP_AUTHORIZATION"],
            "Content-Type": "application/json",
        })
        try:
            response = urlopen(request, timeout=8)
        except HTTPError as error:
            response = error
        with response:
            data = json.load(response)
            self.assertEqual(response.status, expected, data)
            return data

    def test_tablet_round_trip(self):
        body = {"order_id": self.order.pk}
        selection = dict(table="7", guest=None, amount="246.90", route="cloud",
                         lines=[[self.order.pk, self.item.pk, 2, 0]])
        prepared = self.client.post("/api/orders/table_bill/", selection, format="json", **self.headers)
        self.assertEqual(prepared.status_code, 200, prepared.data)
        self.assertIsNone(self.post("order-status", body)["id"])
        first = self.post("order", dict(body, tax="VAT_10", device_id=str(uuid4())))
        self.assertEqual(first, self.post("order", body))
        recovered = self.client.post("/api/orders/table_bill/", selection, format="json", **self.headers)
        self.assertEqual(recovered.data, prepared.data)
        order = self.client.get(f"/api/orders/{self.order.pk}/", **self.headers)
        self.assertTrue(order.data["evotor_receipt_sent"])
        self.assertEqual(first["payload"]["positions"][0]["tax"], "NO_VAT")
        self.assertEqual(first["queue"]["state"], "queued")
        self.assertEqual(self.post("order-status", body), first)
        with self.queue.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM commands").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 0)
        bill = EvotorCheckout.objects.get()
        self.args["request_id"] = bill.pk
        self.assertEqual(bill.device, self.device)
        args = bill.pk, self.device.pk, self.user
        direct.claim(*args)
        self.assertEqual(self.post("status", {})["commands"][0]["state"], "received")
        direct.begin_opening(*args, attempt_id=self.attempt)
        self.result("receipt_opened")
        opened = self.post("order-status", body)
        self.assertEqual(json.loads(opened["queue"]["result"])["status"], "receipt_opened")
        self.post("order", dict(body, retry_of=opened["id"]), 400)
        self.result("receipt_cleared", clear_evidence="empty_unpaid_draft")
        command = self.post("status", {})["commands"][0]
        self.assertEqual((command["state"], command["synced"]), ("receipt_cleared", 1))
        retry = dict(body, retry_of=command["id"])
        repeated = self.post("order", retry)
        self.assertEqual(repeated["queue"]["state"], "queued")
        self.assertNotEqual(repeated["id"], command["id"])
        self.assertEqual(repeated, self.post("order", retry))
        self.attempt, self.receipt = uuid4(), str(uuid4())
        direct.claim(*args)
        direct.begin_opening(*args, attempt_id=self.attempt)
        self.result("needs_review")
        self.assertTrue(self.post("status", {})["commands"][0]["sync_error"])
        self.result("receipt_paid")
        paid = self.post("status", {})["commands"][0]
        self.assertEqual((paid["id"], paid["state"], paid["synced"]), (str(self.attempt), "receipt_paid", 1))
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.post("order", body)["id"], paid["id"])
        refund = str(uuid4())
        record_refund(dict(status="receipt_refunded", receipt_uuid=refund, base_receipt_uuid=self.receipt,
                           device_id=str(self.device.pk), amount="123.45", method="card", session_number=7,
                           receipt_number="14", completed_at=int(time.time()*1000), discount="0",
                           positions=[dict(name=first["payload"]["positions"][0]["name"], price="123.45", quantity=1)]))
        row = self.post("status", {})["refunds"][0]
        self.assertEqual((row["receipt"], row["synced"]), (refund, 1))
        self.assertEqual(json.loads(row["result"])["amount"], "123.45")

    def test_multiple_bills_and_return_to_waiter(self):
        body = {"order_id": self.order.pk}
        first = self.post("order", body)
        second = Order.objects.create(table="8", total="123.45")
        second.items.create(variant=self.variant, unit_price="123.45")
        self.post("order", {"order_id": second.pk})
        commands = self.post("status", {})["commands"]
        self.assertEqual([json.loads(c["payload"])["order_id"] for c in commands], [second.pk, self.order.pk])
        self.assertTrue(all(c["kind"] == "order_receipt" for c in commands))
        direct.return_bill(first["id"], self.device.pk, self.user)
        self.assertEqual(len(self.post("status", {})["commands"]), 1)
        self.assertIsNone(self.post("order-status", body)["id"])
        self.assertNotEqual(self.post("order", body)["id"], first["id"])
        self.assertEqual(self.post("settings", {})["device_id"], str(self.device.pk))
