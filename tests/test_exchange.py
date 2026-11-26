"""核对业务方交换材料的格式和来源引用。"""
from pathlib import Path
import json
import unittest


ROOT = Path(__file__).resolve().parents[1]


def source(name):
    return json.loads((ROOT / "inputs" / (name + ".json")).read_text(encoding="utf-8"))


class Exchanges(unittest.TestCase):
    def test_迟到的实际工序与竞争处置(self):
        purchase, work, disposition = source("orders"), source("work"), source("disposition")
        request = purchase["requests"][0]
        revision = next(row for row in work if "sent_at" in row)
        self.assertLess(revision["at"], request["received_at"])
        self.assertGreater(revision["sent_at"], request["received_at"])
        self.assertEqual(disposition["accounts"]["signed_costs"], [revision["id"]])
        a, b = disposition["offers"]
        self.assertEqual(a["portions"], b["portions"])
        self.assertGreater(a["units"] + b["units"], request["cancel_units"])
        self.assertEqual({receipt["offer"] for receipt in disposition["receipts"]}, {a["id"], b["id"]})
