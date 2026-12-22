import os
import sqlite3
import stat
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from riskapp.qa.records.storage import QAStore, StoreError


class QAStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "问答 #1%" / "report_qa.sqlite3"
        self.store = QAStore(self.path)

    def test_no_database_until_first_question(self):
        self.assertEqual(self.store.rows("A"), [])
        self.assertFalse(self.store.finish("A", "1", answer="迟到"))
        self.store.clear("A")
        self.assertFalse(self.path.parent.exists())

    def test_history_order_status_and_usage_after_reopening(self):
        self.assertTrue(self.store.begin("A", "q2", "如何分级？", "原文\n‘98.48%’"))
        self.assertTrue(self.store.begin("A", "q1", "分母是 500 吗？"))
        reopened = QAStore(self.path)
        self.assertEqual([row["status"] for row in reopened.rows("A")], ["pending", "pending"])
        self.assertTrue(self.store.finish("A", "q1", detail="原模型不可用"))
        self.assertTrue(self.store.finish("A", "q2", answer="小于 99%", model="m", actual_model="m-1",
                                          usage={"input_tokens": 12, "output_tokens": None}, elapsed_ms=15))
        self.assertFalse(self.store.finish("A", "q2", answer="另一份结果"))
        self.assertFalse(self.store.finish("A", "q1", answer="重复写入"))
        first, second = reopened.rows("A")
        self.assertEqual((first["request_id"], first["quote"], first["status"], first["answer"]),
                         ("q2", "原文\n‘98.48%’", "answered", "小于 99%"))
        self.assertEqual((first["model"], first["actual_model"], first["elapsed_ms"]), ("m", "m-1", 15))
        self.assertEqual(first["usage"], {"input_tokens": 12, "output_tokens": None})
        self.assertEqual((second["request_id"], second["status"], second["detail"], second["usage"]),
                         ("q1", "failed", "原模型不可用", None))

    def test_clear_removes_content_and_blocks_late_request_after_reopening(self):
        self.store.begin("A", "old-id-12345", "private content", "quoted passage")
        self.store.finish("A", "old-id-12345", answer="private answer")
        self.store.begin("A", "same-id", "待回答")
        self.store.begin("B", "same-id", "同一天另一份报告")
        before = self.store.rows("B")
        self.store.clear("A")
        reopened = QAStore(self.path)
        self.assertFalse(reopened.begin("A", "same-id", "迟到的重发"))
        self.assertFalse(reopened.finish("A", "same-id", answer="迟到回复"))
        self.assertFalse(reopened.finish("A", "old-id-12345", answer="迟到补存"))
        self.assertEqual(reopened.rows("A"), [])
        self.assertEqual(reopened.rows("B"), before)
        self.assertTrue(reopened.begin("A", "next-id", "清理后的新提问"))
        self.assertTrue(reopened.finish("B", "same-id", answer="独立回答"))
        data = self.path.read_bytes()
        for text in (b"old-id-12345", b"private content", b"quoted passage", b"private answer"):
            self.assertNotIn(text, data)

    def test_concurrent_retries_accept_and_finish_once(self):
        def race(operation):
            gate = threading.Barrier(6, timeout=5)

            def submit(i):
                store = QAStore(self.path)
                gate.wait()
                return operation(store, str(i))

            with ThreadPoolExecutor(max_workers=6) as pool:
                return list(pool.map(submit, range(6)))

        sent = race(lambda store, n: store.begin("A", "one", n))
        saved = race(lambda store, n: store.finish("A", "one", answer=n))
        self.assertEqual((sum(sent), sum(saved)), (1, 1))
        row, = self.store.rows("A")
        self.assertEqual((row["question"], row["answer"]), (str(sent.index(True)), str(saved.index(True))))

    def test_write_failure_does_not_reserve_request_or_overwrite_answer(self):
        self.store.begin("A", "first", "先发送")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(StoreError):
                self.store.begin("A", "new", "尚未发送")
            with self.assertRaises(StoreError):
                self.store.finish("A", "first", answer="待补存")
            original, = self.store.rows("A")
            self.assertEqual(original["status"], "pending")
            db.rollback()
        self.assertTrue(self.store.begin("A", "new", "主动重发"))
        self.assertTrue(self.store.finish("A", "first", answer="原答案"))
        self.assertFalse(self.store.finish("A", "first", answer="重复补存"))

    def test_rejected_insert_rolls_back_deduplication_key(self):
        self.store.begin("A", "one", "已提交")
        # 让 SQLite 在占用新请求号之后、写入问题时失败。
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER refuse_write BEFORE INSERT ON qa_messages
                          BEGIN SELECT RAISE(ABORT, 'private message'); END""")
            with self.assertRaisesRegex(StoreError, "^问答记录暂时无法写入。$"):
                self.store.begin("A", "two", "未提交")
            db.execute("DROP TRIGGER refuse_write")
        self.assertTrue(self.store.begin("A", "two", "用户重新发送"))
        self.assertEqual([row["request_id"] for row in self.store.rows("A")], ["one", "two"])

    def test_clear_and_completion_race_cannot_resurrect_question(self):
        self.store.begin("A", "one", "问题")
        gate = threading.Barrier(2, timeout=5)

        def save():
            gate.wait()
            self.store.finish("A", "one", answer="答案")

        with ThreadPoolExecutor(max_workers=1) as pool:
            completed = pool.submit(save)
            gate.wait()
            self.store.clear("A")
            completed.result()
        self.assertEqual(self.store.rows("A"), [])
        self.assertFalse(self.store.begin("A", "one", "旧问题"))

    @unittest.skipIf(os.name != "nt" and os.geteuid() == 0, "根用户可绕过普通文件读写权限")
    def test_readonly_history_and_clear_before_recovery(self):
        self.store.begin("A", "id", "问题")
        before = self.path.read_bytes()
        self.path.chmod(stat.S_IREAD)
        try:
            self.assertEqual(self.store.rows("A")[0]["question"], "问题")
            with self.assertRaises(StoreError):
                self.store.finish("A", "id", answer="答案")
            with self.assertRaises(StoreError):
                self.store.clear("A")
            with self.assertRaises(StoreError):
                self.store.begin("A", "id-2", "新问题")
            self.assertEqual(self.path.read_bytes(), before)
        finally:
            self.path.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.store.clear("A")
        self.assertFalse(self.store.finish("A", "id", answer="遗留结果"))
        self.assertEqual(self.store.rows("A"), [])

    def test_corrupt_file_is_not_empty_history_or_replaced(self):
        self.path.parent.mkdir()
        content = b"do-not-replace"
        self.path.write_bytes(content)
        with self.assertRaisesRegex(StoreError, "^问答记录暂时无法读取。$"):
            self.store.rows("A")
        with self.assertRaisesRegex(StoreError, "^问答记录暂时无法写入。$"):
            self.store.begin("A", "id", "问题")
        self.assertEqual(self.path.read_bytes(), content)
