import json
import random
import time
import urllib.request
import urllib.error
from urllib.parse import urlparse
from aqt import mw
from typing import Dict, Any, List, Optional, Tuple

addon_dir = __name__.split('.')[0]

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MAX_RETRY_WAIT_SECONDS = 65


def _is_allowed_endpoint_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme == "https":
        return bool(parsed.netloc)
    if parsed.scheme == "http":
        return (parsed.hostname or "").lower() in _LOCAL_HOSTS
    return False


def _resolve_batch_endpoint(endpoint: str) -> str:
    clean = endpoint.strip().rstrip("/")
    if clean.endswith("/sync/batch"):
        return clean
    if clean.endswith("/sync"):
        return clean + "/batch"
    if clean.endswith("/session"):
        return clean[:-len("/session")] + "/sync/batch"
    return clean + "/batch"


def _parse_retry_after(headers, body_text: str) -> float:
    header_val = None
    if headers is not None:
        header_val = headers.get("Retry-After")
    if header_val is not None:
        try:
            return float(header_val.strip())
        except ValueError:
            pass
    if body_text:
        try:
            parsed = json.loads(body_text)
            if isinstance(parsed, dict) and "retryAfterSeconds" in parsed:
                return float(parsed["retryAfterSeconds"])
        except Exception:
            pass
    return 5.0


def _post_json_with_retry(
    endpoint: str,
    api_key: str,
    body_obj: Any,
    timeout: int = 15,
    max_retries: int = 3,
) -> Tuple[bool, Optional[Dict[str, Any]], int]:
    if not endpoint or not api_key:
        print("Hinabi add-on: Missing endpoint or API key in config.")
        return False, None, 0

    clean_endpoint = endpoint.strip()
    if not _is_allowed_endpoint_url(clean_endpoint):
        print("Hinabi add-on: Refusing insecure non-HTTPS endpoint.")
        return False, None, 0

    data = json.dumps(body_obj).encode("utf-8")

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(clean_endpoint, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-API-Key", api_key.strip())

        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                if status in (200, 201):
                    res_data = None
                    try:
                        body = response.read().decode("utf-8")
                        if body:
                            res_data = json.loads(body)
                    except Exception as ex:
                        print(f"Hinabi feedback parse notice: {ex}")
                    return True, res_data, status
                return False, None, status
        except urllib.error.HTTPError as e:
            body_text = ""
            try:
                body_text = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass

            if e.code in (429, 503) and attempt < max_retries:
                wait_seconds = min(
                    float(_MAX_RETRY_WAIT_SECONDS),
                    max(1.0, _parse_retry_after(e.headers, body_text)),
                )
                wait_seconds += random.uniform(0.15, 0.75)
                print(
                    f"Hinabi API rate-limited (HTTP {e.code}); retrying in {wait_seconds:.1f}s..."
                )
                time.sleep(wait_seconds)
                continue

            print(f"Hinabi API HTTP {e.code}: {e.reason}")
            if body_text:
                print(f"Hinabi API response body: {body_text[:500]}")
            return False, None, e.code
        except urllib.error.URLError as e:
            if attempt < max_retries:
                time.sleep(min(8.0, 1.5 * (attempt + 1)))
                continue
            print(f"Hinabi API connection error: {e.reason}")
            return False, None, 0

    return False, None, 0


def send_session_payload_with_feedback(payload: Dict[str, Any]) -> Tuple[bool, Optional[Dict[str, Any]]]:
    config = mw.addonManager.getConfig(addon_dir) or {}
    endpoint = config.get("hinabiEndpoint")
    api_key = config.get("apiKey")
    ok, res_data, _ = _post_json_with_retry(endpoint, api_key, payload, timeout=15, max_retries=2)
    return ok, res_data


def send_session_payload(payload: Dict[str, Any]) -> bool:
    success, _ = send_session_payload_with_feedback(payload)
    return success


def send_session_batch(sessions: List[Dict[str, Any]]) -> Tuple[bool, Optional[Dict[str, Any]], int]:
    config = mw.addonManager.getConfig(addon_dir) or {}
    endpoint = config.get("hinabiEndpoint")
    api_key = config.get("apiKey")
    if not endpoint or not api_key:
        print("Hinabi add-on: Missing endpoint or API key in config.")
        return False, None, 0
    batch_endpoint = _resolve_batch_endpoint(endpoint)
    return _post_json_with_retry(
        batch_endpoint,
        api_key,
        {"sessions": sessions},
        timeout=30,
        max_retries=4,
    )


def fetch_languages(endpoint_base: str, api_key: str) -> list:
    """Fetches the user's defined languages from the Hinabi backend."""
    if not endpoint_base or not api_key:
        return []

    clean_endpoint = endpoint_base.strip()
    if not _is_allowed_endpoint_url(clean_endpoint):
        print("Hinabi add-on: Refusing insecure non-HTTPS endpoint.")
        return []

    try:
        parsed = urlparse(clean_endpoint)
        base_url = f"{parsed.scheme}://{parsed.netloc}"
        req_url = f"{base_url}/api/v1/public/languages"

        req = urllib.request.Request(req_url, method="GET")
        req.add_header("X-API-Key", api_key.strip())

        with urllib.request.urlopen(req, timeout=8) as response:
            if response.status == 200:
                return json.loads(response.read().decode("utf-8"))
            return []
    except Exception as e:
        print(f"Hinabi API error fetching languages: {e}")
        return []
