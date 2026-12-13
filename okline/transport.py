"""HTTP transport for the LINE Chrome gateway.

This module owns everything that is independent of any individual Thrift
method: the :class:`requests.Session`, the standard header set, token storage,
automatic token refresh on authentication failures and the JSON encode/decode
and error mapping.

Wire format recap (confirmed from ``static/js/main.js``)::

    POST /api/talk/thrift/<Ns>/<Service>/<method> HTTP/1.1
    Host: line-chrome-gw.line-apps.com
    content-type: application/json
    X-Line-Access: <access token>
    X-Line-Application: CHROMEOS\t3.7.2\tChrome_OS\t
    X-Line-Chrome-Version: 3.7.2

    [ <arg0>, <arg1>, ... ]          <-- positional thrift args, named structs

The success response is the bare JSON value the Thrift method returns.  An
application error comes back with a non-2xx status and a JSON body describing
the Thrift exception.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from time import sleep as _sleep
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

_DEBUG = bool(os.environ.get("LINE_DEBUG"))


def _safe_url_for_error(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        return "<invalid-url>"


try:
    import requests
except ModuleNotFoundError as exc:  # pragma: no cover
    raise ModuleNotFoundError(
        "okline requires the 'requests' package: pip install requests"
    ) from exc

from . import endpoints as ep
from .exceptions import (
    LineApiError,
    LineAuthError,
    LineError,
    LineLoginRequired,
    LineMustUpgradeError,
    LineTransportError,
)

log = logging.getLogger("okline")

# LINE frequently returns authentication failures inside a HTTP 200 envelope.
# Code 119 explicitly asks the client to refresh its V3 token; the other codes
# below describe an unusable or revoked authenticated session.
AUTH_ERROR_CODES = frozenset({0, 1, 8, 13, 14, 17, 43, 44, 119})
REFRESHABLE_AUTH_CODES = frozenset({1, 8, 13, 14, 17, 119})
RELOGIN_REQUIRED_CODES = frozenset({1, 8, 13, 14, 17, 43, 44, 119})

# Exact application descriptor the real extension sends.  The trailing tab is
# intentional (LINE parses it as APP_TYPE \t APP_VER \t OS_NAME \t OS_VER).
APP_NAME = "CHROMEOS"
APP_VERSION = "3.7.2"
OS_NAME = "Chrome_OS"
DEFAULT_APPLICATION_HEADER = f"{APP_NAME}\t{APP_VERSION}\t{OS_NAME}\t"

# A realistic Chrome UA; the gateway does not strictly require it but some
# anti-abuse checks look at it.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass
class LineConfig:
    """Tunable connection parameters."""

    gateway_base: str = ep.GATEWAY_BASE
    obs_base: str = ep.OBS_BASE
    legy_base: str = ep.LEGY_BASE
    app_version: str = APP_VERSION
    application_header: str = DEFAULT_APPLICATION_HEADER
    chrome_version: str = APP_VERSION
    user_agent: str = DEFAULT_USER_AGENT
    system_name: str = "Chrome"  # "Chrome" or "Whale"
    locale: str = "en-US"  # Accept-Language / X-LAL
    timeout: float = 30.0
    long_poll_timeout: float = 180.0  # X-LST default is 180000 ms
    max_retries: int = 2  # default transport-level retries on 5xx/network errors
    retry_backoff: float = 0.0
    retry_backoff_max: float = 5.0
    obs_max_retries: int = 4  # media uploads are more prone to transient TLS resets
    obs_retry_backoff: float = 0.75
    verify_tls: bool = True
    proxies: Mapping[str, str] | None = None
    enable_hmac: bool = True  # attach the required X-Hmac header
    node_path: str | None = None  # node executable for the HMAC bridge
    ltsm_origin: str | None = None  # extension origin for the LTSM token


# Accept-Language -> X-LAL underscore form (from the bundle's Up map).
_LAL_MAP = {
    "en-US": "en_US",
    "ja-JP": "ja_JP",
    "ko-KR": "ko_KR",
    "zh-CN": "zh_CN",
    "zh-TW": "zh_TW",
    "th-TH": "th_TH",
    "tr-TR": "tr_TR",
    "ru-RU": "ru_RU",
    "id-ID": "id_ID",
    "es-419": "es_419",
    "es-ES": "es_ES",
}


@dataclass
class Tokens:
    """Credential material kept for the duration of a session."""

    access_token: str | None = None  # X-Line-Access
    refresh_token: str | None = None  # used by /api/auth/tokenRefresh
    channel_access_token: str | None = None  # X-Line-ChannelToken
    encrypted_access_tokens: dict[str, str] = field(default_factory=dict)
    mid: str | None = None
    certificate: str | None = None  # device certificate from login


class Transport:
    """Low-level request engine shared by every service."""

    def __init__(
        self,
        config: LineConfig | None = None,
        tokens: Tokens | None = None,
        session: requests.Session | None = None,
        signer: Any | None = None,
        bridge: Any | None = None,
    ) -> None:
        self.config = config or LineConfig()
        self.tokens = tokens or Tokens()
        self.session = session or requests.Session()
        if self.config.proxies:
            self.session.proxies.update(self.config.proxies)
        # Hook the caller can set to refresh credentials lazily; returns True
        # if new credentials were obtained and the request should be retried.
        self._refresh_hook: Callable[[], bool] | None = None
        self._auth_failure_hook: Callable[[LineAuthError], None] | None = None
        # Told of every other error LINE answers with (a refused send, say); it only
        # watches, the error is raised as before.
        self._api_error_hook: Callable[[LineApiError], None] | None = None
        self._refresh_lock = threading.RLock()
        # X-Hmac signer (lazily started Node bridge running ltsm.wasm).
        self._signer = signer
        self._signer_init = signer is not None
        # E2EE has process-local key handles, so it must not share the signer
        # process that can be restarted after a poisoned WASM/HMAC operation.
        # An explicitly injected signer remains shared for backwards-compatible
        # tests and custom transports unless a distinct bridge is supplied.
        self._bridge = bridge if bridge is not None else signer
        self._bridge_init = self._bridge is not None
        # Optional recorder + per-exchange hooks (set by the client).
        self.recorder: Any | None = None
        self.hooks: list = []
        self._seq = 0
        # Optional token-bucket rate limiter (see okline.ratelimit).
        self.rate_limiter: Any | None = None

    # -- X-Hmac signing ------------------------------------------------------
    @property
    def signer(self):
        if not self._signer_init and self.config.enable_hmac:
            from .hmac_signer import LtsmBridge

            self._signer = LtsmBridge(
                node_path=self.config.node_path, origin=self.config.ltsm_origin
            )
            self._signer_init = True
        return self._signer

    @property
    def bridge(self):
        """The E2EE LTSM bridge, isolated from the restartable HMAC signer.

        This starts even when ``enable_hmac`` is false because QR login needs
        the curve-key operations. Explicitly injected legacy signers may still
        be shared unless the caller supplies a separate ``bridge``.
        """
        if not self._bridge_init:
            from .hmac_signer import LtsmBridge

            self._bridge = LtsmBridge(
                node_path=self.config.node_path, origin=self.config.ltsm_origin
            )
            self._bridge_init = True
        return self._bridge

    def _sign(self, headers: dict, path: str, body: str, token: str | None = None) -> None:
        """Sign with ``token`` (default: the current access token)."""
        if not self.config.enable_hmac:
            return
        signer = self.signer
        if signer is None:
            return
        key = self.tokens.access_token or "" if token is None else token
        try:
            signature = signer.sign(key, path, body)
        except Exception as exc:
            from .hmac_signer import HmacSignerError

            if not isinstance(exc, HmacSignerError):
                raise
            restart = getattr(signer, "restart", None)
            if not callable(restart):
                raise
            log.warning("LTSM HMAC bridge failed; restarting it once: %s", exc)
            restart()
            signature = signer.sign(key, path, body)
        headers["X-Hmac"] = signature

    def _refresh_credentials(self, failed_access_token: str | None) -> bool:
        """Refresh once, coalescing concurrent failures for the same token."""
        if self._refresh_hook is None:
            return False
        with self._refresh_lock:
            current = self.tokens.access_token
            if current and current != failed_access_token:
                return True
            return bool(self._refresh_hook())

    @staticmethod
    def _is_refreshable_auth_error(exc: LineAuthError) -> bool:
        return bool(
            exc.status in (401, 403)
            or (exc.code is not None and exc.code in REFRESHABLE_AUTH_CODES)
        )

    def _notify_auth_failure(self, exc: LineAuthError) -> None:
        if self._auth_failure_hook is None:
            return
        if not (
            exc.status in (401, 403)
            or (exc.code is not None and exc.code in RELOGIN_REQUIRED_CODES)
        ):
            return
        try:
            self._auth_failure_hook(exc)
        except Exception:
            log.exception("authentication failure hook failed")

    def _notify_api_error(self, exc: LineApiError) -> None:
        if self._api_error_hook is None:
            return
        try:
            self._api_error_hook(exc)
        except Exception:
            log.exception("API error hook failed")

    # -- header construction -------------------------------------------------
    def base_headers(self, *, with_access: bool = True) -> dict[str, str]:
        h = {
            "content-type": "application/json",
            "accept": "application/json, text/plain, */*",
            "X-Line-Application": self.config.application_header,
            "X-Line-Chrome-Version": self.config.chrome_version,
            "Accept-Language": self.config.locale,
            "X-LAL": _LAL_MAP.get(self.config.locale, "en_US"),
            "User-Agent": self.config.user_agent,
        }
        if with_access and self.tokens.access_token:
            h["X-Line-Access"] = self.tokens.access_token
        if self.tokens.channel_access_token:
            h["X-Line-ChannelToken"] = self.tokens.channel_access_token
        return h

    # -- the core Thrift-over-JSON call --------------------------------------
    def call(
        self,
        endpoint_key: str,
        args: list[Any],
        *,
        require_auth: bool = True,
        extra_headers: Mapping[str, str] | None = None,
        allow_refresh: bool = True,
    ) -> Any:
        """Invoke a Thrift method by its ``Namespace.Service.method`` key.

        ``args`` is the ordered list of positional Thrift arguments.  Returns
        the decoded JSON result, or raises a :class:`LineApiError` subclass.
        """
        path = ep.thrift_path(endpoint_key)
        return self.post_json(
            path,
            args,
            require_auth=require_auth,
            extra_headers=extra_headers,
            allow_refresh=allow_refresh,
            endpoint_key=endpoint_key,
        )

    def post_json(
        self,
        path: str,
        body: Any,
        *,
        require_auth: bool = True,
        extra_headers: Mapping[str, str] | None = None,
        allow_refresh: bool = True,
        endpoint_key: str | None = None,
        base: str | None = None,
        sign_token: str | None = None,
    ) -> Any:
        """POST a JSON body. ``sign_token`` overrides the token X-Hmac is keyed on."""
        if require_auth and not self.tokens.access_token:
            raise LineLoginRequired("no access token; run a login flow first", path=path)

        is_gateway = base is None or base == self.config.gateway_base
        url = (base or self.config.gateway_base) + path
        headers = self.base_headers(with_access=require_auth)
        data = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        failed_access_token = self.tokens.access_token
        # X-Hmac must be computed over the exact (path, body) we transmit, and
        # before any caller-supplied header overrides.
        if is_gateway:
            self._sign(headers, path, data, token=sign_token)
        if extra_headers:
            headers.update(extra_headers)

        t0 = time.monotonic()
        started = time.time()
        resp = self._send("POST", url, headers=headers, data=data.encode("utf-8"))

        try:
            result = self._decode(resp, path=path, endpoint_key=endpoint_key)
        except LineAuthError as exc:
            if (
                require_auth
                and is_gateway
                and allow_refresh
                and self._is_refreshable_auth_error(exc)
                and self._refresh_credentials(failed_access_token)
            ):
                return self.post_json(
                    path,
                    body,
                    require_auth=require_auth,
                    extra_headers=extra_headers,
                    allow_refresh=False,
                    endpoint_key=endpoint_key,
                    base=base,
                    sign_token=sign_token,
                )
            if require_auth and is_gateway:
                self._notify_auth_failure(exc)
            self._record_exchange(
                "POST", url, path, endpoint_key, headers, body, resp, None, exc, t0, started
            )
            raise
        except LineError as exc:
            self._record_exchange(
                "POST", url, path, endpoint_key, headers, body, resp, None, exc, t0, started
            )
            raise
        self._record_exchange(
            "POST", url, path, endpoint_key, headers, body, resp, result, None, t0, started
        )
        return result

    def get(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        require_auth: bool = True,
        stream: bool = False,
        extra_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        base: str | None = None,
        sign: bool = True,
        allow_refresh: bool = True,
    ) -> requests.Response:
        is_gateway = base is None or base == self.config.gateway_base
        url = (base or self.config.gateway_base) + path
        headers = self.base_headers(with_access=require_auth)
        failed_access_token = self.tokens.access_token
        # axios signs GETs too; the signed path includes the query string, the
        # body is the empty string. Compute it once and reuse for signing+record.
        sig_path = path
        if params:
            from urllib.parse import urlencode

            sig_path = path + "?" + urlencode(params)
        if is_gateway and sign:
            self._sign(headers, sig_path, "")
        if extra_headers:
            headers.update(extra_headers)
        t0 = time.monotonic()
        started = time.time()
        resp = self._send(
            "GET", url, headers=headers, params=params, stream=stream, timeout=timeout
        )
        if require_auth and is_gateway and resp.status_code in (401, 403):
            if allow_refresh and self._refresh_credentials(failed_access_token):
                resp.close()
                return self.get(
                    path,
                    params=params,
                    require_auth=require_auth,
                    stream=stream,
                    extra_headers=extra_headers,
                    timeout=timeout,
                    base=base,
                    sign=sign,
                    allow_refresh=False,
                )
            self._notify_auth_failure(
                LineAuthError(
                    f"HTTP {resp.status_code} for {path}",
                    path=path,
                    status=resp.status_code,
                )
            )
        if not stream:  # never consume a streamed (SSE) body
            self._record_exchange(
                "GET",
                url,
                sig_path,
                None,
                headers,
                None,
                resp,
                None,
                None,
                t0,
                started,
                decode_text=True,
            )
        return resp

    # -- recording -----------------------------------------------------------
    def _record_exchange(
        self,
        method: str,
        url: str,
        path: str,
        endpoint_key: str | None,
        headers: Mapping[str, str],
        req_body: Any,
        resp: Any,
        result: Any,
        error: Exception | None,
        t0: float,
        started: float,
        *,
        decode_text: bool = False,
    ) -> None:
        if self.recorder is None and not self.hooks:
            return
        from .recorder import Exchange

        self._seq += 1
        status = resp.status_code if resp is not None else None
        resp_headers = dict(resp.headers) if resp is not None else {}
        resp_text = ""
        if resp is not None:
            try:
                resp_text = resp.text
            except Exception:
                resp_text = ""
        if result is None and resp_text and (error is not None or decode_text):
            result = self._safe_json(resp_text)
        ex = Exchange(
            seq=self._seq,
            method=method,
            url=url,
            path=path,
            endpoint=endpoint_key,
            request_headers=dict(headers),
            request_body=req_body,
            status=status,
            response_headers=resp_headers,
            response_body=result,
            response_text=resp_text,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            ok=error is None and (status is None or status < 400),
            error=str(error) if error else None,
            started_at=started,
        )
        if self.recorder is not None:
            self.recorder.record(ex)
        for hook in self.hooks:
            try:
                hook(ex)
            except Exception:  # pragma: no cover - hooks must never break a call
                pass

    @staticmethod
    def _safe_json(text: str) -> Any:
        try:
            return json.loads(text)
        except ValueError:
            return text

    # -- internals -----------------------------------------------------------
    def _send(self, method: str, url: str, **kw: Any) -> requests.Response:
        max_retries = int(kw.pop("max_retries", self.config.max_retries))
        retry_backoff = float(kw.pop("retry_backoff", self.config.retry_backoff))
        retry_backoff_max = float(kw.pop("retry_backoff_max", self.config.retry_backoff_max))
        kw.setdefault("timeout", self.config.timeout)
        kw.setdefault("verify", self.config.verify_tls)
        if self.rate_limiter is not None and not kw.get("stream"):
            self.rate_limiter.acquire()
        last_exc: Exception | None = None
        attempts = max(1, max_retries + 1)
        for attempt in range(attempts):
            try:
                log.debug("%s %s", method, _safe_url_for_error(url))
                resp = self.session.request(method, url, **kw)
                # Retry only on transient 5xx (never on a streamed response).
                if resp.status_code >= 500 and not kw.get("stream") and attempt < attempts - 1:
                    last_exc = LineTransportError(
                        f"server error {resp.status_code}", status=resp.status_code
                    )
                    close = getattr(resp, "close", None)
                    if callable(close):
                        close()
                    self._sleep_before_retry(attempt, retry_backoff, retry_backoff_max)
                    continue
                return resp
            except requests.RequestException as exc:  # pragma: no cover - network
                last_exc = exc
                if attempt >= attempts - 1:
                    break
                self._sleep_before_retry(attempt, retry_backoff, retry_backoff_max)
        safe_url = _safe_url_for_error(url)
        raise LineTransportError(f"request to {safe_url} failed: {last_exc}") from last_exc

    @staticmethod
    def _sleep_before_retry(attempt: int, backoff: float, max_backoff: float) -> None:
        if backoff <= 0:
            return
        delay = backoff * (2**attempt)
        if max_backoff > 0:
            delay = min(delay, max_backoff)
        _sleep(delay)

    def _decode(self, resp: requests.Response, *, path: str, endpoint_key: str | None) -> Any:
        text = resp.text
        ctype = resp.headers.get("content-type", "")
        payload: Any = None
        if text and ("json" in ctype or text[:1] in '[{"-0123456789tfn'):
            try:
                payload = json.loads(text)
            except ValueError:
                payload = text
        if _DEBUG:
            print(f"[okline] {resp.status_code} {path}\n  <- {text[:1000]}", file=sys.stderr)

        if 200 <= resp.status_code < 300:
            # The Chrome gateway wraps every result in an envelope:
            #   {"message": "OK", "data": <result>, ...}
            # A non-"OK" message is an application error *despite* HTTP 200
            # (the extension's response interceptor rejects those).
            if isinstance(payload, dict) and "message" in payload:
                message = payload.get("message")
                if isinstance(message, str) and message.upper() == "OK":
                    return payload.get("data") if "data" in payload else payload
                # non-OK envelope -> error
                code, reason, meta = self._extract_error(payload, resp)
                msg = reason or str(message) or "request failed"
                kwargs = {
                    "code": code,
                    "reason": reason or message,
                    "metadata": meta,
                    "path": path,
                    "status": resp.status_code,
                    "raw": payload,
                }
                upgrade = (reason or "").upper().find("UPGRADE") >= 0
                if upgrade or code == 86:
                    raise LineMustUpgradeError(msg, **kwargs)
                if code in AUTH_ERROR_CODES:
                    raise LineAuthError(msg, **kwargs)
                error = LineApiError(msg, **kwargs)
                self._notify_api_error(error)
                raise error
            return self._unwrap(payload)

        # --- error path -----------------------------------------------------
        code, reason, meta = self._extract_error(payload, resp)
        msg = reason or f"HTTP {resp.status_code} for {path}"
        kwargs = {
            "code": code,
            "reason": reason,
            "metadata": meta,
            "path": path,
            "status": resp.status_code,
            "raw": payload,
        }
        # Heuristic classification.
        upgrade = (reason or "").upper().find("UPGRADE") >= 0
        if upgrade or code == 86:
            raise LineMustUpgradeError(msg, **kwargs)
        if resp.status_code in (401, 403) or code in AUTH_ERROR_CODES:
            raise LineAuthError(msg, **kwargs)
        error = LineApiError(msg, **kwargs)
        self._notify_api_error(error)
        raise error

    def close(self) -> None:
        """Close the independent HMAC and E2EE bridge processes once each."""
        seen: set[int] = set()
        for bridge in (self._signer, self._bridge):
            if bridge is None or id(bridge) in seen:
                continue
            seen.add(id(bridge))
            close = getattr(bridge, "close", None)
            if callable(close):
                close()

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        """The gateway sometimes wraps the result in ``{"data": ...}`` (the
        axios interceptor in the extension unwraps ``data.data``)."""
        if isinstance(payload, dict) and set(payload) <= {"data", "status", "message"}:
            if "data" in payload:
                return payload["data"]
        return payload

    @staticmethod
    def _extract_error(
        payload: Any, resp: requests.Response
    ) -> tuple[int | None, str | None, Any]:
        code: int | None = None
        reason: str | None = None
        meta: Any = None
        if isinstance(payload, dict):
            err = payload.get("error", payload)
            if isinstance(err, dict):
                code = err.get("code", err.get("statusCode"))
                reason = err.get("message") or err.get("reason") or err.get("debugMessage")
                meta = err.get("metadata") or err.get("parameterMap")
                # The gateway wraps the real Thrift exception in `data`
                # (e.g. {"code":10051,"message":"RESPONSE_ERROR",
                #        "data":{"name":"TalkException","code":82,
                #                "reason":"can not send using plain mode"}}).
                # Surface that inner code/reason — it is what actually matters.
                inner = err.get("data")
                if isinstance(inner, dict) and (
                    inner.get("code") is not None or inner.get("reason")
                ):
                    code = inner.get("code", code)
                    reason = (
                        inner.get("reason")
                        or inner.get("alertMessage")
                        or inner.get("message")
                        or reason
                    )
                    meta = inner.get("parameterMap") or inner.get("metadata") or meta
        # Talk auth code can also arrive as a header.
        if code is None:
            hv = resp.headers.get("x-line-resp-code") or resp.headers.get(
                "X-Line-Response-Code"
            )
            if hv and hv.isdigit():
                code = int(hv)
        elif isinstance(code, str):
            try:
                code = int(code)
            except ValueError:
                code = None
        return code, reason, meta
