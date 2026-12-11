#!/usr/bin/env python3
"""Collect original KUKA Center KRL answers into resumable Markdown batches.

Run ``python utils/krl/collect_krl_qa.py --dry-run`` first. Live runs read the
KUKACENTER_ACCOUT and KUKACENTER_PASSWORD values from utils/krl/.env beside this
script or the checkout that owns the linked assets/KUKA directory.
COLLECT_CONCURRENCY in that file sets the default concurrent questions
(otherwise 1). Existing environment values take precedence. Use --username and
--concurrency to override their settings. The CLI automatically accepts the
site's login policies and prompts for the image CAPTCHA. Use --auto-captcha
to recognize and submit the four characters with the optional local OCR engine.
Use ``--question-ids "0104, 0205"`` to recollect specific cases and update
their archived answers after verification.

Uses the same signed login, KRL model, streaming, answer check, and saved-answer
endpoints as the site's chat frontend. No browser dependency.
"""

from __future__ import annotations

import argparse
import asyncio
import codecs
import getpass
import hashlib
import json
import logging
import math
import os
import re
import ssl
import sys
import tempfile
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

if __package__:
    from .krl_collection_store import (
        CollectionStore,
        FailedQuestions,
        Question,
        parse_questions,
    )
    from .krlu_pacing import ProjectPacing, retry_after_seconds
    from .solve_captcha import CaptchaError, solve_captcha
else:
    from krl_collection_store import (
        CollectionStore,
        FailedQuestions,
        Question,
        parse_questions,
    )
    from krlu_pacing import ProjectPacing, retry_after_seconds
    from solve_captcha import CaptchaError, solve_captcha


ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = Path(__file__).resolve().with_name(".env")
MAIN_URL = "https://www.kukacenter.com"
CHAT_URL = "https://chat.kukacenter.com"
MODEL = "krl_question_robot"  # The frontend's KRL编程 tab.


@dataclass(frozen=True)
class CollectionProfile:
    """Frontend mode and local defaults shared by the chatbot collectors."""

    key: str
    mode: str
    robot_model: str | None
    questions: Path
    output: Path
    start: int
    title: str
    answer_path: str
    stream_path: str = "/api/efs/stream"


KRL_PROFILE = CollectionProfile(
    key="krl",
    mode="KRL编程",
    robot_model=MODEL,
    questions=ROOT / "assets/KUKA/KRL/krl_questions_1000.md",
    output=ROOT / "assets/KUKA/KRL/krl_qa_collected.md",
    start=19,
    title="KRL工艺参数问答采集",
    answer_path="/api/krl/selectQuestionInfo",
)

REFUSAL = "**输出答案** 非常抱歉！由于回答中可能涉及敏感词，无法提供答案。请重新输入问答，感谢您的理解和支持！"
FAQ_STREAM_PREFIX = "##FAQ##"
TERMS = (
    f"{MAIN_URL}/policy/kuka_center_legal_statement.html",
    f"{MAIN_URL}/policy/kuka_center_privacy_policy.html",
    f"{MAIN_URL}/policy/kuka_bbs_policy.html",
)
LOG = logging.getLogger("collect_krl_qa")
MAX_FAILED_RUNS_WITHOUT_PROGRESS = 4


class CollectionError(RuntimeError):
    """A failure for which the current answer must not be published."""


class LoginCancelled(CollectionError):
    """The user explicitly cancelled at a login prompt."""


class SessionAccessError(CollectionError):
    """An authentication, proxy access, or TLS failure affects the whole session."""


class LoginRejectedError(SessionAccessError):
    """CAS rejected the login form and the same attempt should not be replayed."""


class ApiRejectedError(CollectionError):
    """An API rejection with a sanitized application code."""

    def __init__(self, path, code):
        self.path = path
        self.code = code
        super().__init__(f"{path}: API rejected request (code={code})")


class RetryableCollectionError(CollectionError):
    """A transient transport or persistence failure; retry the affected stage."""


class RateLimitedError(RetryableCollectionError):
    """The service throttled a request for this account."""


class ConversationTransportError(RetryableCollectionError):
    """The connection failed while opening a new conversation."""


class UnsentStreamRequestError(RetryableCollectionError):
    """The stream connection failed before the HTTP POST could be sent."""


class ChunkedAnswerStreamError(RetryableCollectionError):
    """An answer arrived with incomplete or invalid HTTP framing."""

    def __init__(self, received_bytes: int, elapsed: float):
        self.received_bytes = received_bytes
        super().__init__(
            f"Answer stream interrupted {elapsed:.1f}s after headers with "
            f"{received_bytes} bytes delivered (ChunkedEncodingError). Discarded the stream"
        )


class StreamRetryExhaustedError(CollectionError):
    """Generation retries ended with an interrupted chunked stream."""


class AnswerMismatchError(RetryableCollectionError):
    """The persisted answer does not yet match the completed stream."""


class UnverifiedAnswerError(CollectionError):
    """Fetch retries ended with a mismatch; generation may need to be restarted."""


def _answer_for_comparison(answer: str) -> str:
    """Ignore newline encoding and outer newlines, retaining Markdown spaces."""
    return answer.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def http_failure(exc: Exception, context: str, *, opening_stream=False) -> CollectionError | None:
    """Classify requests errors without exposing URLs, credentials, or bodies."""
    from requests.exceptions import (
        ChunkedEncodingError,
        ConnectionError,
        ConnectTimeout,
        ProxyError,
        ReadTimeout,
        RequestException,
        SSLError,
        Timeout,
    )
    from urllib3.exceptions import (
        ConnectTimeoutError,
        NewConnectionError,
        ReadTimeoutError,
    )
    from urllib3.util.ssl_match_hostname import CertificateError

    if not isinstance(exc, RequestException):
        return None
    # Requests wraps urllib3 and OpenSSL failures. In particular, urllib3's
    # MaxRetryError can keep the original exception in its reason attribute.
    # Inspect types and fixed error codes to avoid exposing request data.
    causes = [exc]
    seen = set()
    timeout = None
    tls_closed = False
    certificate_failed = False
    while causes:
        cause = causes.pop()
        if id(cause) in seen:
            continue
        seen.add(id(cause))
        if isinstance(cause, (ReadTimeout, ReadTimeoutError)):
            timeout = "HTTP read timeout"
        elif isinstance(cause, (ConnectTimeout, ConnectTimeoutError)) and not isinstance(
            cause, NewConnectionError
        ):
            timeout = "HTTP connect timeout"
        elif isinstance(cause, Timeout) and timeout is None:
            timeout = "HTTP read/connect timeout"
        reason = getattr(cause, "reason", None)
        if isinstance(reason, BaseException):
            causes.append(reason)
        if isinstance(cause, (ssl.SSLCertVerificationError, CertificateError)):
            certificate_failed = True
        elif isinstance(cause, ssl.SSLError):
            if reason == "CERTIFICATE_VERIFY_FAILED":
                certificate_failed = True
            elif (
                isinstance(cause, (ssl.SSLEOFError, ssl.SSLZeroReturnError))
                or cause.errno in (ssl.SSL_ERROR_EOF, ssl.SSL_ERROR_ZERO_RETURN)
                or reason == "UNEXPECTED_EOF_WHILE_READING"
            ):
                tls_closed = True
        elif isinstance(cause, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            tls_closed = True
        causes.extend(arg for arg in cause.args if isinstance(arg, BaseException))
        causes.extend(
            nested
            for nested in (cause.__cause__, cause.__context__)
            if nested is not None
        )
    if isinstance(exc, SSLError):
        if certificate_failed:
            return SessionAccessError(f"{context}: TLS certificate verification failed (SSLError)")
        if tls_closed:
            return RetryableCollectionError(f"{context}: TLS connection closed or reset (SSLError)")
        return SessionAccessError(f"{context}: TLS error (SSLError)")
    retryable = isinstance(exc, (ConnectionError, Timeout, ChunkedEncodingError))
    error_type = RetryableCollectionError if retryable else CollectionError
    if opening_stream and isinstance(exc, (ConnectTimeout, ProxyError)):
        # A connect timeout or failure establishing the HTTPS proxy tunnel
        # occurs before the POST. Read failures can occur after submission.
        error_type = UnsentStreamRequestError
    reason = timeout or type(exc).__name__
    if timeout and isinstance(exc, ProxyError):
        reason += " via proxy"
    return error_type(f"{context}: {reason}")


def _settings_file():
    relative_env = Path("utils/krl/.env")
    if ENV_FILE.is_file() or ENV_FILE != ROOT / relative_env:
        return ENV_FILE
    for parent in (ROOT, *ROOT.parents):
        assets = parent / "assets/KUKA"
        if assets.is_dir():
            asset_env = assets.resolve().parent.parent / relative_env
            return asset_env if asset_env.is_file() else ENV_FILE
    return ENV_FILE


def _load_local_settings():
    """Read collector settings without interpolation or environment exports."""
    settings_file = _settings_file()
    if not settings_file.is_file():
        return {}
    try:
        from dotenv import dotenv_values
    except ImportError as exc:
        raise CollectionError(
            "Install python-dotenv: python -m pip install python-dotenv"
        ) from exc
    # Credentials can contain literal ${...}; do not interpolate password text.
    if settings_file != ENV_FILE:
        LOG.info("Loading KUKA collector settings from %s", settings_file)
    return dotenv_values(settings_file, interpolate=False)


def load_concurrency() -> int:
    """Resolve the default from the process environment, collector .env, then 1."""
    if "COLLECT_CONCURRENCY" in os.environ:
        value = os.environ["COLLECT_CONCURRENCY"]
    else:
        value = _load_local_settings().get("COLLECT_CONCURRENCY")
    if value is None:
        return 1
    try:
        concurrency = int(value)
    except (TypeError, ValueError):
        raise CollectionError("COLLECT_CONCURRENCY must be a positive integer") from None
    if concurrency < 1:
        raise CollectionError("COLLECT_CONCURRENCY must be a positive integer")
    return concurrency


def load_credentials(username=None):
    """Read login settings without exporting unrelated .env values or logging secrets."""
    settings = _load_local_settings()
    account = (
        username
        or os.environ.get("KUKACENTER_ACCOUT")
        or settings.get("KUKACENTER_ACCOUT")
        or "13918961550"
    )
    password = os.environ.get(
        "KUKACENTER_PASSWORD", settings.get("KUKACENTER_PASSWORD")
    )
    return account, password


class LoginForm(HTMLParser):
    """Extract the CAS form's hidden flow fields, without running page scripts."""

    def __init__(self, html: str):
        super().__init__()
        self.in_form = False
        self.found = False
        self.fields: dict[str, str] = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form" and attributes.get("id") == "fm1":
            self.in_form = self.found = True
        elif tag == "input" and self.in_form:
            if attributes.get("type") == "hidden" and attributes.get("name"):
                self.fields[attributes["name"]] = attributes.get("value") or ""

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False


@contextmanager
def output_lock(output: Path):
    """Hold an OS lock, released even after a crash, for this output series."""
    output.parent.mkdir(parents=True, exist_ok=True)
    lock_path = output.with_name(f".{output.stem}.lock")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise CollectionError(f"Another collector owns {output}") from exc
        else:
            import fcntl

            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise CollectionError(f"Another collector owns {output}") from exc
        locked = True
        yield
    finally:
        if locked and os.name == "nt":
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        os.close(descriptor)
        # Keep the lock inode: unlinking permits another process to evade it.


def read_stream(response, timeout: float) -> str:
    """Decode full raw Markdown; an interrupted stream is never a success."""
    from requests.exceptions import ChunkedEncodingError

    content_type = response.headers.get("Content-Type", "").lower()
    if "json" in content_type or "html" in content_type:
        error_type = SessionAccessError if "html" in content_type else CollectionError
        raise error_type(
            "Chat returned an error/login document instead of an answer"
        )
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    parts = []
    received_bytes = 0
    started = time.monotonic()
    deadline = started + timeout
    try:
        for chunk in response.iter_content(chunk_size=4096):
            if time.monotonic() > deadline:
                raise CollectionError("Answer exceeded --answer-timeout; nothing saved")
            if chunk:
                received_bytes += len(chunk)
                parts.append(decoder.decode(chunk))
    except ChunkedEncodingError as exc:
        raise ChunkedAnswerStreamError(
            received_bytes, time.monotonic() - started
        ) from exc
    except Exception as exc:
        failure = http_failure(
            exc, "Answer stream interrupted; incomplete answer discarded"
        )
        if failure is None:
            raise
        raise failure from exc
    parts.append(decoder.decode(b"", final=True))
    answer = "".join(parts)
    if not answer.strip():
        raise CollectionError("Chat returned an empty answer; nothing saved")
    return answer


class KukaClient:
    def __init__(
        self, session, request_timeout=180.0, answer_timeout=900.0,
        retries=3, retry_delay=5.0, *, profile=KRL_PROFILE, diagnostics_dir=None,
        recover_saved_answer=False, auto_captcha=False,
    ):
        self.session = session
        self.request_timeout = request_timeout
        self.answer_timeout = answer_timeout
        self.retries = retries
        self.retry_delay = retry_delay
        self.profile = profile
        self.diagnostics_dir = Path(diagnostics_dir) if diagnostics_dir is not None else None
        self.recover_saved_answer = recover_saved_answer and profile.key == "kqa"
        self.auto_captcha = auto_captcha
        self.project_pacing = None
        self._diagnosed_generations = set()
        self._conversation_lock = Lock()
        self._used_conversations = set()

    def retry(self, operation, action):
        """Bound transport/persistence retries with a sanitized reason and backoff."""
        delay = min(self.retry_delay, 60.0)
        for attempt in range(self.retries + 1):
            if attempt:
                LOG.info("Retrying %s (attempt %d/%d)", operation, attempt + 1, self.retries + 1)
            try:
                return action()
            except RetryableCollectionError as exc:
                if attempt == self.retries:
                    if isinstance(exc, ChunkedAnswerStreamError):
                        error_type = StreamRetryExhaustedError
                    elif isinstance(exc, AnswerMismatchError):
                        error_type = UnverifiedAnswerError
                    elif isinstance(exc, (RateLimitedError, ConversationTransportError)):
                        error_type = type(exc)
                    else:
                        error_type = CollectionError
                    raise error_type(
                        f"{operation} failed after {attempt + 1} attempt(s): {exc}"
                    ) from exc
                LOG.warning(
                    "%s failed (attempt %d/%d): %s; retrying in %g seconds",
                    operation, attempt + 1, self.retries + 1, exc, delay,
                )
                time.sleep(delay)
                delay = min(delay * 2, 60.0)

    def request(self, method, url, *, deadline=None, **kwargs):
        # No blanket POST retries: callers choose stage boundaries explicitly.
        kwargs.setdefault("timeout", (20, self.request_timeout))
        address = urlsplit(url)
        if address.hostname == "chat.kukacenter.com":
            kwargs.setdefault(
                "headers", {"Origin": CHAT_URL, "Referer": CHAT_URL + "/"}
            )
        if self.project_pacing:
            if not self.project_pacing.wait_for_service(deadline):
                raise RateLimitedError("Service cooldown extends beyond project preparation deadline")
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CollectionError("Project preparation exceeded --answer-timeout; nothing saved")
                kwargs["timeout"] = tuple(min(seconds, remaining) for seconds in kwargs["timeout"])
        try:
            response = self.session.request(method, url, **kwargs)
        except Exception as exc:
            failure = http_failure(
                exc, f"{method} {address.path}",
                opening_stream=(address.scheme == "https" and kwargs.get("stream", False)
                                and kwargs.get("allow_redirects") is False),
            )
            if failure is not None:
                raise failure from exc
            raise CollectionError(
                f"{method} {urlsplit(url).path}: {type(exc).__name__}; request failed"
            ) from exc
        if not 200 <= response.status_code < 300:
            response.close()
            error_type = CollectionError
            if (response.status_code == 401 and method == "POST"
                    and address.hostname == "sso.kukacenter.com" and address.path == "/cas/login"):
                raise LoginRejectedError("KUKA Center rejected sign-in (HTTP 401). Check the account and password.")
            if response.status_code in (401, 403, 407):
                error_type = SessionAccessError
            elif response.status_code == 429 and self.project_pacing:
                wait = retry_after_seconds(response.headers.get("Retry-After"))
                self.project_pacing.slow_down("HTTP 429", max(wait, self.retry_delay))
                error_type = RateLimitedError
            elif response.status_code in (408, 429, 500, 502, 503, 504):
                error_type = RetryableCollectionError
            raise error_type(
                f"{method} {address.path}: HTTP {response.status_code}"
            )
        return response

    def api(self, path, payload=None, *, main_site=False, files=None, timeout=None, deadline=None):
        # The main frontend's HTTP wrapper prefixes service paths such as
        # /api-b/... with /api. The unprefixed sign URL returns HTTP 463.
        # Chat has its own /api/... routes and does not use that proxy prefix.
        host = MAIN_URL + "/api" if main_site else CHAT_URL
        options = {} if timeout is None else {"timeout": timeout}
        if deadline is not None:
            options["deadline"] = deadline
        if main_site:
            response = self.request("GET", host + path, params=payload, **options)
        elif files is not None:
            # requests supplies the multipart boundary and Content-Type.
            response = self.request("POST", host + path, files=files, **options)
        else:
            response = self.request("POST", host + path, json=payload or {}, **options)
        with response:
            try:
                data = response.json()
            except ValueError as exc:
                content_type = response.headers.get("Content-Type", "").lower()
                error_type = SessionAccessError if "html" in content_type else CollectionError
                raise error_type(
                    f"{path}: expected JSON; login may have expired"
                ) from exc
        code = str(data.get("code")) if isinstance(data, dict) else ""
        # The frontend reads the training status payload even when this lookup
        # returns code=1, including when there is no training record yet.
        status_lookup = path == "/api/krl/queryStatus" and code == "1"
        if code not in ("0", "200", "ok") and not status_lookup:
            # Only bounded numeric API codes are safe to echo. Never include
            # arbitrary server messages, signed URLs, or response bodies.
            safe_code = code if re.fullmatch(r"-?[0-9]{1,10}", code) else "unavailable"
            if safe_code in ("401", "403", "407"):
                raise SessionAccessError(f"{path}: API rejected request (code={safe_code})")
            raise ApiRejectedError(path, safe_code)
        return data.get("data")

    def _fetch_captcha(self, login_url: str) -> tuple[str, bytes]:
        captcha_uuid = str(uuid.uuid4())
        with self.request(
            "GET",
            "https://sso.kukacenter.com/cas/captcha",
            params={"uuid": captcha_uuid},
            headers={"Referer": login_url},
        ) as response:
            if not response.headers.get("Content-Type", "").lower().startswith("image/"):
                raise CollectionError("Login CAPTCHA endpoint did not return an image")
            return captcha_uuid, response.content

    def _open_login_form(self):
        with self.retry(
            "Open KUKA Center login page",
            lambda: self.request("GET", MAIN_URL + "/chat"),
        ) as response:
            login_url = response.url
            form = LoginForm(response.text)
        if not form.found:
            return login_url, None
        address = urlsplit(login_url)
        if (
            address.scheme != "https"
            or address.hostname != "sso.kukacenter.com"
            or address.path != "/cas/login"
        ):
            raise CollectionError(
                "Unexpected login destination; credentials were not sent"
            )
        if not form.fields.get("execution"):
            raise CollectionError(
                "Login flow token is missing; site interface may have changed"
            )
        return login_url, form

    def _submit_login_form(self, login_url, form, username, password, *, auto_captcha):
        with tempfile.TemporaryDirectory(prefix=f"{self.profile.key}-login-") as temporary:
            captcha_path = Path(temporary) / "captcha.png"
            captcha_uuid, image = self.retry(
                "Fetch KUKA Center CAPTCHA",
                lambda: self._fetch_captcha(login_url),
            )
            captcha_path.write_bytes(image)
            captcha_path.chmod(0o600)
            if auto_captcha:
                try:
                    captcha = solve_captcha(image)
                except CaptchaError as exc:
                    raise CollectionError(str(exc)) from exc
                LOG.info("Read four CAPTCHA characters locally; submitting login")
            else:
                print(
                    f"Open this image and read the site's CAPTCHA: {captcha_path}",
                    flush=True,
                )
                captcha = input("CAPTCHA (4 characters, or blank to cancel): ").strip()
                if not captcha:
                    raise LoginCancelled("Login cancelled at the CAPTCHA prompt")
            if len(captcha) != 4:
                raise CollectionError("A four-character CAPTCHA is required")
            fields = dict(form.fields)
            fields.update(
                username=username,
                # The site's beforeSubmit() applies md5 to the password.
                password=hashlib.md5(
                    password.encode("utf-8"), usedforsecurity=False
                ).hexdigest(),
                loginType="0",
                uuid=captcha_uuid,
                captcha=captcha,
                _eventId="submit",
            )
            with self.request(
                "POST",
                login_url,
                data=fields,
                headers={
                    "Origin": "https://sso.kukacenter.com",
                    "Referer": login_url,
                },
            ) as response:
                if LoginForm(response.text).found or urlsplit(response.url).hostname == "sso.kukacenter.com":
                    raise LoginRejectedError("KUKA Center rejected sign-in. Check the account and password.")

    def login(self, username, password=None, *, accept_terms=False):
        login_url, form = self._open_login_form()
        if form is not None:
            if not accept_terms:
                print("KUKA Center login requires agreement to these site policies:")
                print("\n".join(TERMS))
                if (
                    input("Type yes to accept and continue login: ").strip().lower()
                    != "yes"
                ):
                    raise LoginCancelled("Login cancelled before sending credentials")
            if password is None:
                password = getpass.getpass("KUKA Center password: ")
            if not password:
                raise CollectionError("A password is required")
            try:
                self._submit_login_form(login_url, form, username, password, auto_captcha=self.auto_captcha)
            except LoginRejectedError as error:
                if not self.auto_captcha:
                    raise
                if not sys.stdin.isatty():
                    raise LoginRejectedError(f"{error} Rerun without --auto-captcha to enter a fresh code.") from error
                LOG.warning("%s Enter a fresh CAPTCHA to retry once.", error)
                login_url, form = self._open_login_form()
                if form is not None:
                    self._submit_login_form(login_url, form, username, password, auto_captcha=False)
        # The main site signs its embedded chat login; CAS cookies alone do not
        # authenticate the chat host. Each requests.Session keeps both in memory.
        signature = self.retry(
            "Fetch KUKA Center chat signature",
            lambda: self.api(
                "/api-b/program_assistant/api/sign",
                {"nonceStr": str(uuid.uuid4())},
                main_site=True,
            ),
        )
        if not isinstance(signature, dict) or not all(
            signature.get(key) is not None and str(signature[key]) != ""
            for key in ("uuid", "timestamp", "nonceStr", "sign")
        ):
            raise CollectionError(
                "Signed chat login response is missing required fields"
            )
        self.api(
            "/api/login",
            {
                **{
                    key: str(signature[key])
                    for key in ("uuid", "timestamp", "nonceStr")
                },
                "signature": str(signature["sign"]),
            },
        )

    @staticmethod
    def validate_question(question: Question) -> None:
        """Check mode-specific input offline, before authentication or writes."""

    def prepare_question(self, question: Question, identifiers: dict) -> None:
        """Prepare conversation context, when required by a frontend mode."""

    def _create_conversation(self):
        session = self.api("/api/session/saveOrUpdate", {"sessionTitle": "新建对话"})
        session_id = session.get("sessionId") if isinstance(session, dict) else None
        if type(session_id) not in (str, int) or not session_id:
            raise CollectionError("Chat did not create a session")
        return session_id

    def _latest_empty_conversation(self):
        """Follow the frontend's history order and confirm the newest chat is empty."""
        history = self.api("/api/session/select")
        if not isinstance(history, dict):
            return None
        for period in ("TODAY", "SEVEN_DAYS", "THIRTY_DAYS"):
            conversations = history.get(period)
            if not isinstance(conversations, list):
                return None
            if conversations:
                break
        else:
            return None
        newest = conversations[0]
        session_id = newest.get("sessionId") if isinstance(newest, dict) else None
        if type(session_id) not in (str, int) or not session_id:
            return None
        if str(session_id) in self._used_conversations:
            return None
        details = self.api("/api/question/select", {"sessionId": session_id})
        if isinstance(details, dict) and details.get("questionInfos") == []:
            return session_id
        LOG.warning("Newest conversation has existing turns or unconfirmed history; cannot claim it")
        return None

    def _recover_conversation(self, question):
        return self._latest_empty_conversation(), False

    def _open_conversation(self, question):
        # Workers share the account's history. Keep creation and claiming an
        # empty conversation exclusive; generation runs outside the lock.
        with self._conversation_lock:
            prepared = False
            try:
                session_id = self._create_conversation()
            except RateLimitedError:
                raise
            except RetryableCollectionError as exc:
                raise ConversationTransportError(str(exc)) from exc
            except ApiRejectedError as exc:
                if exc.code != "1":
                    raise
                try:
                    session_id, prepared = self._recover_conversation(question)
                except (SessionAccessError, RateLimitedError):
                    raise
                except CollectionError as lookup_error:
                    LOG.warning("Could not check for an empty conversation (%s)", lookup_error)
                    raise exc from lookup_error
                if session_id is None:
                    raise
                LOG.info("Reusing KUKA Center's newest empty conversation")
            else:
                if str(session_id) in self._used_conversations:
                    raise CollectionError("Chat returned a conversation already used in this run")
            self._used_conversations.add(str(session_id))
            return session_id, prepared

    def generate(self, question: Question) -> tuple[str, dict, dict | None]:
        """Start a question in a conversation without prior turns."""
        return self._generate_prepared(question, self._prepare_generation(question))

    def _prepare_generation(self, question: Question) -> dict:
        session_id, prepared = self._open_conversation(question)
        identifiers = {
            "sessionId": session_id,
            "uuid": str(uuid.uuid4()),
            "requestId": session_id,
        }
        if not prepared:
            self.prepare_question(question, identifiers)
        return identifiers

    def _generate_prepared(self, question, identifiers):
        payload = dict(
            identifiers,
            question=question.prompt,
            repeatFlag=False,
        )
        if self.profile.robot_model is not None:
            payload.update(robotModel=self.profile.robot_model, networkSearchFlag=False)
        # With redirects disabled, a connect failure cannot be from a follow-up
        # request after the original POST reached the server.
        options = {"allow_redirects": False} if self.profile.key == "krlu" else {}
        try:
            with self.request(
                "POST",
                CHAT_URL + self.profile.stream_path,
                json=payload,
                stream=True,
                # Reasoning can be silent longer than ordinary API calls.
                timeout=(20, self.answer_timeout),
                **options,
            ) as response:
                streamed = read_stream(response, self.answer_timeout)
        except ChunkedAnswerStreamError as exc:
            if self.recover_saved_answer and exc.received_bytes == 0:
                LOG.warning("Question %04d: %s. Looking up the same attempt", question.id, exc)
                recovered = self._recover_saved_answer(question, identifiers)
                if recovered is not None:
                    return recovered["answerContent"], identifiers, recovered
            raise
        return streamed, identifiers, None

    def _write_mismatch_diagnostic(self, question, streamed, saved, identifiers, first_difference):
        """Keep one private response snapshot per generation, outside completed output."""
        generation = identifiers["uuid"]
        if self.diagnostics_dir is None or generation in self._diagnosed_generations:
            return
        self._diagnosed_generations.add(generation)
        temporary = None
        try:
            self.diagnostics_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            diagnostic = {
                "schema_version": 1,
                "state": "unverified",
                "question_id": question.id,
                "stream_chars": len(streamed),
                "saved_chars": len(saved),
                "first_difference": first_difference,
                "streamed_answer": streamed,
                "saved_answer": saved,
            }
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".question-{question.id:04d}-", suffix=".tmp",
                dir=self.diagnostics_dir,
            )
            temporary = Path(temporary_name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(diagnostic, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            target = self.diagnostics_dir / f"question-{question.id:04d}-{uuid.uuid4().hex}.json"
            os.replace(temporary, target)
            LOG.warning("Unverified response diagnostic saved -> %s", target)
        except OSError as exc:
            LOG.warning(
                "Could not save verification diagnostics (%s); retaining the original mismatch",
                type(exc).__name__,
            )
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _fetch_saved_answer(self, question, identifiers):
        """Fetch nonblank Markdown for the exact submitted question and UUID."""
        saved = self.api(
            self.profile.answer_path,
            dict(identifiers, question=question.prompt, content=question.prompt),
        )
        # A completed stream need not be visible in persisted storage yet. Keep
        # these checks inside the fetch retry, sharing its bounded HTTP budget.
        if saved is None or (
            isinstance(saved, dict) and saved.get("answerContent") is None
        ):
            raise RetryableCollectionError(
                "Chat did not return a persisted Markdown answer; nothing saved"
            )
        if not isinstance(saved, dict) or not isinstance(saved.get("answerContent"), str):
            raise CollectionError(
                "Chat returned an invalid persisted Markdown answer; nothing saved"
            )
        answer = saved["answerContent"]
        if not answer.strip():
            raise RetryableCollectionError(
                "Chat returned an empty persisted Markdown answer; nothing saved"
            )
        return saved

    def _recover_saved_answer(self, question, identifiers):
        """Follow KQA's browser fallback, with identity and persistence checks."""
        def lookup():
            saved = self._fetch_saved_answer(question, identifiers)
            answer_id = saved.get("id")
            duration = saved.get("time")
            if (saved.get("uuid", identifiers["uuid"]) != identifiers["uuid"]
                    or saved.get("questionContent", question.prompt) != question.prompt):
                raise CollectionError("Saved response identity differs from the interrupted request")
            if (type(answer_id) not in (str, int) or not str(answer_id).strip()
                    or type(duration) is not int or duration <= 0):
                raise CollectionError("Saved response lacks an answer ID or positive generation time")
            return saved

        try:
            return self.retry(f"Question {question.id:04d} same-attempt answer lookup", lookup)
        except CollectionError as exc:
            LOG.warning("Question %04d: saved-answer recovery failed (%s)", question.id, exc)
            return None

    def _fetch_verified_answer(self, question, streamed, identifiers):
        """Refetch uncertain persistence without repeating generation or moderation."""
        saved = self._fetch_saved_answer(question, identifiers)
        answer = saved["answerContent"]
        expected = _answer_for_comparison(streamed)
        actual = _answer_for_comparison(answer)
        if self.profile.key == "kqa" and actual != expected and expected.startswith(FAQ_STREAM_PREFIX):
            # KQA can stream an FAQ marker that the saved answer omits.
            expected = expected.removeprefix(FAQ_STREAM_PREFIX).lstrip("\n")
        if actual != expected:
            first_difference = next(
                (index for index, (left, right) in enumerate(zip(expected, actual))
                 if left != right),
                min(len(expected), len(actual)),
            )
            self._write_mismatch_diagnostic(question, streamed, answer, identifiers, first_difference)
            # Counts explain persistent mismatches without logging answers,
            # prompts, credentials, or arbitrary server response text.
            raise AnswerMismatchError(
                "Stream and saved answer differ "
                f"(stream_chars={len(streamed)}, saved_chars={len(answer)}, "
                f"first_difference={first_difference}); "
                "refusing a potentially incomplete answer"
            )
        return saved

    def _generate_with_retries(self, question):
        return self.retry(
            f"Question {question.id:04d} generation (new conversation each attempt; "
            "the previous request may still complete remotely)",
            lambda: self.generate(question),
        )

    def ask(self, question: Question) -> tuple[str, dict]:
        streamed, identifiers, recovered = self._generate_with_retries(question)
        checked = self.retry(
            f"Question {question.id:04d} answer check",
            lambda: self.api(
                "/api/check", {"content": streamed, "uuid": identifiers["uuid"]}
            ),
        )
        if not isinstance(checked, dict) or not isinstance(checked.get("status"), bool):
            raise CollectionError(
                "Chat answer check returned no boolean status; nothing saved"
            )
        metadata = {
            "source": MAIN_URL + "/chat",
            "mode": self.profile.mode,
            "robot_model": self.profile.robot_model,
            "stream_path": self.profile.stream_path,
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "session_id": identifiers["sessionId"],
            "question_uuid": identifiers["uuid"],
            "answer_check_passed": checked["status"],
        }
        if recovered is not None:
            metadata["answer_source"] = "persisted_after_stream_failure"
        if not checked["status"]:
            # Exactly the replacement displayed by the frontend's answer check.
            return REFUSAL, metadata
        saved = recovered
        if saved is None:
            saved = self.retry(
                f"Question {question.id:04d} saved answer fetch/verification",
                lambda: self._fetch_verified_answer(question, streamed, identifiers),
            )
        answer = saved["answerContent"]
        metadata.update(answer_id=saved.get("id"), server_time=saved.get("time"))
        return answer, metadata


def _save_answer(store, question, answer, metadata):
    path = store.save(question, answer, metadata)
    LOG.info("Saved %04d (%d characters) -> %s", question.id, len(answer), path)


def _ask_worker(client, question):
    # Transport KeyboardInterrupt/SystemExit as outcomes too: raising them in an
    # asyncio task would interrupt the loop before other threads can be drained.
    try:
        answer, metadata = client.ask(question)
        return answer, metadata, None
    except BaseException as exc:
        return None, None, exc


def _failure_reason(error):
    """Collector errors are sanitized at origin; unknown exception text is not."""
    return str(error) if isinstance(error, CollectionError) else type(error).__name__


def _conversation_creation_rejected(error):
    return (
        isinstance(error, ApiRejectedError)
        and error.path == "/api/session/saveOrUpdate" and error.code == "1"
    )


def _conversation_open_failed(error):
    return isinstance(error, ConversationTransportError) or _conversation_creation_rejected(error)


def _ask_sequentially(client, question, *, retry_rejected):
    try:
        return client.ask(question)
    except CollectionError as error:
        if client.retries == 0 or not (
            isinstance(error, UnverifiedAnswerError)
            or (retry_rejected and _conversation_creation_rejected(error))
        ):
            raise
        LOG.warning("Retrying %04d once in a fresh conversation (concurrency 1): %s", question.id, error)
    time.sleep(min(client.retry_delay, 60.0))
    return client.ask(question)


async def _collect_concurrently(clients, pending, store, delay, *, skip_question=None, save_answer=_save_answer):
    """Publish completed answers and report the failure and final worker limit."""
    idle = deque(clients)
    active = {}
    completed = asyncio.Queue()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(
        max_workers=len(clients), thread_name_prefix="krl",
    ))
    next_start = loop.time()
    index = 0
    failure = None
    interrupted = False
    publishing = True
    retry_pending = deque()
    recovered = set()
    recovering = False
    concurrency = len(clients)

    async def run_question(client, question):
        try:
            outcome = await asyncio.to_thread(_ask_worker, client, question)
        except Exception as exc:
            outcome = None, None, exc
        # Queue before completing the task; the store inserts the result into
        # source order even when other questions finish first.
        completed.put_nowait((client, question, outcome))

    while active or (
        (index < len(pending) or retry_pending)
        and failure is None and not interrupted
    ):
        try:
            # Consume every available result before deciding to dispatch more.
            while not completed.empty():
                client, question, (answer, metadata, error) = completed.get_nowait()
                active.pop(client)
                idle.append(client)
                if error is not None:
                    recovery_key = question.id if skip_question else (question.id, type(error))
                    needs_serial_recovery = concurrency > 1 and (
                        _conversation_open_failed(error) or isinstance(error, StreamRetryExhaustedError)
                    )
                    if (
                        (isinstance(error, UnverifiedAnswerError) or needs_serial_recovery
                         or (skip_question and _conversation_creation_rejected(error)))
                        and client.retries > 0 and recovery_key not in recovered
                        and failure is None and not interrupted
                    ):
                        # Finish active answers before trying another conversation.
                        recovered.add(recovery_key)
                        retry_pending.append(question)
                        recovering = True
                        LOG.warning(
                            "Question %04d deferred: %s; pausing new questions "
                            "and draining %d active calls before one fresh-conversation "
                            "retry with concurrency 1",
                            question.id, _failure_reason(error), len(active),
                        )
                        continue
                    if skip_question and failure is None and not interrupted:
                        try:
                            if skip_question(question, error):
                                continue
                        except Exception as exc:
                            publishing = False
                            failure = exc
                            LOG.error(
                                "Failed-question report write failed (%s); draining %d active calls",
                                _failure_reason(exc), len(active),
                            )
                            continue
                    if isinstance(error, (KeyboardInterrupt, EOFError)):
                        interrupted = True
                    if failure is None:
                        failure = error
                    LOG.error(
                        "Question %04d failed: %s; stopping new questions and draining %d active calls",
                        question.id, _failure_reason(error), len(active),
                    )
                elif publishing:
                    try:
                        save_answer(store, question, answer, metadata)
                    except Exception as exc:
                        publishing = False
                        failure = exc
                        LOG.error(
                            "Output write failed (%s); stopping publication and draining %d active calls",
                            _failure_reason(exc), len(active),
                        )

            if failure is not None or interrupted:
                if active:
                    await asyncio.wait(active.values(), return_when=asyncio.FIRST_COMPLETED)
                continue

            if recovering:
                if active:
                    await asyncio.wait(active.values(), return_when=asyncio.FIRST_COMPLETED)
                    continue
                concurrency = 1
                recovering = False
                LOG.warning(
                    "Continuing with concurrency 1; retrying %d deferred question(s) "
                    "before starting new questions",
                    len(retry_pending),
                )

            remaining = max(0.0, next_start - loop.time())
            can_dispatch = bool(idle) and len(active) < concurrency and (
                index < len(pending) or bool(retry_pending)
            )
            if can_dispatch and remaining == 0:
                client = idle.popleft()
                if retry_pending:
                    question = retry_pending.popleft()
                    LOG.info(
                        "Retrying %04d %s in a fresh conversation (concurrency 1; %s)",
                        question.id, question.title, client.profile.mode,
                    )
                else:
                    question = pending[index]
                    index += 1
                    LOG.info(
                        "[%d/%d] Asking %04d %s (%s)",
                        index, len(pending), question.id, question.title, client.profile.mode,
                    )
                active[client] = asyncio.create_task(run_question(client, question))
                next_start = loop.time() + delay
                # Let the dispatched call start and expose any immediate failure.
                await asyncio.sleep(0)
            elif active:
                timeout = remaining if can_dispatch else None
                await asyncio.wait(
                    active.values(), timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            elif index < len(pending) or retry_pending:
                await asyncio.sleep(remaining)
        except asyncio.CancelledError:
            # asyncio.run translates the first Ctrl+C into coordinator
            # cancellation. wait() leaves child tasks running; never cancel
            # to_thread tasks or close their HTTP sessions before they finish.
            interrupted = True
            LOG.warning(
                "Stopped starting questions; finishing %d active calls, including configured retries",
                len(active),
            )

    if interrupted:
        raise KeyboardInterrupt
    return failure, concurrency


def _collect_with_workers(client, pending, store, concurrency, delay, *, skip_question=None, save_answer=_save_answer):
    import requests

    with ExitStack() as sessions:
        clients = []
        for _ in range(min(concurrency, len(pending))):
            session = sessions.enter_context(requests.Session())
            session.headers.update(client.session.headers)
            # Copy the complete jar, including cookie domains/paths/flags. Each
            # worker has its own cookies, adapters, and connection pools.
            session.cookies = client.session.cookies.copy()
            worker = type(client)(
                session, client.request_timeout, client.answer_timeout,
                retries=client.retries, retry_delay=client.retry_delay,
                profile=client.profile,
                diagnostics_dir=client.diagnostics_dir,
                recover_saved_answer=client.recover_saved_answer,
            )
            worker.project_pacing = client.project_pacing
            worker._conversation_lock = client._conversation_lock
            worker._used_conversations = client._used_conversations
            clients.append(worker)
        return asyncio.run(
            _collect_concurrently(clients, pending, store, delay, skip_question=skip_question, save_answer=save_answer)
        )


def _parse_question_ids(value):
    parts = [part.strip() for part in value.split(",")]
    if any(not re.fullmatch(r"[0-9]{1,4}", part) or int(part) == 0 for part in parts):
        raise argparse.ArgumentTypeError('expected comma-separated positive IDs, such as "0104, 0205"')
    ids = [int(part) for part in parts]
    if len(ids) != len(set(ids)):
        raise argparse.ArgumentTypeError("question IDs must be unique")
    return ids


def build_parser(*, profile=KRL_PROFILE):
    parser = argparse.ArgumentParser(
        description=(__doc__ if profile == KRL_PROFILE else
                     f"Collect original KUKA Center {profile.mode} answers into resumable Markdown batches.\n"
                     "Login uses utils/krl/.env and accepts the site's policies automatically.\n"
                     "Enter the site's image CAPTCHA when prompted, or use --auto-captcha.\n"
                     "Start with --dry-run to inspect pending questions offline."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("After a failed collection attempt, the CLI backs off and resumes from saved answers. "
                f"It stops after {MAX_FAILED_RUNS_WITHOUT_PROGRESS} consecutive failed attempts without a save."),
    )
    parser.add_argument(
        "--questions", type=Path, default=profile.questions
    )
    parser.add_argument(
        "--output", type=Path, default=profile.output
    )
    diagnostics = parser.add_mutually_exclusive_group()
    diagnostics.add_argument(
        "--diagnostics-dir", type=Path,
        help="Private unverified-response snapshots (default: .<output stem>.diagnostics beside output)",
    )
    diagnostics.add_argument(
        "--no-diagnostics", action="store_true",
        help="Disable local capture of mismatching response texts",
    )
    parser.add_argument(
        "--username",
        help="Override KUKACENTER_ACCOUT from the environment or utils/krl/.env",
    )
    parser.add_argument(
        "--auto-captcha", action="store_true",
        help="Recognize and submit the four CAPTCHA characters locally (requires ddddocr)",
    )
    parser.add_argument(
        "--start", type=int, default=profile.start,
        help=f"First sample ID, inclusive (default: {profile.start})",
    )
    parser.add_argument(
        "--end", type=int, help="Last sample ID, inclusive (default: all)"
    )
    parser.add_argument(
        "--question-ids", type=_parse_question_ids, metavar='"0104, 0205"',
        help="Recollect these comma-separated IDs and replace their archived replies after verification",
    )
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument(
        "--max-questions", type=int,
        help=("Limit selected questions, including any that fail" if profile.key == "krlu"
              else "Limit newly collected answers for this run"),
    )
    if profile.key == "krlu":
        parser.add_argument(
            "--retry-failed", action="store_true",
            help="Select only previously failed questions from the output's .failed.json report",
        )
    parser.add_argument(
        "--concurrency", type=int,
        help="Maximum simultaneous questions; overrides COLLECT_CONCURRENCY from the environment or utils/krl/.env (fallback: 1)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=40.0 if profile.key == "krlu" else 2.0,
        help="Seconds between questions; global start spacing with concurrency > 1 (default: %(default)g)",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=180.0,
        help="Non-streaming HTTP read idle timeout in seconds (default: 180)",
    )
    parser.add_argument(
        "--answer-timeout",
        type=float,
        default=900.0,
        help=("Stream read idle timeout and answer duration limit (default: 900 seconds)"
              + ("; also separately bounds each project's upload/training preparation"
                 if profile.key == "krlu" else "")),
    )
    parser.add_argument(
        "--retries", type=int, default=3,
        help=("Additional attempts after transient HTTP errors on login GETs and collection stages, "
              "or after saved-answer mismatches (default: 3)"),
    )
    if profile.key == "kqa":
        parser.add_argument(
            "--recover-saved-answer", action="store_true",
            help="After a zero-byte stream failure, try the saved KQA answer without stream comparison",
        )
    parser.add_argument(
        "--retry-delay", type=float, default=5.0,
        help="Initial retry delay in seconds; doubles up to 60 seconds (default: 5)",
    )
    parser.add_argument(
        "--accept-login-terms",
        action="store_true",
        default=True,
        help="Accept the site's login policies (also the default)",
    )
    parser.add_argument(
        "--repair-headings",
        action="store_true",
        help="Repair saved answer heading levels offline, then exit without login/collection",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate files and show pending work without network/login",
    )
    return parser


@dataclass(frozen=True)
class CollectionAttempt:
    status: int
    saved: int = 0
    retryable: bool = True


def _select_pending(store, args, failed, skipped_this_run, updated_this_run):
    if args.question_ids:
        finished = skipped_this_run | updated_this_run
        return [store.questions[case_id] for case_id in args.question_ids if case_id not in finished], 0
    pending = store.pending(args.start, args.end)
    if failed is None:
        return pending, 0
    # Older collectors recorded session creation rejections as failed prompts,
    # even though the service had received no question. Retry those by default.
    reasons = {q.id: failed.reason_for(q) for q in pending}
    failed_ids = {qid for qid, reason in reasons.items() if reason is not None}
    if args.retry_failed:
        retry_ids = failed_ids - skipped_this_run
        selected = [question for question in pending if question.id in retry_ids]
    else:
        failed_ids = {qid for qid in failed_ids if not reasons[qid].startswith("/api/session/saveOrUpdate:")}
        selected = [question for question in pending if question.id not in failed_ids]
    return selected, len(failed_ids)


def main(argv=None, *, profile=KRL_PROFILE, client_factory=None, retry_failed_runs=False):
    client_factory = KukaClient if client_factory is None else client_factory
    parser = build_parser(profile=profile)
    if profile.questions.is_relative_to(ROOT) and not profile.questions.is_file():
        relative_questions = profile.questions.relative_to(ROOT)
        for parent in ROOT.parents:
            questions = parent / relative_questions
            if questions.is_file():
                parser.set_defaults(questions=questions, output=questions.with_name(profile.output.name))
                break
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(argv)
    if args.question_ids and (
        args.start != profile.start or any(value.partition("=")[0] == "--start" for value in argv)
        or args.end is not None or args.max_questions is not None
        or getattr(args, "retry_failed", False) or args.repair_headings
    ):
        parser.error("--question-ids cannot be combined with --start, --end, --max-questions, "
                     "--retry-failed, or --repair-headings")
    if args.dry_run and args.repair_headings:
        parser.error("--repair-headings cannot be combined with --dry-run")
    if args.concurrency is None:
        try:
            args.concurrency = 1 if args.repair_headings else load_concurrency()
        except (CollectionError, OSError) as exc:
            parser.error(str(exc))
    if args.start < 1 or (args.end is not None and args.end < args.start):
        parser.error("--start must be positive and --end must be >= --start")
    if args.batch_size < 1 or (
        args.max_questions is not None and args.max_questions < 1
    ):
        parser.error("--batch-size and --max-questions must be positive")
    if args.concurrency < 1:
        parser.error("--concurrency must be positive")
    if not all(math.isfinite(value) for value in (
        args.delay, args.request_timeout, args.answer_timeout, args.retry_delay
    )):
        parser.error("timeouts and delays must be finite")
    if args.delay < 0 or min(args.request_timeout, args.answer_timeout) <= 0:
        parser.error("timeouts must be positive and --delay must be nonnegative")
    if args.retries < 0 or args.retry_delay < 0:
        parser.error("--retries and --retry-delay must be nonnegative")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    args.project_pacing = ProjectPacing(args.concurrency, args.delay) if profile.key == "krlu" else None
    failures_without_progress = 0
    skipped_this_run = set()
    updated_this_run = set()
    try:
        while True:
            attempt = _run_once(args, profile, client_factory, skipped_this_run, updated_this_run)
            if attempt.status == 0 and args.question_ids and skipped_this_run:
                return 1
            if attempt.status != 1 or not attempt.retryable or not retry_failed_runs or args.dry_run or args.repair_headings:
                return attempt.status
            failures_without_progress = 0 if attempt.saved else failures_without_progress + 1
            if failures_without_progress >= MAX_FAILED_RUNS_WITHOUT_PROGRESS:
                LOG.error(
                    "No new answers after %d collection attempts. Resolve the last error and rerun to resume",
                    failures_without_progress,
                )
                return 1
            delay = 10 * 2 ** max(0, failures_without_progress - 1)
            LOG.warning(
                "Collection attempt failed after saving %d new answer(s). "
                "Resuming from saved answers in %d seconds with concurrency %d",
                attempt.saved, delay, args.concurrency,
            )
            time.sleep(delay)
    except KeyboardInterrupt:
        LOG.info("Stopped. Completed pairs are preserved")
        return 130


def _run_once(args, profile, client_factory, skipped_this_run, updated_this_run):
    store = None
    initial_saved = None
    initial_updated = len(updated_this_run)
    try:
        args.questions = args.questions.resolve()
        args.output = args.output.resolve()
        questions = parse_questions(args.questions)
        by_id = {question.id: question for question in questions}
        if args.question_ids:
            unknown = [case_id for case_id in args.question_ids if case_id not in by_id]
            if unknown:
                LOG.error("Unknown question IDs: %s", ", ".join(f"{case_id:04d}" for case_id in unknown))
                return CollectionAttempt(2)
            selected = [by_id[case_id] for case_id in args.question_ids]
        else:
            selected = questions
        for question in selected:
            client_factory.validate_question(question)
        if not args.question_ids and not args.repair_headings and args.start not in by_id:
            raise CollectionError(f"Starting question {args.start:04d} does not exist")
        if args.questions.resolve() == args.output.resolve():
            raise CollectionError("Question source and output must be different files")
        if args.dry_run:
            store = CollectionStore(
                args.output, questions, args.batch_size,
                title=profile.title, mode=profile.mode,
            )
            failed = FailedQuestions(args.output) if profile.key == "krlu" else None
            pending, previously_failed = _select_pending(store, args, failed, skipped_this_run, updated_this_run)
            print(
                f"Source: {len(questions)} questions; saved: {len(store.completed_ids)}; pending: {len(pending)}"
            )
            if previously_failed:
                print(f"Previously failed in range: {previously_failed}; report: {failed.path}")
            if args.question_ids:
                print("Selected question IDs: " + ", ".join(f"{question.id:04d}" for question in pending))
            if pending:
                print(
                    f"Next: {pending[0].id:04d} {pending[0].title}; last: {pending[-1].id:04d}"
                )
            print(f"Batch size: {args.batch_size}; output: {args.output}")
            print(f"Concurrency: {args.concurrency}")
            print(f"Question delay: {args.delay:g}s")
            model = profile.robot_model or "not sent (project endpoint)"
            print(f"Mode: {profile.mode}; model: {model}; stream: {profile.stream_path}")
            return CollectionAttempt(0)
        if args.repair_headings:
            with output_lock(args.output):
                CollectionStore.recover(args.output)
                store = CollectionStore(
                    args.output, questions, args.batch_size,
                    title=profile.title, mode=profile.mode,
                )
                store.ensure_heading_hierarchy()
            LOG.info("Repaired heading hierarchy for %d saved Q&A pairs", len(store.completed_ids))
            return CollectionAttempt(0)
        with output_lock(args.output):
            CollectionStore.recover(args.output)
            store = CollectionStore(
                args.output, questions, args.batch_size,
                title=profile.title, mode=profile.mode,
            )
            if not args.question_ids:
                store.ensure_heading_hierarchy()
                store.ensure_order()
            initial_saved = len(store.completed_ids)
            failed = FailedQuestions(args.output) if profile.key == "krlu" else None
            if failed is not None:
                failed.discard_completed(updated_this_run if args.question_ids else store.completed_ids)
            pending, previously_failed = _select_pending(store, args, failed, skipped_this_run, updated_this_run)
            if failed is not None and previously_failed and not args.retry_failed:
                LOG.info("Skipping %d previously failed question(s) listed in %s", previously_failed, failed.path)
            if args.max_questions and pending:
                pending = pending[: args.max_questions]
                # Keep the initial selection across automatic restarts.
                args.end = pending[-1].id
            if not pending:
                LOG.info("No selected questions left to ask")
                return CollectionAttempt(0)

            def skip_failed_question(question, error):
                if not isinstance(error, (CollectionError, UnicodeError)) or isinstance(
                    error, (LoginCancelled, SessionAccessError, RateLimitedError, ConversationTransportError)
                ):
                    return False
                if isinstance(error, ApiRejectedError) and error.path == "/api/session/saveOrUpdate":
                    return False
                reason = _failure_reason(error)
                if args.question_ids:
                    LOG.warning("Question %04d was not updated (%s)", question.id, reason)
                else:
                    failed.record(question, reason)
                    LOG.warning("Skipped question %04d (%s). Recorded in %s", question.id, reason, failed.path)
                skipped_this_run.add(question.id)
                return True

            def save_targeted_answer(store, question, answer, metadata):
                if metadata.get("answer_check_passed") is not True:
                    skip_failed_question(question, CollectionError("KUKA Center answer check did not pass"))
                    return
                if question.id in store.completed_ids:
                    path = store.replace(question, answer, metadata)
                    LOG.info("Updated %04d (%d characters) -> %s", question.id, len(answer), path)
                else:
                    _save_answer(store, question, answer, metadata)
                updated_this_run.add(question.id)
                if failed is not None:
                    failed.discard_completed({question.id})

            save_answer = save_targeted_answer if args.question_ids else _save_answer
            can_skip_question = bool(args.question_ids) or failed is not None

            try:
                import requests
            except ImportError as exc:
                raise CollectionError(
                    "Install requests: python -m pip install requests"
                ) from exc
            LOG.info(
                "%d already saved; collecting %d pending questions from %04d",
                initial_saved,
                len(pending),
                pending[0].id,
            )
            username, password = load_credentials(args.username)
            with requests.Session() as session:
                session.headers.update(
                    {
                        "User-Agent": f"ribosome-{profile.key}-collector/1.0",
                        "Referer": MAIN_URL + "/chat",
                    }
                )
                client = client_factory(
                    session, args.request_timeout, args.answer_timeout,
                    retries=args.retries, retry_delay=args.retry_delay,
                    profile=profile,
                    diagnostics_dir=(
                        None if args.no_diagnostics else args.diagnostics_dir
                        or args.output.with_name(f".{args.output.stem}.diagnostics")
                    ),
                    recover_saved_answer=getattr(args, "recover_saved_answer", False),
                    auto_captcha=args.auto_captcha,
                )
                client.project_pacing = args.project_pacing
                client.login(
                    username,
                    password,
                    accept_terms=args.accept_login_terms,
                )
                if args.concurrency > 1:
                    failure, args.concurrency = _collect_with_workers(
                        client, pending, store, args.concurrency, args.delay,
                        skip_question=skip_failed_question if can_skip_question else None,
                        save_answer=save_answer,
                    )
                    if failure is not None:
                        raise failure
                else:
                    for index, question in enumerate(pending):
                        LOG.info(
                            "[%d/%d] Asking %04d %s (%s)",
                            index + 1,
                            len(pending),
                            question.id,
                            question.title,
                            profile.mode,
                        )
                        try:
                            answer, metadata = _ask_sequentially(client, question, retry_rejected=can_skip_question)
                        except (CollectionError, UnicodeError) as exc:
                            if not can_skip_question or not skip_failed_question(question, exc):
                                raise
                        else:
                            save_answer(store, question, answer, metadata)
                        if index + 1 < len(pending):
                            time.sleep(args.delay)
            if failed is not None and not args.question_ids:
                failed.discard_completed(store.completed_ids)
                if skipped_this_run:
                    LOG.warning("Finished with %d unanswered question(s) in %s", len(skipped_this_run), failed.path)
            if args.question_ids:
                LOG.info("Updated %d selected question(s); %d failed", len(updated_this_run), len(skipped_this_run))
            LOG.info(
                "Finished: %d Q&A pairs saved across output batches",
                len(store.completed_ids),
            )
        return CollectionAttempt(0)
    except (KeyboardInterrupt, EOFError, LoginCancelled) as exc:
        message = str(exc) if isinstance(exc, LoginCancelled) else "Stopped"
        LOG.info("%s. Completed pairs are preserved", message)
        return CollectionAttempt(130)
    except LoginRejectedError as exc:
        LOG.error("%s Completed pairs are preserved.", exc)
        return CollectionAttempt(1, retryable=False)
    except (CollectionError, OSError, ValueError) as exc:
        message = (
            f"{type(exc).__name__} during HTTP response"
            if type(exc).__module__.startswith(("requests.", "urllib3."))
            else str(exc)
        )
        LOG.error("%s. Completed pairs are preserved", message)
        if _conversation_open_failed(exc):
            args.concurrency = 1
    except Exception as exc:
        # Avoid printing a requests exception that embeds a signed login URL.
        LOG.error(
            "%s during collection. Current answer was not published; completed pairs are preserved",
            type(exc).__name__,
        )
    saved = len(store.completed_ids) - initial_saved if initial_saved is not None else 0
    if args.question_ids:
        saved = len(updated_this_run) - initial_updated
    return CollectionAttempt(1, saved)


if __name__ == "__main__":
    sys.exit(main(retry_failed_runs=True))
