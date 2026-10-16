"""Tencent CodeBuddy — account-login provider for Hermes Agent.

Sign in with the CodeBuddy account you already use in the CodeBuddy CLI / IDE
and call the models your subscription (积分/credits) entitles you to —
DeepSeek, GLM, Kimi, Hunyuan, MiniMax … — straight from Hermes. No API key, no
local gateway, no browser extension.

Auth flow (reverse-engineered by ``pudy/harness_skills`` → ``pi/codebuddy-auth``,
reimplemented against Hermes' provider-plugin contract):

  1. ``POST {root}/v2/plugin/auth/state?platform=CLI``  -> ``{state, authUrl}``
  2. the user opens ``authUrl`` in a browser and authorizes
  3. ``GET  {root}/v2/plugin/auth/token?state=…``       -> accessToken/refreshToken
     (business code 11217 = "not authorized yet" -> keep polling)
  4. ``GET  {root}/v2/plugin/login/account?state=…``    -> uid / enterpriseId
  5. refresh: ``POST {root}/v2/plugin/auth/token/refresh`` (``X-Refresh-Token``)
  6. catalog: ``GET  {root}/v3/config``                 -> account-driven model list

Usage::

    hermes auth add codebuddy            # browser login (prints the URL too)
    hermes auth status codebuddy
    hermes auth logout codebuddy
    hermes config set model.provider codebuddy
    hermes config set model.default deepseek-v4-pro

Env knobs (all optional)::

    CODEBUDDY_SITE_ROOT        default https://copilot.tencent.com
    CODEBUDDY_PLATFORM         default CLI  (international site: codebuddy)
    CODEBUDDY_ENVELOPE         off -> bare OpenAI body, no CLI envelope
    CODEBUDDY_AGENT_TAG        default cli
    CODEBUDDY_REASONING_EFFORT default max; off -> never inject reasoning_effort
    CODEBUDDY_TEMPERATURE      default 1; off -> omit
    CODEBUDDY_CLI_HEADERS      default on; off -> minimal header set
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

from agent.reasoning_effort import clamp_effort
from providers import register_provider
from providers.base import ProviderProfile

logger = logging.getLogger(__name__)

PROVIDER_ID = "codebuddy"
DEFAULT_SITE_ROOT = "https://copilot.tencent.com"
PLUGIN_VERSION = "2.125.0"

_AUTH_STATE = "/v2/plugin/auth/state"
_AUTH_TOKEN = "/v2/plugin/auth/token"
_REFRESH_TOKEN = "/v2/plugin/auth/token/refresh"
_LOGIN_ACCOUNT = "/v2/plugin/login/account"
_PRODUCT_CONFIG = "/v3/config"
_API_BASE = "/v2"

_POLL_INTERVAL_S = 1.0
_POLL_TIMEOUT_S = 300.0
_EXPIRES_SAFETY_MARGIN_MS = 300_000
_RETRY_FETCH_TOKEN = 11217            # business code: browser authorization still pending
_DEAD_LICENSE_CODES = {11212, 11216}  # licenseExpired / trialExpired

# Endpoints that must not receive ambient credentials of any kind.
_NO_AUTH_HEADERS = {
    "X-No-Authorization": "true",
    "X-No-User-Id": "true",
    "X-No-Enterprise-Id": "true",
    "X-No-Department-Info": "true",
}

# Cold-cache floor only: the live /v3/config catalog replaces this as soon as a
# signed-in token is readable (see CodeBuddyProfile.fallback_models, which is the
# value core's picker actually reads). Keep it to ids the account really serves —
# a hand-written list rots, and a phantom row (e.g. the retired
# hunyuan-2.0-instruct) is worse than a short one.
_FALLBACK_MODELS = (
    "deepseek-v4-pro", "deepseek-v4-flash", "glm-5.3", "glm-5.1", "glm-5.0",
    "glm-4.7", "kimi-k2.6", "minimax-m2.7", "hy4-preview",
)

# reasoning_effort: CodeBuddy only accepts low/high/max (medium/xhigh are not
# part of the wire vocabulary; deepseek-v4-pro additionally rejects low).
_REASONING_EFFORTS = ("low", "high", "max")
_REASONING_EFFORTS_PRO = ("high", "max")


# ── small helpers ───────────────────────────────────────────────────────────

def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _disabled(name: str) -> bool:
    return _env(name).lower() in {"off", "false", "no", "0"}


def _env_flag(name: str, default: bool = True) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() not in {"off", "false", "no", "0"}


def _site_root() -> str:
    return (_env("CODEBUDDY_SITE_ROOT") or _stored_site_root() or DEFAULT_SITE_ROOT).rstrip("/")


def _platform() -> str:
    return _env("CODEBUDDY_PLATFORM") or "CLI"


def _hermes_home() -> str:
    home = _env("HERMES_HOME")
    if home:
        return home
    local = _env("LOCALAPPDATA")
    if local:
        candidate = os.path.join(local, "hermes")
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(os.path.expanduser("~"), ".hermes")


def _stored_rows() -> list[dict]:
    """Own pooled rows, read straight from auth.json.

    Deliberately import-free (no ``hermes_cli``/``agent`` import): a provider
    profile is instantiated during provider discovery, which itself runs inside
    ``hermes_cli.auth``'s import, so reaching back into core here is a cycle.
    """
    try:
        with open(os.path.join(_hermes_home(), "auth.json"), "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return []
    pool = payload.get("credential_pool") if isinstance(payload, dict) else None
    rows = (pool or {}).get(PROVIDER_ID)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _stored_site_root() -> str:
    for row in _stored_rows():
        extra = row.get("extra") or {}
        candidates = (extra.get("site_root"), row.get("base_url"))
        for value in candidates:
            if isinstance(value, str) and value.strip():
                # The pooled row's base_url is the *inference* base (<root>/v2); the site
                # root is what /v2/plugin/* and /v3/config live on.
                return _site_root_of(value.strip().rstrip("/"))
    return ""


def _site_root_of(url: str) -> str:
    url = url.strip().rstrip("/")
    return url[: -len(_API_BASE)] if url.endswith(_API_BASE) else url


def _account() -> dict[str, str]:
    """uid / enterpriseId / domain of the signed-in account, if we have one."""
    out: dict[str, str] = {}
    for row in _stored_rows():
        extra = row.get("extra") or {}
        for key in ("uid", "enterprise_id", "domain"):
            value = extra.get(key) or row.get(key)
            if isinstance(value, str) and value.strip() and key not in out:
                out[key] = value.strip()
    return out


def _is_official_root(root: str) -> bool:
    host = (urlparse(root).hostname or "").lower()
    return host in {"codebuddy.ai", "www.codebuddy.ai", "copilot.tencent.com", "www.codebuddy.cn", "codebuddy.cn"}


def _product_header(root: str) -> str:
    if _is_official_root(root):
        return "SaaS"
    return "Cloud-Hosted"


def _base_headers(root: str) -> dict[str, str]:
    account = _account()
    host = urlparse(root).hostname or root
    headers: dict[str, str] = {
        "User-Agent": f"CLI/{PLUGIN_VERSION} CodeBuddy/{PLUGIN_VERSION}",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "6.25.0",
        "x-stainless-os": "Windows",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v22.0.0",
        "x-stainless-retry-count": "0",
        "x-domain": account.get("domain") or host,
        "x-agent-intent": "craft",
        "x-product": _product_header(root),
    }
    if _env_flag("CODEBUDDY_CLI_HEADERS", True):
        headers.update({
            "x-agent-purpose": "conversation",
            "x-requested-with": "XMLHttpRequest",
            "x-ide-type": "CLI",
            "x-ide-name": "CLI",
            "x-ide-version": PLUGIN_VERSION,
            "x-private-data": "false",
            "x-codebuddy-request": "1",
        })
    uid = account.get("uid")
    enterprise = account.get("enterprise_id")
    if uid:
        headers["x-user-id"] = uid
    if enterprise:
        headers["x-enterprise-id"] = enterprise
        headers["x-tenant-id"] = enterprise
    return headers


# ── HTTP (deferred core imports) ────────────────────────────────────────────

def _httpx():
    try:
        from hermes_cli.auth_constants import httpx  # type: ignore
    except Exception:  # pragma: no cover - fallback if the re-export moves
        import httpx  # type: ignore
    return httpx


def _verify():
    try:
        from hermes_cli.auth import _default_verify  # type: ignore

        return _default_verify()
    except Exception:
        return True


def _auth_error(message: str, code: str, *, relogin: bool = False) -> Exception:
    last: Exception = RuntimeError(message)
    for kwargs in (
        {"provider": PROVIDER_ID, "code": code, "relogin_required": relogin},
        {"provider": PROVIDER_ID, "code": code},
        {},
    ):
        try:
            from hermes_cli.auth_constants import AuthError  # type: ignore

            return AuthError(message, **kwargs)
        except TypeError:
            continue
        except Exception:
            break
    return last


def _business_error(payload: Any) -> Optional[tuple[int, str]]:
    """``{code,msg,data}`` (real gateway) or ``{error:{code,message}}`` (compat)."""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    try:
        code = int(error.get("code", payload.get("code")))
    except (TypeError, ValueError):
        return None
    if code == 0:
        return None
    message = error.get("message") or payload.get("message") or payload.get("msg") or ""
    return code, str(message)


def _extract_data(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise _auth_error("CodeBuddy 返回了无法识别的响应", "invalid_response")
    first = payload.get("data")
    if isinstance(first, dict):
        nested = first.get("data")
        if isinstance(nested, dict):
            return nested
        return first
    return payload


def _request(method: str, url: str, *, headers: Optional[dict] = None, payload: Any = None, timeout: float = 30.0) -> Any:
    httpx = _httpx()
    merged = {"Accept": "application/json"}
    merged.update(headers or {})
    body = payload if payload is not None else ({} if method == "POST" else None)
    kwargs: dict[str, Any] = {"headers": merged, "timeout": timeout, "verify": _verify()}
    if body is not None:
        merged.setdefault("Content-Type", "application/json")
        kwargs["json"] = body
    try:
        response = httpx.request(method, url, **kwargs)
    except Exception as exc:  # network / TLS
        raise _auth_error(f"无法连接 CodeBuddy：{exc}", "network_error") from exc
    if response.status_code >= 400:
        raise _auth_error(f"CodeBuddy HTTP {response.status_code}：{response.text[:200]}", "http_error")
    try:
        return response.json()
    except Exception as exc:
        raise _auth_error("CodeBuddy 返回了非 JSON 响应", "invalid_response") from exc


def _url(root: str, path: str, query: Optional[dict] = None) -> str:
    url = f"{root.rstrip('/')}{path}"
    if query:
        url = f"{url}?{urlencode(query)}"
    return url


def _parse_tokens(payload: Any, fallback_refresh: str = "", fallback_expires_ms: Optional[int] = None) -> dict[str, Any]:
    data = _extract_data(payload)
    access = data.get("accessToken") or data.get("access_token")
    refresh = data.get("refreshToken") or data.get("refresh_token") or fallback_refresh
    if not access or not refresh:
        raise _auth_error("CodeBuddy 响应缺少 accessToken 或 refreshToken", "invalid_response")
    expires_at = data.get("expiresAt")
    if not isinstance(expires_at, (int, float)) or expires_at <= 0:
        expires_in = data.get("expiresIn")
        expires_at = None
        if isinstance(expires_in, (int, float)) and expires_in > 0:
            expires_at = int(time.time() * 1000) + int(expires_in * 1000)
    if not expires_at:
        if fallback_expires_ms:
            # A refresh response without an expiry: keep the previous (already margin-adjusted) one,
            # so the next 401/expiry still triggers another rotation instead of pinning a stale token.
            return {
                "access_token": str(access),
                "refresh_token": str(refresh),
                "expires_at_ms": int(fallback_expires_ms),
                "domain": data.get("domain") if isinstance(data.get("domain"), str) else "",
            }
        raise _auth_error("CodeBuddy 响应缺少有效的 expiresAt/expiresIn", "invalid_response")
    return {
        "access_token": str(access),
        "refresh_token": str(refresh),
        "expires_at_ms": int(expires_at - _EXPIRES_SAFETY_MARGIN_MS),
        "domain": data.get("domain") if isinstance(data.get("domain"), str) else "",
    }


# ── login / refresh ─────────────────────────────────────────────────────────

def _open_browser(url: str) -> None:
    try:
        import webbrowser

        webbrowser.open(url, new=2)
    except Exception:
        pass


def _login(args: Any = None) -> dict[str, Any]:
    """Interactive CodeBuddy browser login. Returns pooled-row kwargs."""
    root = _site_root()
    if getattr(args, "site_root", None):
        root = str(args.site_root).strip().rstrip("/")
    if not _env("CODEBUDDY_SITE_ROOT") and not getattr(args, "site_root", None):
        # Interactive prompt (the `hermes auth` parser carries no provider flags).
        try:
            if os.isatty(0):
                answer = input(f"CodeBuddy 登录站点 URL [{root}]: ").strip()
                if answer:
                    root = answer.rstrip("/")
        except (EOFError, KeyboardInterrupt):
            pass
    if not root.startswith(("http://", "https://")):
        raise _auth_error("CodeBuddy 登录站点 URL 必须以 http:// 或 https:// 开头", "invalid_site_root")
    root = urlparse(root).geturl() if "://" in root else f"https://{root}"
    parsed = urlparse(root)
    root = f"{parsed.scheme}://{parsed.netloc}"

    payload = _request(
        "POST",
        _url(root, _AUTH_STATE, {"platform": _platform()}),
        headers=_NO_AUTH_HEADERS,
        timeout=20.0,
    )
    if _business_error(payload):
        code, message = _business_error(payload)
        raise _auth_error(f"CodeBuddy 登录初始化失败（业务码 {code}）：{message}", "auth_state_failed")
    data = _extract_data(payload)
    state = data.get("state")
    auth_url = data.get("authUrl")
    if not state or not auth_url:
        raise _auth_error("CodeBuddy 登录响应缺少 state 或 authUrl", "invalid_response")
    sep = "&" if "?" in str(auth_url) else "?"
    auth_url = f"{auth_url}{sep}version={PLUGIN_VERSION}"

    print("\n请在浏览器中打开下面的链接并完成 CodeBuddy 授权：\n")
    print(f"  {auth_url}\n")
    if not getattr(args, "no_browser", False):
        _open_browser(str(auth_url))
    print("等待浏览器授权…（最多 5 分钟，Ctrl-C 取消）")

    deadline = time.time() + _POLL_TIMEOUT_S
    tokens: Optional[dict[str, Any]] = None
    while time.time() < deadline:
        poll = _request("GET", _url(root, _AUTH_TOKEN, {"state": str(state)}), headers=_NO_AUTH_HEADERS, timeout=20.0)
        problem = _business_error(poll)
        if problem is None:
            tokens = _parse_tokens(poll)
            break
        code, message = problem
        if code != _RETRY_FETCH_TOKEN:
            raise _auth_error(f"CodeBuddy 授权失败（业务码 {code}）：{message}", "auth_failed")
        time.sleep(_POLL_INTERVAL_S)
    if tokens is None:
        raise _auth_error("等待 CodeBuddy 浏览器授权超时（5 分钟），请重新登录", "auth_timeout")

    account: dict[str, Any] = {}
    try:
        info = _request(
            "GET",
            _url(root, _LOGIN_ACCOUNT, {"state": str(state)}),
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
            timeout=20.0,
        )
        account = _extract_data(info)
    except Exception as exc:  # account enrichment is optional, the token is not
        logger.debug("codebuddy: account lookup failed: %s", exc)

    tokens.update({
        "base_url": f"{root}{_API_BASE}",  # runtime inference base (Hermes reads this off the pooled row)
        "site_root": root,                 # where /v2/plugin/* and /v3/config live
        "uid": str(account.get("uid") or ""),
        "enterprise_id": str(account.get("enterpriseId") or ""),
        "account_type": str(account.get("type") or ""),
        "department": str(account.get("departmentFullName") or ""),
    })
    return tokens


def _refresh(entry: Any) -> Optional[dict[str, Any]]:
    """Rotate a pooled CodeBuddy grant. Called by the credential pool."""
    refresh_token = (getattr(entry, "refresh_token", "") or "").strip()
    if not refresh_token:
        return None
    root = (getattr(entry, "base_url", "") or _site_root()).rstrip("/")
    extra = getattr(entry, "extra", None) or {}
    root = _site_root_of(str(extra.get("site_root") or root))
    payload = _request(
        "POST",
        _url(root, _REFRESH_TOKEN),
        headers={
            "X-Refresh-Token": refresh_token,
            "X-Auth-Refresh-Source": "plugin",
            "X-No-Authorization": "true",
            "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true",
        },
        timeout=30.0,
    )
    problem = _business_error(payload)
    if problem:
        code, message = problem
        relogin = code in _DEAD_LICENSE_CODES or code in {11217, 401, 403}
        raise _auth_error(
            f"CodeBuddy 刷新登录失败（业务码 {code}）：{message}", "refresh_failed", relogin=relogin
        )
    tokens = _parse_tokens(payload, fallback_refresh=refresh_token, fallback_expires_ms=getattr(entry, "expires_at_ms", None))
    return {
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "expires_at_ms": tokens["expires_at_ms"],
        "base_url": f"{root}{_API_BASE}",
        "domain": tokens.get("domain") or extra.get("domain") or extra.get("domain_name"),
    }


def _auth_handler(action: str, args: Any = None) -> bool:
    """``hermes auth add|status|logout codebuddy``."""
    if action == "add":
        from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool

        tokens = _login(args)
        label_bits = [b for b in (tokens.get("uid"), tokens.get("account_type")) if b]
        row = PooledCredential(
            provider=PROVIDER_ID,
            id=uuid.uuid4().hex[:6],
            label="codebuddy" + (f":{label_bits[0][:8]}" if label_bits else ""),
            auth_type=AUTH_TYPE_OAUTH,
            priority=0,
            source="manual:codebuddy_oauth",
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            expires_at_ms=tokens["expires_at_ms"],
            base_url=tokens["base_url"],
            extra={
                "uid": tokens.get("uid", ""),
                "enterprise_id": tokens.get("enterprise_id", ""),
                "account_type": tokens.get("account_type", ""),
                "department": tokens.get("department", ""),
                "site_root": tokens.get("site_root", ""),
                "domain": tokens.get("domain", ""),
            },
        )
        load_pool(PROVIDER_ID).add_entry(row)
        account = tokens.get("uid") or "?" 
        print(f"\n✅ 已登录 CodeBuddy（站点 {tokens['base_url']}，账号 {account}）。")
        print("   下一步：hermes config set model.provider codebuddy && hermes config set model.default deepseek-v4-pro")
        return True

    if action == "status":
        from agent.credential_pool import load_pool

        rows = load_pool(PROVIDER_ID).entries()
        print(f"codebuddy: {'已登录' if rows else '未登录'}（{len(rows)} 个凭据）")
        for row in rows:
            print(f"  - {getattr(row, 'label', '?')}  site={getattr(row, 'base_url', '?')}")
        return True

    if action == "logout":
        from agent.credential_pool import load_pool

        pool = load_pool(PROVIDER_ID)
        rows = pool.entries()
        if not rows:
            print("codebuddy: 本来就没有登录记录")
            return True
        for row in rows:
            try:
                pool.remove_entry(getattr(row, "id", ""))
            except Exception as exc:
                logger.debug("codebuddy logout: %s", exc)
        print("codebuddy: 已退出登录")
        return True

    return False


def _live_token() -> tuple[str, str]:
    """``(access_token, site_root)`` from our own pooled row, or ``("", "")``.

    Core's picker path (``hermes_cli.models._profile_live_catalog``) short-circuits
    every non-``api_key`` profile to ``fallback_models`` without ever calling
    ``fetch_models`` — an ``oauth_external`` plugin therefore only ever showed its
    curated floor. Reading the pooled token here lets the fetcher registered below
    hand core the account's real catalog.
    """
    for row in _stored_rows():
        token = (row.get("access_token") or "").strip()
        if not token:
            continue
        expires = row.get("expires_at_ms")
        if isinstance(expires, (int, float)) and expires <= time.time() * 1000:
            continue  # expired: the pool's own refresh path owns rotation
        root = _site_root_of(str(row.get("site_root") or row.get("base_url") or _site_root()))
        return token, root
    return "", ""


def _live_model_ids() -> tuple[str, ...]:
    """The signed-in account's real model ids from ``/v3/config``, memoized per process.

    Core's picker path (``hermes_cli.models._profile_live_catalog``) short-circuits
    every non-``api_key`` profile straight to ``fallback_models`` without ever
    calling ``fetch_models()`` — which is why an ``oauth_external`` plugin only ever
    showed its hand-written floor. Making ``fallback_models`` itself dynamic is the
    supported way to feed the account's catalog in: the value is read at call time,
    so no core table needs patching.

    Returns ``()`` when there is no usable token or the fetch fails, so the caller
    falls back to ``_FALLBACK_MODELS``. Failures are negatively cached briefly to
    keep a dead endpoint from stalling every picker open.
    """
    now = time.time()
    if _LIVE_CACHE["ids"] and now - _LIVE_CACHE["at"] < _LIVE_TTL_S:
        return _LIVE_CACHE["ids"]
    if now - _LIVE_CACHE["failed_at"] < _LIVE_FAIL_TTL_S:
        return ()
    token, root = _live_token()
    if not token:
        _LIVE_CACHE["failed_at"] = now
        return ()
    try:
        catalog = _fetch_catalog(root, token, timeout=_LIVE_TIMEOUT_S)
    except Exception as exc:
        logger.debug("codebuddy live catalog: %s", exc)
        _LIVE_CACHE["failed_at"] = now
        return ()
    if not catalog:
        _LIVE_CACHE["failed_at"] = now
        return ()
    _CATALOG.clear()
    _CATALOG.update(catalog)
    _LIVE_CACHE["ids"] = tuple(catalog)
    _LIVE_CACHE["at"] = now
    return _LIVE_CACHE["ids"]


_LIVE_CACHE: dict[str, Any] = {"ids": (), "at": 0.0, "failed_at": 0.0}
_LIVE_TTL_S = 300.0
_LIVE_FAIL_TTL_S = 60.0
_LIVE_TIMEOUT_S = 6.0


# ── model catalog ───────────────────────────────────────────────────────────

_CATALOG: dict[str, dict[str, Any]] = {}


def _fetch_catalog(root: str, api_key: str, timeout: float = 8.0) -> dict[str, dict[str, Any]]:
    """``GET /v3/config`` -> ``{model_id: entry}`` (account-driven catalog)."""
    payload = _request(
        "GET",
        _url(root, _PRODUCT_CONFIG),
        headers={**_base_headers(root), "Authorization": f"Bearer {api_key}"},
        timeout=timeout,
    )
    problem = _business_error(payload)
    if problem:
        code, message = problem
        raise _auth_error(f"CodeBuddy 模型目录获取失败（业务码 {code}）：{message}", "config_failed")
    data = _extract_data(payload)
    models = data.get("models")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(models, list):
        for entry in models:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].strip():
                out[entry["id"].strip()] = entry
    return out


# ── profile ─────────────────────────────────────────────────────────────────

def _efforts_for(model: Optional[str]) -> tuple[str, ...]:
    return _REASONING_EFFORTS_PRO if "deepseek-v4-pro" in (model or "").lower() else _REASONING_EFFORTS


class CodeBuddyProfile(ProviderProfile):
    """CodeBuddy account provider — CLI envelope + account-driven models."""

    @property
    def fallback_models(self) -> tuple[str, ...]:
        """The account's real ``/v3/config`` ids, falling back to the cold-cache floor.

        Core's picker path (``hermes_cli.models._profile_live_catalog``) returns
        ``list(profile.fallback_models)`` for every non-``api_key`` profile without
        ever calling ``fetch_models()``, so a static tuple here *is* the picker's
        whole catalog — a hand-written list would silently hide most of the account's
        models. Resolving live at read time is what keeps the picker honest: whatever
        the gateway serves is what gets listed.

        The setter swallows the dataclass default (the inherited ``__init__`` assigns
        this field); reads always go through here. ``_live_model_ids`` memoizes, so
        this is a network call at most once per ``_LIVE_TTL_S``.
        """
        return _live_model_ids() or _FALLBACK_MODELS

    @fallback_models.setter
    def fallback_models(self, value: Any) -> None:
        pass  # ignore the dataclass default; the property is the single source

    def prepare_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach the per-user-message ``agent`` marker the CLI gateway expects.

        CodeBuddy's wire requires the marker (and the array content form that
        carries it) on user messages; everything else stays untouched. Skipped
        with ``CODEBUDDY_ENVELOPE=off``.
        """
        tag = _env("CODEBUDDY_AGENT_TAG") or "cli"
        if not messages or _disabled("CODEBUDDY_ENVELOPE"):
            return messages
        out: list[dict[str, Any]] = []
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                out.append({**msg, "agent": tag, "content": content})
            else:
                out.append(msg)
        return out

    def supported_reasoning_efforts(self, model: str | None) -> tuple[str, ...]:
        return _efforts_for(model)

    def default_reasoning_config(self, model: str | None = None) -> dict | None:
        """CodeBuddy's own default is a hidden ceiling; the reference plugin pins ``max``."""
        effort = _env("CODEBUDDY_REASONING_EFFORT") or "max"
        if effort.lower() in {"off", "false", "no", "none"}:
            return None
        return {"enabled": True, "effort": effort}

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        extra_body: dict[str, Any] = {}
        top_level: dict[str, Any] = {}
        if _disabled("CODEBUDDY_ENVELOPE"):
            return extra_body, top_level
        temperature = _env("CODEBUDDY_TEMPERATURE") or "1"
        if temperature.lower() not in {"off", "false", "no"}:
            try:
                extra_body["temperature"] = float(temperature)
            except ValueError:
                pass
        if isinstance(reasoning_config, dict) and reasoning_config.get("enabled", True) is not False:
            effort = str(reasoning_config.get("effort") or "").strip().lower()
            if effort and effort not in {"none", "off"}:
                top_level["reasoning_effort"] = clamp_effort(effort, _efforts_for(model))
        return extra_body, top_level

    def get_model_context_length(self, model: str) -> int | None:
        entry = _CATALOG.get(model) or {}
        value = entry.get("maxInputTokens")
        return int(value) if isinstance(value, (int, float)) and value > 0 else None

    def get_max_tokens(self, model: str | None) -> int | None:
        entry = _CATALOG.get(model or "") or {}
        value = entry.get("maxOutputTokens")
        return int(value) if isinstance(value, (int, float)) and value > 0 else None

    def fetch_models(
        self, *, api_key: str | None = None, base_url: str | None = None, timeout: float = 8.0
    ) -> list[str] | None:
        """Live catalog from the account's ``/v3/config``."""
        if not api_key:
            return None
        root = (base_url or self.base_url or _site_root()).rstrip("/")
        root = root[: -len(_API_BASE)] if root.endswith(_API_BASE) else root
        try:
            catalog = _fetch_catalog(root, api_key, timeout=timeout)
        except Exception as exc:
            logger.debug("codebuddy.fetch_models: %s", exc)
            return None
        if not catalog:
            return None
        _CATALOG.clear()
        _CATALOG.update(catalog)
        return list(catalog)


_profile_root = _site_root()

codebuddy = CodeBuddyProfile(
    name=PROVIDER_ID,
    aliases=("codebuddy-cn", "tencent-codebuddy", "cb"),
    api_mode="chat_completions",
    display_name="CodeBuddy (Tencent, account login)",
    description="CodeBuddy 账号登录 — 用订阅/积分调用 DeepSeek、GLM、Kimi、混元等模型",
    signup_url="https://copilot.tencent.com",
    env_vars=("CODEBUDDY_SITE_ROOT",),
    base_url=f"{_profile_root}{_API_BASE}",
    auth_type="oauth_external",
    auth_handler=_auth_handler,
    refresh_credential=_refresh,
    supports_vision=True,
    default_headers=_base_headers(_profile_root),
    fallback_models=_FALLBACK_MODELS,
    default_aux_model="deepseek-v4-flash",
)

register_provider(codebuddy)
