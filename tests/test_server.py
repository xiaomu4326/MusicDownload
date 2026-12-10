"""网页服务接口：真的起一个 HTTP 服务，把接口全跑一遍。"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from qmcstudio import server
from qmcstudio.samples import build_fixtures


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.1},
                                      daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.token = server.STATE.token
        cls.work = Path(tempfile.mkdtemp(prefix="qmc_server_"))
        cls.src = cls.work / "music"
        cls.src.mkdir()
        for fixture in build_fixtures(cls.work / "fx",
                                      with_ffmpeg=shutil.which("ffmpeg") is not None):
            (cls.src / fixture.name).write_bytes(fixture.data)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        shutil.rmtree(cls.work, ignore_errors=True)

    # -- helpers ----------------------------------------------------------
    def get(self, path: str, *, token: bool = True):
        req = urllib.request.Request(
            self.base + path,
            headers={"X-QMC-Token": self.token} if token else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read()

    def post(self, path: str, body: dict, *, token: bool = True):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-QMC-Token"] = self.token
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            with exc:
                raw = exc.read().decode()
            return exc.code, json.loads(raw) if raw else {}

    def wait_job(self, job_id: str, timeout: float = 90.0) -> dict:
        deadline = time.time() + timeout
        job: dict = {}
        while time.time() < deadline:
            _, raw = self.get("/api/job/" + job_id)
            job = json.loads(raw.decode())
            if job["status"] not in ("running", "queued"):
                return job
            time.sleep(0.25)
        self.fail(f"任务超时: {job}")

    # -- tests ------------------------------------------------------------
    def test_index_serves_token(self):
        code, body = self.get("/", token=False)
        self.assertEqual(code, 200)
        html = body.decode("utf-8")
        self.assertIn(self.token, html)
        self.assertNotIn("__QMC_TOKEN__", html)
        self.assertIn("QMC Studio", html)

    def test_api_requires_token(self):
        code, _ = self.get("/api/state", token=False)
        self.assertEqual(code, 403)
        code, raw = self.get("/api/state")
        self.assertEqual(code, 200)
        state = json.loads(raw.decode())
        self.assertIn("version", state)
        self.assertIn("lyricSources", state)

    def test_browse(self):
        code, raw = self.get("/api/browse?path=" + urllib.parse.quote(str(self.src)))
        self.assertEqual(code, 200)
        data = json.loads(raw.decode())
        self.assertEqual(Path(data["path"]).resolve(), self.src.resolve())
        names = {f["name"] for f in data["files"]}
        self.assertIn("pc_map.mflac", names)

    def test_browse_bad_path_falls_back_home(self):
        code, raw = self.get("/api/browse?path=" + urllib.parse.quote("Z:\\nope\\nope"))
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw.decode())["path"])

    def test_scan(self):
        code, data = self.post("/api/scan", {"paths": [str(self.src)], "recursive": True})
        self.assertEqual(code, 200)
        self.assertEqual(len(data["files"]), 10)
        kinds = {f["name"]: f["kind"] for f in data["files"]}
        self.assertEqual(kinds["netease.ncm"], "ncm")
        self.assertEqual(kinds["pc_map.mflac"], "qmc")

    def test_scan_without_path(self):
        code, data = self.post("/api/scan", {"paths": []})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_convert_job(self):
        _, scan_data = self.post("/api/scan", {"paths": [str(self.src)]})
        files = [f["path"] for f in scan_data["files"]]
        out = self.work / "out"
        code, data = self.post("/api/convert", {
            "paths": [str(self.src)], "files": files, "outDir": str(out),
            "template": "{artist} - {title}", "writeTags": True,
        })
        self.assertEqual(code, 200)
        job = self.wait_job(data["jobId"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["done"], len(files))
        statuses = {Path(item["name"]).name: item["status"] for item in job["items"]}
        self.assertEqual(statuses["pc_map.mflac"], "converted")
        self.assertEqual(statuses["netease.ncm"], "converted")
        self.assertEqual(statuses["nokey_stag.qmc0"], "failed")
        self.assertTrue(any(p.suffix == ".flac" for p in out.iterdir()))
        self.assertIn("任务结束", " ".join(job["log"]))

    def test_convert_without_files(self):
        code, data = self.post("/api/convert", {"files": []})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_job_not_found(self):
        code, raw = self.get("/api/job/deadbeef")
        self.assertEqual(code, 404)

    def test_cancel_unknown_job(self):
        code, data = self.post("/api/job/deadbeef/cancel", {})
        self.assertEqual(code, 404)

    def test_lyrics_search_requires_keyword(self):
        code, data = self.post("/api/lyrics/search", {"keyword": ""})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_lyrics_fetch_requires_id(self):
        code, data = self.post("/api/lyrics/fetch", {"id": ""})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_lyrics_save(self):
        target = self.work / "x.lrc"
        code, data = self.post("/api/lyrics/save",
                               {"lrc": "[00:01.00]词", "target": str(target)})
        self.assertEqual(code, 200)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "[00:01.00]词\n")

    def test_lyrics_save_without_target(self):
        code, data = self.post("/api/lyrics/save", {"lrc": "[00:01.00]词"})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_lyrics_wrap(self):
        code, data = self.post("/api/lyrics/wrap",
                               {"text": "甲\n乙", "interval": 1.0, "start": 0.5})
        self.assertEqual(code, 200)
        self.assertEqual(data["lrc"], "[00:00.50]甲\n[00:01.50]乙\n")
        self.assertEqual(data["lines"], 2)

    def test_lyrics_wrap_requires_text(self):
        code, data = self.post("/api/lyrics/wrap", {"text": "  "})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_lyrics_wrap_rejects_bad_numbers(self):
        code, data = self.post("/api/lyrics/wrap", {"text": "甲", "interval": "abc"})
        self.assertIn("error", data)

    def test_lyrics_shift(self):
        code, data = self.post("/api/lyrics/shift", {"lrc": "[00:01.00]甲", "by": -0.5})
        self.assertEqual(code, 200)
        self.assertEqual(data["lrc"], "[00:00.50]甲\n")

    def test_lyrics_import(self):
        path = self.work / "import.lrc"
        path.write_text("[00:01.00]甲\n[00:02.00]乙\n", encoding="utf-8")
        code, data = self.post("/api/lyrics/import", {"path": str(path)})
        self.assertEqual(code, 200)
        self.assertEqual(data["lines"], 2)
        self.assertTrue(data["timed"])

    def test_lyrics_import_missing_file(self):
        code, data = self.post("/api/lyrics/import", {"path": str(self.work / "nope.lrc")})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_lyrics_save_with_embed(self):
        import shutil as _shutil

        from qmcstudio.samples import encode_with_ffmpeg, sine_wav
        from qmcstudio.tags import read_tags

        if not _shutil.which("ffmpeg"):
            self.skipTest("需要 ffmpeg 生成 mp3")
        audio = self.work / "embed.mp3"
        audio.write_bytes(encode_with_ffmpeg(sine_wav(0.3), "mp3", self.work))
        code, data = self.post("/api/lyrics/save", {
            "lrc": "[00:01.00]甲", "audio": str(audio), "embed": True,
        })
        self.assertEqual(code, 200)
        self.assertTrue(data.get("embedded"), data)
        self.assertIn("甲", read_tags(audio).lyrics)

    def test_about(self):
        code, data = self.post("/api/about", {}) if False else self.get("/api/about")
        self.assertEqual(code, 200)
        payload = json.loads(data.decode())
        self.assertEqual(payload["name"], "QMC Studio")
        self.assertIn("version", payload)
        self.assertEqual(payload["developer"], "近江汐莉")
        self.assertIn("DeepSeek", payload["model"]["name"])
        self.assertIn("github.com", payload["repo"])
        self.assertTrue(payload["acknowledgements"])
        self.assertEqual(len(payload["formats"]["kugou"]), 4)

    def test_license_text(self):
        code, data = self.get("/api/license")
        self.assertEqual(code, 200)
        payload = json.loads(data.decode())
        self.assertTrue(payload["text"].startswith("MIT License"))
        self.assertIn("Additional Terms", payload["text"])
        self.assertIn("近江汐莉", payload["text"])
        self.assertNotIn("Oumi", payload["text"])

    def test_static_assets(self):
        for path, expected in (("/assets/logo.jpg", "image/jpeg"),
                               ("/assets/favicon.png", "image/png"),
                               ("/favicon.ico", "image/png")):
            code, body = self.get(path)
            self.assertEqual(code, 200, path)
            self.assertGreater(len(body), 1000, path)

    def test_asset_traversal_blocked(self):
        for path in ("/assets/../index.html", "/assets/..%2findex.html",
                     "/assets/.hidden", "/assets/nope.jpg"):
            code, _ = self.get(path)
            self.assertEqual(code, 404, path)

    def test_preview(self):
        code, data = self.post("/api/preview", {"path": str(self.src / "netease.ncm")})
        self.assertEqual(code, 200)
        self.assertEqual(data["name"], "netease.ncm")

    def test_preview_missing(self):
        code, data = self.post("/api/preview", {"path": str(self.work / "nope.mp3")})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_reveal_missing(self):
        code, data = self.post("/api/reveal", {"path": str(self.work / "nope")})
        self.assertEqual(code, 200)
        self.assertIn("error", data)

    def test_unknown_route(self):
        code, _ = self.get("/api/whatever")
        self.assertEqual(code, 404)
        code, _ = self.post("/api/whatever", {})
        self.assertEqual(code, 404)

    def test_bad_json(self):
        req = urllib.request.Request(self.base + "/api/scan", data=b"{not json",
                                     headers={"X-QMC-Token": self.token,
                                              "Content-Type": "application/json"},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                code = resp.status
        except urllib.error.HTTPError as exc:
            with exc:
                code = exc.code
        self.assertEqual(code, 400)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
