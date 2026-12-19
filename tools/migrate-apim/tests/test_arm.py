"""Transport behaviour.

A collection is dozens of serial round trips. How the client behaves when one of
them misbehaves decides whether the whole run survives.
"""

import urllib.error

import pytest

from migrate_apim.arm import ArmClient, ArmError, _reason


class _Client(ArmClient):
    """An ArmClient with a canned transport and no token acquisition."""

    def __init__(self, failures, **kwargs):
        super().__init__(**kwargs)
        self._failures = list(failures)
        self.attempts = 0
        self._token = "token"
        self._token_expiry = 2**31

    def _open(self, *_args, **_kwargs):
        self.attempts += 1
        if self._failures:
            raise self._failures.pop(0)
        return _Response()


class _Response:
    status = 200
    headers: dict = {}

    def read(self):
        return b'{"value": []}'

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("migrate_apim.arm.time.sleep", lambda _seconds: None)


def client(failures, **kwargs):
    instance = _Client(failures, **kwargs)
    import migrate_apim.arm as arm

    # Route urlopen through the canned transport.
    original = arm.urllib.request.urlopen
    arm.urllib.request.urlopen = instance._open
    instance._restore = lambda: setattr(arm.urllib.request, "urlopen", original)
    return instance


class TestTransportErrors:
    """Regression: a socket timeout escaped uncaught and aborted a collection.

    TimeoutError is an OSError, not a URLError, so catching only URLError let it
    propagate out of request() and kill the whole run.
    """

    def test_a_socket_timeout_is_retried_not_raised(self):
        arm_client = client([TimeoutError("timed out"), TimeoutError("timed out")])
        try:
            response = arm_client.request("GET", "/subscriptions/x", api_version="2025-09-01-preview")
            assert response.ok
            assert arm_client.attempts == 3
        finally:
            arm_client._restore()

    def test_a_connection_error_is_retried(self):
        arm_client = client([ConnectionResetError("reset")])
        try:
            assert arm_client.request("GET", "/x", api_version="v").ok
        finally:
            arm_client._restore()

    def test_a_url_error_is_still_retried(self):
        arm_client = client([urllib.error.URLError("unreachable")])
        try:
            assert arm_client.request("GET", "/x", api_version="v").ok
        finally:
            arm_client._restore()

    def test_exhausting_retries_raises_a_clear_error_not_a_traceback(self):
        arm_client = client([TimeoutError("timed out")] * 10, max_retries=2)
        try:
            with pytest.raises(ArmError) as excinfo:
                arm_client.request("GET", "/subscriptions/x", api_version="v")
            assert "timed out" in str(excinfo.value)
            assert arm_client.attempts == 3  # the first try plus two retries
        finally:
            arm_client._restore()

    def test_retries_are_bounded(self):
        arm_client = client([TimeoutError("t")] * 50, max_retries=3)
        try:
            with pytest.raises(ArmError):
                arm_client.request("GET", "/x", api_version="v")
            assert arm_client.attempts == 4
        finally:
            arm_client._restore()


class TestReason:
    def test_url_error_reports_its_reason(self):
        assert _reason(urllib.error.URLError("unreachable")) == "unreachable"

    def test_a_bare_timeout_still_reports_something(self):
        assert _reason(TimeoutError()) == "TimeoutError"
        assert _reason(TimeoutError("timed out")) == "timed out"


class _Opened:
    """What the one request that leaves the management plane was given."""

    def __init__(self, body=b"{}", status=200):
        self.body, self.status = body, status
        self.requests: list = []
        self.handlers: list = []

    def opener(self, *handlers):
        self.handlers = list(handlers)
        return self

    def open(self, request, timeout=None):  # noqa: A003 - mirrors urllib's name
        self.requests.append((request, timeout))
        return self

    def read(self, _limit=None):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def opened(monkeypatch):
    import migrate_apim.arm as arm

    instance = _Opened()
    monkeypatch.setattr(arm.urllib.request, "build_opener", instance.opener)
    return instance


class TestFetchingAnExportedDocument:
    """The only request this tool makes outside ARM, and how it is bounded.

    APIM exports an API definition to a storage blob and hands back a SAS URI,
    so the document can only be had by fetching that URI. The URI is itself a
    credential and the host is not ARM, which is why this is not a method on
    the client that carries the operator's token.
    """

    LINK = "https://apimgmtst0000.blob.core.windows.net/api-export/orders.json?sig=REDACTED"

    def test_nothing_of_ours_is_sent_with_it(self, opened):
        from migrate_apim.arm import fetch_document

        fetch_document(self.LINK)
        [(request, timeout)] = opened.requests
        assert request.full_url == self.LINK
        assert not [name for name in request.headers if name.lower() in
                    ("authorization", "cookie", "x-ms-authorization-auxiliary")]
        assert timeout and timeout <= 60

    def test_no_redirect_is_followed(self, opened):
        """ARM named a host; a 302 names another, and nothing vouches for it."""
        from migrate_apim.arm import _NoRedirect, fetch_document

        fetch_document(self.LINK)
        assert any(isinstance(handler, _NoRedirect) for handler in opened.handlers)
        assert _NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere") is None

    def test_plaintext_is_refused(self):
        from migrate_apim.arm import DocumentError, fetch_document

        with pytest.raises(DocumentError) as raised:
            fetch_document("http://apimgmtst0000.blob.core.windows.net/x?sig=REDACTED")
        assert "https" in str(raised.value)

    def test_an_answer_larger_than_the_ceiling_is_not_read_in(self, opened):
        from migrate_apim.arm import DocumentError, fetch_document

        opened.body = b"x" * 1025
        with pytest.raises(DocumentError) as raised:
            fetch_document(self.LINK, max_bytes=1024)
        assert "larger than" in str(raised.value)

    def test_a_failure_does_not_quote_the_link(self, opened, monkeypatch):
        """The link is the credential, and this tool's errors are quoted into
        step details, journals and bug reports."""
        import migrate_apim.arm as arm
        from migrate_apim.arm import DocumentError, fetch_document

        def refuse(*_args, **_kwargs):
            raise urllib.error.HTTPError(self.LINK, 403, "Forbidden", {}, None)

        monkeypatch.setattr(opened, "open", refuse)
        with pytest.raises(DocumentError) as raised:
            fetch_document(self.LINK)
        assert "403" in str(raised.value)
        assert "sig=" not in str(raised.value)
