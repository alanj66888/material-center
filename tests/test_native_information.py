"""元数据排队与详情显示不依赖具体桌面控件。"""

from collections import Counter
import queue
import threading
import time
import unittest

from desktop.native_information import (
    Information,
    card_lines,
    duration_label,
    file_details,
    information_key,
    restored_card_information,
)


def sample(identifier):
    return {
        "id": identifier,
        "root": 1,
        "path": f"素材/{identifier}.mp4",
        "modified": 1,
        "size": 2048,
        "name": f"素材{identifier}",
        "ext": "mp4",
        "kind": "video",
        "favorite": 0,
        "tags": "精选",
    }


class NativeInformationTest(unittest.TestCase):
    def test_coalesces_active_reads_and_discards_abandoned_results(self):
        callbacks = queue.Queue()
        released = threading.Event()
        calls = Counter()
        updated = []

        class Service:
            def information_focus(self, ids):
                pass

            def information(self, row, **kwargs):
                calls[row["id"]] += 1
                if not released.wait(3):
                    raise TimeoutError("测试未释放任务")
                return {"width": row["id"] * 100, "height": 100}

        service = Service()
        broker = Information(
            lambda: service,
            lambda *call: callbacks.put(call),
            updated.append,
            lambda row: True,
        )
        self.addCleanup(broker.close)
        self.addCleanup(released.set)
        rows = [sample(i) for i in range(1, 10)]
        broker.focus(rows, rows[0])
        for _ in range(5):
            broker.focus(rows, rows[0])
        self.assertEqual(len(broker.active), 2)
        broker.focus([], rows[-1])
        released.set()
        deadline = time.monotonic() + 3
        while (
            information_key(rows[-1]) not in broker.cache
            and time.monotonic() < deadline
        ):
            handler, *args = callbacks.get(timeout=3)
            handler(*args)
        self.assertEqual(calls, {1: 1, 2: 1, 9: 1})
        self.assertEqual(updated, [information_key(rows[-1])])
        broker.focus([], rows[0])
        self.assertEqual(broker.peek(rows[0])["width"], 100)
        self.assertEqual(calls[1], 1)
        changed = {**rows[0], "modified": 2}
        self.assertEqual(broker.peek(changed), {})

    def test_fields_and_card_visibility_preserve_zero_duration(self):
        options = restored_card_information(
            {"name": False, "size": True, "duration": True, "dimensions": True}
        )
        row = sample(1)
        meta = {"width": 1920, "height": 1080, "duration": 0, "codec": "h264"}
        lines = card_lines(row, options, meta)
        self.assertNotIn(row["name"], " ".join(line for line, _ in lines))
        self.assertIn("1920 × 1080", lines[-1][0])
        self.assertIn("0:00", lines[-1][0])
        fields = dict(file_details(row, meta))
        self.assertEqual(fields["时长"], "0:00")
        self.assertEqual(fields["原文件路径"], row["path"])
        self.assertEqual(duration_label(float("nan")), "")
        self.assertEqual(restored_card_information({"size": "false"})["size"], False)
