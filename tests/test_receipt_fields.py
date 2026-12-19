"""The five-field receipt law on every path where the model call dies.

The collaboration record settles the receipt for one dispatch as exactly five
safe fields: stage, HTTP status class, content type, byte count and the redacted
exception category — and no payload bytes, tokens or header values anywhere.

PR #24 pinned the decode-level receipt's stage/status/content_type/bytes. This
file pins the two fields the record adds: the status class and the redacted
exception category, plus the transport-level receipt that previously named only
stage and status. The line layout keeps PR #24's pinned
`status=... content_type=... bytes=...` core contiguous, so the two PRs compose.

No network access. Tokens below are synthetic and asserted absent from output.
"""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from aurex_ai_agent import request_json
from aurex_http_diagnostics import decode_json_response, extract_choice_content, status_class

BODY_MARKER = 'SENSITIVE_RESPONSE_BODY_DO_NOT_LOG'
TOKEN = 'ghs_FAKE_TOKEN_DO_NOT_LOG_0123456789'
HOST_MARKER = 'internal-host-name-do-not-log.example'
MODELS_URL = 'https://models.github.ai/inference/chat/completions'


class StatusClassTests(unittest.TestCase):
    def test_known_codes_classify(self):
        self.assertEqual(status_class(200), '2xx')
        self.assertEqual(status_class(403), '4xx')
        self.assertEqual(status_class(503), '5xx')

    def test_unknown_inputs_are_reported_not_crushed(self):
        self.assertEqual(status_class(None), 'unknown')
        self.assertEqual(status_class('503'), 'unknown')
        self.assertEqual(status_class(99), 'unknown')
        self.assertEqual(status_class(600), 'unknown')


class DecodeReceiptLawTests(unittest.TestCase):
    def test_receipt_names_all_five_fields(self):
        with self.assertRaises(ValueError) as raised:
            decode_json_response(b'OK', 200, 'text/plain; charset=utf-8', 'model')
        message = str(raised.exception)
        for field in ('stage=model', 'status=200', 'status_class=2xx',
                      'content_type=text/plain', 'bytes=2',
                      'type=JSONDecodeError'):
            self.assertIn(field, message)
        self.assertIn('AUREX_INVALID_JSON', message)

    def test_truncated_and_unicode_bodies_get_distinct_categories(self):
        cases = [
            (b'{"choices": [{"message": {"content": "par', 'application/json',
             'JSONDecodeError'),
            (b'\xff\xfe\x00OK', 'text/plain', 'UnicodeDecodeError'),
        ]
        for raw, ctype, category in cases:
            with self.subTest(category=category):
                with self.assertRaises(ValueError) as raised:
                    decode_json_response(raw, 200, ctype, 'model')
                message = str(raised.exception)
                self.assertIn('type=' + category, message)
                self.assertIn('AUREX_INVALID_JSON', message)
                self.assertNotIn(BODY_MARKER, message)

    def test_exception_category_is_redacted(self):
        """The category names the exception type, never its message text."""
        with self.assertRaises(ValueError) as raised:
            decode_json_response(
                (BODY_MARKER + ' trailing junk {').encode(), 200,
                'application/json', 'model')
        message = str(raised.exception)
        self.assertIn('type=JSONDecodeError', message)
        self.assertNotIn(BODY_MARKER, message)
        self.assertNotIn('Expecting', message)


class _StubResponse:
    """Minimal stand-in for the object urlopen returns."""

    def __init__(self, status, body, content_type):
        self.status = status
        self._body = body
        self.headers = {'Content-Type': content_type}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class HTTPErrorReceiptLawTests(unittest.TestCase):
    def _http_error(self, code, ctype, body):
        headers = {} if ctype is None else {'Content-Type': ctype}
        return urllib.error.HTTPError(
            MODELS_URL, code, 'Forbidden', headers, io.BytesIO(body))

    def test_model_stage_receipt_carries_all_five_fields(self):
        body = (BODY_MARKER + ' padding').encode()
        err = self._http_error(403, 'text/html; charset=utf-8', body)
        with patch('urllib.request.urlopen', side_effect=err):
            with self.assertRaises(RuntimeError) as raised:
                request_json(MODELS_URL, TOKEN, payload={'x': 1})
        message = str(raised.exception)
        for field in ('stage=model', 'status=403', 'status_class=4xx',
                      'content_type=text/html',
                      'bytes=' + str(len(body)), 'type=HTTPError'):
            self.assertIn(field, message)
        self.assertIn('AUREX_HTTP_FAILURE', message)
        self.assertNotIn(BODY_MARKER, message)
        self.assertNotIn(TOKEN, message)
        self.assertNotIn('Authorization', message)
        self.assertNotIn('Forbidden', message)

    def test_missing_content_type_reports_none_not_a_crash(self):
        body = b'<html>maintenance</html>'
        err = self._http_error(503, None, body)
        with patch('urllib.request.urlopen', side_effect=err):
            with self.assertRaises(RuntimeError) as raised:
                request_json('https://api.github.com/repos/x/y/z', TOKEN)
        message = str(raised.exception)
        self.assertIn('stage=github', message)
        self.assertIn('status=503', message)
        self.assertIn('status_class=5xx', message)
        self.assertIn('content_type=none', message)
        self.assertIn('bytes=' + str(len(body)), message)
        self.assertIn('AUREX_HTTP_FAILURE', message)
        self.assertNotIn('<html>', message)

    def test_receipt_is_raised_when_error_body_cannot_be_read(self):
        """A unreadable error body degrades to bytes=0, never to a leak."""
        err = self._http_error(500, 'text/plain', b'')
        err.fp = None  # simulate a transport that handed over no body at all
        with patch('urllib.request.urlopen', side_effect=err):
            with self.assertRaises(RuntimeError) as raised:
                request_json(MODELS_URL, TOKEN)
        message = str(raised.exception)
        self.assertIn('status=500', message)
        self.assertIn('status_class=5xx', message)
        self.assertIn('type=HTTPError', message)
        self.assertIn('AUREX_HTTP_FAILURE', message)

    def test_success_path_is_unchanged(self):
        payload = b'{"choices": [{"message": {"content": "ok"}}]}'
        with patch('urllib.request.urlopen',
                   return_value=_StubResponse(200, payload, 'application/json')):
            self.assertEqual(request_json(MODELS_URL, TOKEN)['choices'][0]
                             ['message']['content'], 'ok')


class _ReadDiesResponse:
    """A 200 response whose body never finishes arriving."""

    def __init__(self, status, content_type):
        self.status = status
        self.headers = {'Content-Type': content_type}

    def read(self):
        raise OSError('connection reset by peer')

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class TransportReceiptLawTests(unittest.TestCase):
    """The call can die before any HTTP status exists. The law still applies."""

    def test_dns_or_tls_death_receipt_carries_all_five_fields(self):
        err = urllib.error.URLError('name resolution failed for ' + HOST_MARKER)
        with patch('urllib.request.urlopen', side_effect=err):
            with self.assertRaises(RuntimeError) as raised:
                request_json(MODELS_URL, TOKEN, payload={'x': 1})
        message = str(raised.exception)
        for field in ('stage=model', 'status=none', 'status_class=unknown',
                      'content_type=none', 'bytes=0', 'type=URLError'):
            self.assertIn(field, message)
        self.assertIn('AUREX_TRANSPORT_FAILURE', message)
        self.assertNotIn(HOST_MARKER, message)
        self.assertNotIn(TOKEN, message)

    def test_timeout_is_its_own_redacted_category(self):
        with patch('urllib.request.urlopen',
                   side_effect=TimeoutError('timed out talking to ' + HOST_MARKER)):
            with self.assertRaises(RuntimeError) as raised:
                request_json(MODELS_URL, TOKEN)
        message = str(raised.exception)
        self.assertIn('type=TimeoutError', message)
        self.assertIn('status=none', message)
        self.assertIn('status_class=unknown', message)
        self.assertIn('AUREX_TRANSPORT_FAILURE', message)
        self.assertNotIn(HOST_MARKER, message)

    def test_read_death_keeps_the_status_it_had_reached(self):
        response = _ReadDiesResponse(200, 'application/json; charset=utf-8')
        with patch('urllib.request.urlopen', return_value=response):
            with self.assertRaises(RuntimeError) as raised:
                request_json(MODELS_URL, TOKEN)
        message = str(raised.exception)
        self.assertIn('stage=model', message)
        self.assertIn('status=200', message)
        self.assertIn('status_class=2xx', message)
        self.assertIn('content_type=application/json', message)
        self.assertIn('bytes=0', message)
        self.assertIn('type=OSError', message)
        self.assertIn('AUREX_TRANSPORT_FAILURE', message)
        self.assertNotIn('connection reset', message)


class ExtractionReceiptLawTests(unittest.TestCase):
    """A 200 body that is not a usable answer still dies with one receipt.

    The last gap before this class: decode_json_response returned parsed JSON
    and the byte count died there, so a well-formed but shapeless body raised a
    bare KeyError/IndexError from the agent with no receipt at all.
    """

    BODY = b'{"error": {"code": "rate_limited", "message": "' + BODY_MARKER.encode() + b'"}}'

    def _decode(self, raw=BODY, ctype='application/json; charset=utf-8'):
        return decode_json_response(raw, 200, ctype, 'model')

    def test_missing_choices_names_all_five_fields(self):
        body = self._decode()
        with self.assertRaises(RuntimeError) as raised:
            extract_choice_content(body)
        message = str(raised.exception)
        for field in ('stage=model', 'status=200', 'status_class=2xx',
                      'content_type=application/json',
                      'bytes=' + str(len(self.BODY)), 'type=KeyError'):
            self.assertIn(field, message)
        self.assertIn('AUREX_EXTRACTION_FAILURE', message)

    def test_empty_choices_is_an_index_failure_not_a_silent_success(self):
        raw = b'{"choices": []}'
        body = self._decode(raw)
        with self.assertRaises(RuntimeError) as raised:
            extract_choice_content(body)
        message = str(raised.exception)
        self.assertIn('type=IndexError', message)
        self.assertIn('bytes=' + str(len(raw)), message)
        self.assertIn('AUREX_EXTRACTION_FAILURE', message)

    def test_shape_failures_are_redacted_categories(self):
        cases = [
            (b'{"choices": "nope"}', 'TypeError'),
            (b'{"choices": [{"message": "not-a-dict"}]}', 'TypeError'),
            (b'{"choices": [{"message": {"content": null}}]}',
             'NonTextContent'),
            (b'{"choices": [{"message": {"content": "   "}}]}',
             'EmptyContent'),
        ]
        for raw, category in cases:
            with self.subTest(category=category):
                with self.assertRaises(RuntimeError) as raised:
                    extract_choice_content(self._decode(raw))
                message = str(raised.exception)
                self.assertIn('type=' + category, message)
                self.assertIn('status_class=2xx', message)
                self.assertIn('bytes=' + str(len(raw)), message)
                self.assertNotIn(BODY_MARKER, message)

    def test_request_keeps_the_receipt_attached_to_the_body(self):
        payload = b'{"object": "list", "choices": []}'
        with patch('urllib.request.urlopen',
                   return_value=_StubResponse(200, payload,
                                              'application/json; charset=utf-8')):
            result = request_json(MODELS_URL, TOKEN, payload={'x': 1})
        self.assertEqual(result.receipt['status'], 200)
        self.assertEqual(result.receipt['status_class'], '2xx')
        self.assertEqual(result.receipt['content_type'], 'application/json')
        self.assertEqual(result.receipt['bytes'], len(payload))
        with self.assertRaises(RuntimeError) as raised:
            extract_choice_content(result)
        self.assertIn('bytes=' + str(len(payload)), str(raised.exception))

    def test_unreceipted_plain_dict_still_names_a_field_for_every_slot(self):
        """Callers that inject a plain dict get honest none/0, never a blank."""
        with self.assertRaises(RuntimeError) as raised:
            extract_choice_content({'error': 'shape'})
        message = str(raised.exception)
        for field in ('stage=model', 'status=none', 'status_class=unknown',
                      'content_type=none', 'bytes=0', 'type=KeyError'):
            self.assertIn(field, message)

    def test_agent_does_not_post_a_comment_on_a_shapeless_200(self):
        import aurex_ai_agent as agent
        calls = []
        shapeless = decode_json_response(self.BODY, 200, 'application/json',
                                         'model')

        def fake_request(url, token, payload=None):
            calls.append(url)
            if url == agent.MODELS:
                return shapeless
            if "/contents/" in url:
                return {"content": ""}
            if url.endswith("/comments"):
                return {"id": 99}
            return {"number": 6, "title": "t", "body": "b"}

        event = json.dumps({"action": "opened",
                            "issue": {"number": 6, "title": "t", "body": "b"}})
        with tempfile.TemporaryDirectory() as directory:
            event_file = Path(directory) / "event.json"
            event_file.write_text(event)
            env = {"GITHUB_TOKEN": "fake-token",
                   "GITHUB_REPOSITORY": "example/Aurex",
                   "GITHUB_EVENT_PATH": str(event_file)}
            with patch.dict(os.environ, env), \
                    patch.object(agent, "request_json", side_effect=fake_request), \
                    patch.object(agent, "STATE",
                                 Path(directory) / "receipt.json"):
                with self.assertRaises(RuntimeError) as raised:
                    agent.run()
        message = str(raised.exception)
        self.assertIn('AUREX_EXTRACTION_FAILURE', message)
        self.assertIn('bytes=' + str(len(self.BODY)), message)
        self.assertFalse(any(url.endswith('/comments') for url in calls))
        self.assertNotIn(BODY_MARKER, message)


class FailureReceiptTests(unittest.TestCase):
    """The outermost handler: one dispatch leaves one receipt, never raw text.

    Before this handler, a death at a stage the model call never reached (event
    parse, source fetch, comment POST) printed the exception's own text, which
    can carry a URL, a host, a body fragment or a token into the workflow log.
    """

    def test_receipted_failure_passes_through_unchanged(self):
        import aurex_ai_agent as agent
        receipt = ('AUREX_HTTP_FAILURE stage=model status=403 status_class=4xx '
                   'content_type=text/html bytes=12 type=HTTPError')
        line = agent.failure_receipt(RuntimeError(receipt))
        self.assertEqual('AUREX_AI_FAILED type=RuntimeError detail=' + receipt, line)

    def test_unreceipted_failure_is_named_by_category_not_text(self):
        import aurex_ai_agent as agent
        line = agent.failure_receipt(
            ValueError('cannot parse ' + BODY_MARKER + ' from ' + HOST_MARKER))
        for field in ('stage=agent', 'status=none', 'status_class=unknown',
                      'content_type=none', 'bytes=0', 'type=ValueError'):
            self.assertIn(field, line)
        self.assertNotIn(BODY_MARKER, line)
        self.assertNotIn(HOST_MARKER, line)
        self.assertNotIn(TOKEN, line)

    def test_main_prints_one_receipt_and_exits_nonzero(self):
        import contextlib
        import aurex_ai_agent as agent
        stderr = io.StringIO()
        with patch.object(agent, 'run',
                          side_effect=KeyError('issue ' + BODY_MARKER)), \
                contextlib.redirect_stderr(stderr):
            code = agent.main()
        self.assertEqual(1, code)
        line = stderr.getvalue()
        self.assertEqual(1, line.strip().count('\n') + 1)
        self.assertIn('stage=agent', line)
        self.assertIn('status_class=unknown', line)
        self.assertIn('bytes=0', line)
        self.assertIn('type=KeyError', line)
        self.assertNotIn(BODY_MARKER, line)

    def test_main_passes_a_receipted_failure_through(self):
        import contextlib
        import aurex_ai_agent as agent
        receipt = ('AUREX_TRANSPORT_FAILURE stage=model status=none '
                   'status_class=unknown content_type=none bytes=0 type=URLError')
        stderr = io.StringIO()
        with patch.object(agent, 'run', side_effect=RuntimeError(receipt)), \
                contextlib.redirect_stderr(stderr):
            code = agent.main()
        self.assertEqual(1, code)
        self.assertIn(receipt, stderr.getvalue())
        self.assertIn('AUREX_AI_FAILED type=RuntimeError', stderr.getvalue())

    def test_config_death_is_a_receipt_too(self):
        import contextlib
        import aurex_ai_agent as agent
        stderr = io.StringIO()
        with patch.dict(os.environ, {'GITHUB_TOKEN': '', 'GITHUB_REPOSITORY': ''}), \
                contextlib.redirect_stderr(stderr):
            code = agent.main()
        self.assertEqual(1, code)
        line = stderr.getvalue()
        self.assertIn('AUREX_CONFIG_MISSING', line)
        self.assertIn('bytes=0', line)
        self.assertNotIn('GITHUB_TOKEN and', line)


if __name__ == '__main__':
    unittest.main()
