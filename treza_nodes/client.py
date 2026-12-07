"""A small client for Treza's REST API (POST /api/v1/tools/<name>).

Every render follows the same order: ask Treza for a quote, stop if the quote
is over the Max cost the user set, start the render once at the quoted price,
then wait for the finished file.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

VERSION = "0.1.4"
USER_AGENT = f"treza-comfyui/{VERSION}"
TOP_UP_URL = "https://www.trezalabs.com/platform/settings"
KEYS_PAGE = "https://www.trezalabs.com/platform/api-keys"
FINISHED = {"success", "error", "partial", "cancelled"}
STALE_QUOTE_CODES = {"STALE_QUOTE", "QUOTE_MISMATCH", "UNKNOWN_QUOTE"}

Data = dict[str, Any]


API_URL = "https://www.trezalabs.com"
"""Treza's API. Fixed: the key only ever goes to Treza (tests patch this constant)."""


def base_url() -> str:
    return API_URL


MEDIA_HOSTS = frozenset({"media.trezalabs.com", "www.trezalabs.com"})
"""The only hosts the pack downloads from: Treza's media CDN, where every finished file lives."""

UPLOAD_HOSTS = frozenset(
    {
        "treza-media-prod.s3-accelerate.amazonaws.com",
        "treza-media-prod.s3.amazonaws.com",
        "treza-media-prod.s3.us-east-1.amazonaws.com",
    }
)
"""The only hosts the pack uploads to: Treza's media bucket, through the signed link Treza hands out."""


def treza_url(url: Any, hosts: frozenset[str], what: str) -> str:
    """The link, if it is https on one of Treza's own hosts; a TrezaError otherwise.

    No request ever goes to a host a workflow or a response names, so the pack
    can't be pointed at the ComfyUI machine's own network (SSRF).
    """
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        parts, port = None, None
    host = (parts.hostname or "").lower() if parts else ""
    if not parts or parts.scheme != "https" or host not in hosts or parts.username or parts.password or port not in (None, 443):
        raise TrezaError(f"Only Treza's own https links can be used for the {what}, such as the url output of a Treza node.", 0, "NotTrezaLink")
    return text


class TrezaError(Exception):
    """A refusal from Treza, worded for the person running the workflow."""

    def __init__(self, message: str, status: int = 0, code: str | None = None, body: Data | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body or {}


def compact(fields: Data) -> Data:
    """Drop empty values, so an optional field left blank gets Treza's default."""
    return {k: v for k, v in fields.items() if v is not None and v != "" and v != []}


def to_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def max_cost(value: Any) -> float:
    """The optional price cap on a render: infinity when Max cost is left empty.

    It used to be required, with a default per tool ($2 for video). That default
    stopped clips people meant to make: 8 seconds of Seedance 2.5 is $2.63.
    """
    number = to_number(value)
    return number if number is not None and number > 0 else float("inf")


def price_limit(cap: float) -> float | None:
    """The cap as Treza's maxPriceUsd, or None (not sent) when there is none."""
    return cap if cap != float("inf") else None


class TrezaClient:
    def __init__(self, api_key: str, session: requests.Session | None = None):
        self.api_key = (api_key or "").strip()
        self.session = session or requests.Session()

    # ------------------------------------------------------------- requests

    def request(self, tool: str, args: Data | None = None) -> tuple[bool, int, Data]:
        """Call one tool without raising on a refusal: (ok, HTTP status, body)."""
        response = self.session.post(
            f"{base_url()}/api/v1/tools/{tool}",
            json=compact(args or {}),
            headers={"Authorization": f"Bearer {self.api_key}", "User-Agent": USER_AGENT},
            timeout=(10, 60),
        )
        try:
            body = response.json()
        except ValueError:
            body = {"error": response.text[:300]}
        if not isinstance(body, dict):
            body = {"result": body}
        return response.status_code < 400, response.status_code, body

    def call(self, tool: str, args: Data | None = None) -> Data:
        ok, status, body = self.request(tool, args)
        if ok:
            return body
        raise refusal(status, body)

    # ----------------------------------------------------------------- runs

    def start_quoted(self, max_cost_usd: float, quote: Callable[[], tuple[bool, int, Data]], inputs: Data | None = None) -> Data:
        """Quote, check the cap and the balance, then start the render once."""
        for attempt in range(3):
            ok, status, quoted = quote()
            if not ok:
                if quoted.get("code") == "OVER_BUDGET":
                    raise over_budget(to_number(quoted.get("estimatedChargeUsd")), max_cost_usd)
                raise refusal(status, quoted)
            pipeline_id = str(quoted.get("pipelineId"))
            price = to_number(quoted.get("estimatedChargeUsd"))
            if price is None or price > max_cost_usd:
                raise over_budget(price, max_cost_usd)
            if quoted.get("sufficient") is False:
                balance = to_number(quoted.get("balanceUsd")) or 0
                raise TrezaError(
                    f"This render costs ${price:.2f} and your Treza balance is ${balance:.2f}. "
                    f"Nothing was spent. Add credits at {quoted.get('topUpUrl') or TOP_UP_URL}",
                    402,
                    "InsufficientCredits",
                )
            base = compact({"pipelineId": pipeline_id, "inputs": inputs})
            quote_id = quoted.get("quoteId")
            start = {**base, "quoteId": quote_id} if isinstance(quote_id, str) else {**base, "requestId": str(uuid.uuid4())}
            ok, status, run = self.request("run_pipeline", start)
            if ok:
                return {"quoted": quoted, "runId": str(run.get("runId")), "pipelineId": pipeline_id, "priceUsd": price}
            code = run.get("code")
            if attempt < 2 and code in STALE_QUOTE_CODES:
                continue
            if code == "PRICE_CHANGED":
                new_price = to_number(run.get("estimatedChargeUsd"))
                if new_price is None or new_price > max_cost_usd:
                    raise over_budget(new_price, max_cost_usd)
                again = self.call("run_pipeline", {**base, "requestId": str(uuid.uuid4())})
                return {"quoted": quoted, "runId": str(again.get("runId")), "pipelineId": pipeline_id, "priceUsd": new_price}
            raise refusal(status, run)
        raise TrezaError("Treza's quote kept changing. Queue the workflow again.")

    def wait_for_run(self, pipeline_id: str, run_id: str, wait_seconds: float, on_poll: Callable[[Data], None] | None = None) -> Data:
        """Poll a run until it finishes or the wait is used up. Returns the run as last seen.

        on_poll is called with each answer. When it raises (ComfyUI's Cancel
        button does), the render is cancelled in Treza before the error goes on.
        """
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            run = self.call("get_run", {"pipelineId": pipeline_id, "runId": run_id})
            if run.get("status") != "running":
                return run
            pause = min(max(to_number(run.get("pollAfterSec")) or 3, 2), 10)
            if time.monotonic() + pause >= deadline:
                return run
            slept = 0.0
            try:
                while slept < pause:
                    if on_poll:
                        on_poll(run)
                    time.sleep(min(0.5, pause - slept))
                    slept += 0.5
            except BaseException:
                try:
                    self.request("cancel_run", {"pipelineId": pipeline_id, "runId": run_id})
                except Exception:
                    pass
                raise

    # -------------------------------------------------------------- uploads

    def upload(self, data: bytes, content_type: str, name: str) -> str:
        """Put a file in the account's Treza library and return its library URL."""
        target = self.call("create_upload_url", {"contentType": content_type})
        upload_url = treza_url(target.get("uploadUrl"), UPLOAD_HOSTS, "upload")
        put = self.session.put(upload_url, data=data, headers={"Content-Type": content_type}, timeout=(10, 300), allow_redirects=False)
        if put.status_code >= 300:
            raise TrezaError(f"The upload to Treza was refused (HTTP {put.status_code}). Queue the workflow again.", put.status_code, "UploadRefused")
        imported = self.call("import_media", {"url": str(target.get("mediaUrl")), "name": name})
        url = imported.get("url")
        if not isinstance(url, str) or not url:
            raise TrezaError("Treza took the upload but did not return its address. Queue the workflow again.")
        return url

    def download(self, url: str) -> bytes:
        """Fetch a finished file from Treza's media CDN. Media links are public, so no API key is sent."""
        url = treza_url(url, MEDIA_HOSTS, "download")
        response = self.session.get(url, headers={"User-Agent": USER_AGENT}, timeout=(10, 300), allow_redirects=False)
        if response.status_code >= 300:
            raise TrezaError(f"The finished file could not be downloaded (HTTP {response.status_code}): {url}", response.status_code, "Download")
        return response.content


# ----------------------------------------------------------------- wording


def refusal(status: int, body: Data) -> TrezaError:
    message = body.get("error") if isinstance(body.get("error"), str) and body.get("error") else f"Treza answered HTTP {status}."
    code = body.get("code") if isinstance(body.get("code"), str) else None
    if status == 401:
        return TrezaError(f"{message} Check your Treza API key ({KEYS_PAGE}).", status, code, body)
    if status == 402:
        return TrezaError(f"{message} Add credits at {body.get('topUpUrl') or TOP_UP_URL}", status, code or "InsufficientCredits", body)
    if status == 429:
        return TrezaError(f"{message} Wait {int(to_number(body.get('retryAfterSec')) or 60)} seconds and try again.", status, code, body)
    return TrezaError(str(message), status, code, body)


def over_budget(price: float | None, max_cost_usd: float) -> TrezaError:
    shown = f"${price:.2f}" if price is not None else "more"
    return TrezaError(
        f"This render costs {shown}, over the Max cost of ${max_cost_usd:.2f}. Nothing was spent. "
        "Raise Max cost, or ask for less (a shorter clip or a cheaper model).",
        400,
        "OverBudget",
    )


def primary_url(run: Data, key: str | None = None) -> str | None:
    """The finished file: the named output, or else the first URL among the outputs."""
    outputs = run.get("outputs") if isinstance(run.get("outputs"), dict) else {}
    if key and isinstance(outputs.get(key), str):
        return outputs[key]
    for value in outputs.values():
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    return None


def stopped_message(run: Data) -> str:
    """Why a finished run stopped short, from its notes and the first step that broke."""
    if run.get("status") == "cancelled":
        reason = run.get("cancelReason")
        return f"The render was cancelled{': ' + reason if isinstance(reason, str) and reason else ''}."
    reasons = [run.get("statusNote"), run.get("refusalNote")]
    for node in run.get("nodes") or []:
        if isinstance(node, dict) and isinstance(node.get("error"), str):
            reasons.append(f"{node.get('label') or node.get('type')}: {node['error']}")
            break
    said = " ".join(r for r in reasons if isinstance(r, str) and r)
    return f"The render stopped before it finished. {said}".strip()


def run_item(run: Data, output_key: str | None = None, extra: Data | None = None) -> Data:
    """One render as a flat result: the file first, then status, price and the IDs to look it up."""
    status = str(run.get("status") or "running")
    duration_ms = to_number(run.get("durationMs"))
    return compact(
        {
            "url": primary_url(run, output_key),
            "status": status,
            "finished": status in FINISHED,
            **(extra or {}),
            "render_seconds": round(duration_ms / 1000, 1) if duration_ms is not None else None,
            "outputs": run.get("outputs") if isinstance(run.get("outputs"), dict) and run.get("outputs") else None,
            "run_id": run.get("runId"),
            "pipeline_id": run.get("pipelineId"),
            "started_at": run.get("startedAt"),
            "finished_at": run.get("finishedAt"),
            "status_note": run.get("statusNote") or run.get("refusalNote"),
        }
    )


def finished_or_raise(run: Data) -> None:
    """A render that broke or was cancelled stops the workflow with the reason."""
    if run.get("status") in ("error", "cancelled"):
        raise TrezaError(
            f"{stopped_message(run)} Open the pipeline in Treza to see which step stopped: "
            f"https://www.trezalabs.com/platform/pipelines/{run.get('pipelineId')}",
            0,
            "RenderCancelled" if run.get("status") == "cancelled" else "RenderStopped",
        )
