import json
import os
import tempfile
import unittest

import app as app_module
from config import Config


class FileStateTests(unittest.TestCase):
    def test_states_read_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "lesson.mp4"), "wb") as f:
                f.write(b"x" * 2048)
            open(os.path.join(tmp, "empty.mp4"), "wb").close()
            open(os.path.join(tmp, "busy.mp4.part"), "wb").close()

            self.assertEqual(
                app_module._entry_state(tmp, {"msg_id": 1, "filename": "lesson.mp4"}, {}),
                ("on_server", 2048),
            )
            self.assertEqual(
                app_module._entry_state(tmp, {"msg_id": 2, "filename": "empty.mp4"}, {})[0],
                "empty",
            )
            self.assertEqual(
                app_module._entry_state(tmp, {"msg_id": 3, "filename": "busy.mp4"}, {})[0],
                "partial",
            )

            gone = {"msg_id": 4, "filename": "gone.mp4"}
            self.assertEqual(app_module._entry_state(tmp, gone, {})[0], "missing")
            self.assertEqual(
                app_module._entry_state(tmp, gone, {"4": "2026-12-08T12:00:00"})[0],
                "deleted",
            )
            self.assertEqual(
                app_module._entry_state(
                    tmp, {"type": "text", "msg_id": 5, "text": "note"}, {}
                )[0],
                "text",
            )

    def test_pending_skips_files_on_disk_and_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "have.mp4"), "wb") as f:
                f.write(b"x")

            course = {
                "files": [
                    {"msg_id": 1, "filename": "have.mp4"},
                    {"msg_id": 2, "filename": "want.mp4"},
                    {"msg_id": 3, "filename": "gone.mp4"},
                    {"type": "text", "msg_id": 4, "text": "note"},
                ],
                "deleted": {"3": "2026-12-08T12:00:00"},
            }

            pending = app_module._pending_entries(course, tmp)
            self.assertEqual([entry["filename"] for entry in pending], ["want.mp4"])
            self.assertEqual(app_module._pending_entries(course, tmp, {"gone.mp4"}), [])

    def test_extra_files_ignore_part_and_thumbs(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, ".thumbs"))
            with open(os.path.join(tmp, ".thumbs", "known.mp4.jpg"), "wb") as f:
                f.write(b"t")
            with open(os.path.join(tmp, "known.mp4"), "wb") as f:
                f.write(b"k")
            with open(os.path.join(tmp, "orphan.mp4"), "wb") as f:
                f.write(b"o" * 10)
            with open(os.path.join(tmp, "half.mp4.part"), "wb") as f:
                f.write(b"p" * 5)

            self.assertEqual(
                app_module._list_extra(tmp, {"known.mp4"}),
                (1, 10),
            )


class DeleteEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_download = Config.DOWNLOAD_DIR
        self._old_data = Config.DATA_FILE
        Config.DOWNLOAD_DIR = os.path.join(self._tmp.name, "downloads")
        Config.DATA_FILE = os.path.join(self._tmp.name, "data.json")

        self.course_id = "course_1"
        course_dir = app_module._course_dir(self.course_id)
        os.makedirs(course_dir)
        for name in ("a.mp4", "b.mp4"):
            with open(os.path.join(course_dir, name), "wb") as f:
                f.write(b"x" * 8)

        with open(Config.DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {"courses": {self.course_id: {
                    "title": "t",
                    "chat_id": 1,
                    "total_files": 2,
                    "files": [
                        {"msg_id": 10, "filename": "a.mp4", "size": 8},
                        {"msg_id": 11, "filename": "b.mp4", "size": 8},
                    ],
                }}},
                f,
            )

        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        with self.client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["_csrf_token"] = "test-token"

    def tearDown(self):
        Config.DOWNLOAD_DIR = self._old_download
        Config.DATA_FILE = self._old_data
        self._tmp.cleanup()

    def _delete(self, filenames):
        return self.client.post(
            "/api/file/delete",
            json={"filenames": filenames},
            headers={"X-CSRF-Token": "test-token"},
        )

    def test_delete_removes_file_and_records_tombstone(self):
        response = self._delete(["a.mp4"])
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["removed"], 1)
        self.assertEqual(body["errors"], [])

        course_dir = app_module._course_dir(self.course_id)
        self.assertFalse(os.path.exists(os.path.join(course_dir, "a.mp4")))
        self.assertTrue(os.path.exists(os.path.join(course_dir, "b.mp4")))

        with open(Config.DATA_FILE, encoding="utf-8") as f:
            deleted = json.load(f)["courses"][self.course_id]["deleted"]
        self.assertIn("10", deleted)
        self.assertNotIn("11", deleted)

    def test_deleted_file_does_not_return_to_pending(self):
        self._delete(["a.mp4"])

        _, course, _ = app_module.get_course()
        course_dir = app_module._course_dir(self.course_id)
        self.assertEqual(app_module._pending_entries(course, course_dir), [])

    def test_delete_of_missing_file_is_idempotent(self):
        self._delete(["a.mp4"])
        response = self._delete(["a.mp4"])
        body = response.get_json()
        self.assertEqual(body["removed"], 1)
        self.assertEqual(body["errors"], [])

    def test_delete_rejects_bad_payload(self):
        response = self.client.post(
            "/api/file/delete",
            json={"filenames": "a.mp4"},
            headers={"X-CSRF-Token": "test-token"},
        )
        self.assertEqual(response.status_code, 400)


class SpaceGuardTests(unittest.TestCase):
    def test_expected_size_uses_best_known_value(self):
        self.assertEqual(app_module._expected_size({"size": 100}), 100)
        self.assertEqual(
            app_module._expected_size({"size": 0, "size_est": 5000, "type": "photo"}),
            5000,
        )
        self.assertEqual(
            app_module._expected_size({"size": 0, "type": "photo"}),
            2 * 1024 * 1024,
        )
        self.assertEqual(
            app_module._expected_size({"size": 0, "type": "text"}),
            0,
        )

    def test_space_problem_only_when_reserve_is_not_left(self):
        self.assertIsNone(app_module._space_problem(100, 1000, 200))
        self.assertIsNotNone(app_module._space_problem(900, 1000, 200))


class DownloadGuardTests(unittest.TestCase):
    """The download endpoint must refuse before a run fills the disk."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_download = Config.DOWNLOAD_DIR
        self._old_data = Config.DATA_FILE
        self._old_reserve = Config.MIN_FREE_MB
        Config.DOWNLOAD_DIR = os.path.join(self._tmp.name, "downloads")
        Config.DATA_FILE = os.path.join(self._tmp.name, "data.json")

        self.course_id = "course_1"
        os.makedirs(app_module._course_dir(self.course_id))
        with open(Config.DATA_FILE, "w", encoding="utf-8") as f:
            json.dump({"courses": {self.course_id: {
                "title": "t",
                "chat_id": 1,
                "total_files": 1,
                "files": [{"msg_id": 20, "filename": "big.mp4", "size": 10}],
            }}}, f)

        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        with self.client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["_csrf_token"] = "test-token"

    def tearDown(self):
        Config.DOWNLOAD_DIR = self._old_download
        Config.DATA_FILE = self._old_data
        Config.MIN_FREE_MB = self._old_reserve
        self._tmp.cleanup()

    def test_refuses_when_reserve_does_not_fit(self):
        Config.MIN_FREE_MB = 10 ** 9  # a reserve no disk can satisfy
        response = self.client.post(
            "/api/course/download", json={},
            headers={"X-CSRF-Token": "test-token"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Мало места", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
