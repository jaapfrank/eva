"""Host-configured client for isolated, verified reusable Python artifacts."""
from dataclasses import dataclass
import hashlib
import json
import os
import threading
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
from urllib.parse import urlsplit
from eva.adapters.connectors.component_evaluation import _NoRedirect
from eva.application.cancellation import WorkInterrupted, check_cancellation


def encoded_input(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _payload(source, input_data):
    if not isinstance(source, str):
        raise ValueError("procedure source must be UTF-8 text")
    source_bytes = source.encode("utf-8")
    input_bytes = encoded_input(input_data)
    if not 1 <= len(source_bytes) <= 16384 or len(input_bytes) > 32768:
        raise ValueError("procedure source or input exceeds bound")
    return source_bytes, input_bytes


def _bound_report(report, image_id, source_bytes, input_bytes):
    if (not isinstance(report, dict) or report.get("contract") != "EvaIsolatedProcedureExecution/v1"
            or report.get("image_id") != image_id
            or report.get("source_sha256") != hashlib.sha256(source_bytes).hexdigest()
            or report.get("input_sha256") != hashlib.sha256(input_bytes).hexdigest()):
        raise ValueError("procedure execution report binding differs")
    return report


class _RequestStop(threading.Event):
    """ProcedureExecutor polls on the request thread; cleanup stays with it."""
    def is_set(self) -> bool:
        try:
            check_cancellation()
        except WorkInterrupted:
            return True
        return super().is_set()


@dataclass(frozen=True)
class LocalProcedureExecutionClient:
    """Only operator settings enter the shared worker profile fingerprint."""
    transport: str
    image_id: str
    timeout_seconds: int
    output_bytes: int

    def __post_init__(self):
        if (self.transport != "local_docker"
                or type(self.timeout_seconds) is not int or self.timeout_seconds != 20
                or type(self.output_bytes) is not int or self.output_bytes != 16384):
            raise ValueError("invalid local procedure execution configuration")
        self._config()  # Validate the immutable image ID at configuration load.

    def _config(self):
        from eva.operations.procedure_execution import ProcedureExecutionConfig
        return ProcedureExecutionConfig(image=self.image_id, deadline_seconds=self.timeout_seconds,
                                        output_bytes=self.output_bytes)

    def execute(self, source, input_data):
        from eva.operations.procedure_execution import ProcedureExecutor
        check_cancellation()
        source_bytes, input_bytes = _payload(source, input_data)
        try:
            report = ProcedureExecutor(self._config()).execute(
                source, input_data, cancel_event=_RequestStop())
        except InterruptedError:
            check_cancellation()
            raise
        check_cancellation()
        if len(encoded_input(report)) > 100000:
            raise ValueError("procedure execution report exceeds bound")
        return _bound_report(report, self.image_id, source_bytes, input_bytes)


@dataclass(frozen=True)
class ProcedureExecutionClient:
    url: str
    token_file: str
    image_id: str
    timeout_seconds: int = 60
    output_bytes: int = 1024

    def __post_init__(self):
        # This is trusted host configuration, never program/model input. An
        # older client file cannot promise more than the executor's minimum.
        if type(self.output_bytes) is not int or not 1024 <= self.output_bytes <= 16384:
            raise ValueError("invalid procedure executor output bound")

    def execute(self, source, input_data):
        source_bytes, input_bytes = _payload(source, input_data)
        token = Path(self.token_file).read_text().strip()
        if not 32 <= len(token) <= 256 or any(c.isspace() for c in token):
            raise ValueError("procedure execution credential unavailable")
        request = Request(self.url + "/run-procedure",
            json.dumps({"source": source, "input_data": input_data}, ensure_ascii=False,
                       allow_nan=False).encode(),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            method="POST")
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request,
                timeout=self.timeout_seconds) as response:
            raw = response.read(100001)
        if len(raw) > 100000:
            raise ValueError("procedure execution report exceeds bound")
        return _bound_report(json.loads(raw), self.image_id, source_bytes, input_bytes)


def configured_procedure_executor():
    path = os.environ.get("EVA_PROCEDURE_EXECUTION_CLIENT_FILE")
    if not path:
        return None
    data = json.loads(Path(path).read_text())
    if isinstance(data, dict) and "transport" in data:
        if set(data) != {"transport", "image_id", "timeout_seconds", "output_bytes"}:
            raise ValueError("procedure executor configuration fields differ")
        return LocalProcedureExecutionClient(**data)
    required = {"url", "token_file", "image_id", "timeout_seconds"}
    if (not isinstance(data, dict) or not required <= set(data)
            or set(data) - required - {"output_bytes"}):
        raise ValueError("procedure executor configuration fields differ")
    url = urlsplit(data["url"])
    import re
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
            or url.path or url.query or url.fragment
            or not isinstance(data["token_file"], str) or not Path(data["token_file"]).is_absolute()
            or not isinstance(data["image_id"], str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", data["image_id"])
            or type(data["timeout_seconds"]) is not int or not 1 <= data["timeout_seconds"] <= 90):
        raise ValueError("invalid procedure executor configuration")
    return ProcedureExecutionClient(**data)
