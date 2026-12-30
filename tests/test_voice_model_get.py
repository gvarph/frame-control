"""Offline speech model responses through the real GET handler."""
import sandbox  # noqa: F401
import io
import json
import sys
import tempfile
import unittest
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import server  # noqa: E402


class VoiceModelGet(unittest.TestCase):
    name = 'onnx/decoder_model_merged_quantized.onnx'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        (folder / 'onnx').mkdir()
        self.model = folder / self.name
        self.data = bytes(range(251)) * 9001
        self.model.write_bytes(self.data)
        (folder / 'config.json').write_bytes(b'{}')
        pins = {self.name: (len(self.data), 'decoder'), 'config.json': (2, 'config')}
        (folder / server.frame_voice.MARKER).write_text(json.dumps({k: v[1] for k, v in pins.items()}))
        files = patch.multiple(server.frame_voice, model_dir=lambda: folder, FILES=pins)
        files.start()
        self.addCleanup(files.stop)

    def get(self, name, host='localhost', on_body=None):
        self.writes = []
        self.output = io.BytesIO()

        def write(data):
            if self.output.tell():
                self.writes.append(len(data))
                if on_body:
                    on_body()
            return self.output.write(data)

        h = self.handler = object.__new__(server.Handler)
        h.path = server.VOICE_MODEL_PREFIX + name
        h.requestline = 'GET ' + h.path + ' HTTP/1.0'
        h.request_version, h.command = 'HTTP/1.0', 'GET'
        h.headers = {'Host': host}
        h.log_message = lambda *args: None
        h.wfile = SimpleNamespace(write=write, flush=self.output.flush)
        h.do_GET()
        head, body = self.output.getvalue().split(b'\r\n\r\n', 1)
        status, headers = head.split(b'\r\n', 1)
        return int(status.split()[1]), BytesParser().parsebytes(headers), body

    def test_bounded_writes_exact_bytes_and_headers(self):
        for name, data, mime in [(self.name, self.data, 'application/octet-stream'),
                                 ('config.json', b'{}', 'application/json')]:
            with self.subTest(name=name):
                status, headers, body = self.get(name)
                self.assertEqual(status, 200)
                self.assertEqual(body, data)
                self.assertEqual(headers['Content-Type'], mime)
                self.assertEqual(headers['Content-Length'], str(len(data)))
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(headers['X-Frame-Options'], 'DENY')
                self.assertEqual(headers['Content-Security-Policy'], "frame-ancestors 'none'")
                self.assertLessEqual(max(self.writes), 512 * 1024)

    def test_local_allowlist_and_readiness(self):
        self.assertEqual(self.get(self.name, host='example.invalid')[0], 403)
        for name in ('verified.json', 'onnx/../config.json', '../config.json'):
            self.assertEqual(self.get(name)[0], 404)
        self.model.write_bytes(b'truncated')
        self.assertEqual(self.get(self.name)[0], 404)
        self.model.unlink()
        self.assertEqual(self.get('config.json')[0], 404)

    def test_changed_between_validation_and_open(self):
        lookup = server.frame_voice.model_file

        def changed(name):
            path = lookup(name)
            if removed:
                path.unlink()
            else:
                path.write_bytes(b'changed')
            return path

        with patch.object(server.frame_voice, 'model_file', changed):
            for removed in (False, True):
                self.model.write_bytes(self.data)
                status, _, body = self.get(self.name)
                self.assertEqual(status, 404)
                self.assertEqual(json.loads(body), {"error": "the speech model isn't downloaded"})

    def test_growth_cannot_extend_the_response(self):
        def grow():
            if len(self.writes) == 1:
                with self.model.open('ab') as out:
                    out.write(b'extra')

        self.assertEqual(self.get(self.name, on_body=grow)[2], self.data)

    def test_interrupted_response_never_appends_an_error(self):
        def interrupt():
            if len(self.writes) == 1 and failure == 'truncate':
                self.model.write_bytes(b'')
            elif len(self.writes) == 2 and failure != 'truncate':
                raise failure()

        for failure in (BrokenPipeError, TimeoutError, 'truncate'):
            with self.subTest(failure=failure):
                self.model.write_bytes(self.data)
                with self.assertRaises(server.ClientGone):
                    self.get(self.name, on_body=interrupt)
                self.assertTrue(self.handler.close_connection)
                head, body = self.output.getvalue().split(b'\r\n\r\n', 1)
                self.assertTrue(head.startswith(b'HTTP/1.0 200 '))
                self.assertEqual(body, self.data[:self.writes[0]])
