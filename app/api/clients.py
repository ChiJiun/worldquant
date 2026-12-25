from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple
import hashlib
import logging
import random
import time

import requests
from requests.auth import HTTPBasicAuth

from app.api.rate_limiter import RateLimiter
from app.config import Settings
from app.correlations import parse_correlation_payload
from app.models import AlphaCandidate, CorrelationResult, SimulationHandle, SimulationMetrics, utc_now_iso

MAX_RETRY_AFTER_SECONDS = 60.0
# 429 THROTTLED handling for correlation endpoints. A throttled call is retried after BRAIN's
# Retry-After (capped at THROTTLE_MAX_DELAY_SECONDS) or, without a usable header, after an
# exponential backoff starting at THROTTLE_BACKOFF_BASE_SECONDS. The call gives up with
# ThrottledError once THROTTLE_MAX_RETRIES retries are spent or the next wait would push the total
# throttle wait past THROTTLE_MAX_TOTAL_WAIT_SECONDS. Throttled responses do not use up
# WQ_MAX_POLL_ATTEMPTS, which only counts "still computing" polls.
THROTTLE_STATUS_CODE = 429
THROTTLE_MAX_RETRIES = 8
THROTTLE_BACKOFF_BASE_SECONDS = 10.0
THROTTLE_MAX_DELAY_SECONDS = 300.0
THROTTLE_MAX_TOTAL_WAIT_SECONDS = 900.0

LOGGER = logging.getLogger(__name__)


class ThrottledError(RuntimeError):
    """BRAIN kept answering 429 after the bounded throttle retries."""


class SimulationRejected(RuntimeError):
    """BRAIN refused this simulation itself: a submit answered with one of ``REJECTED_SUBMIT_STATUSES``,
    or a poll that ended in a failed status (ERROR / FAIL). The cause is the expression or its
    settings, not the connection or the account, so retrying the same simulation does not help."""


# Submit statuses that mean "this request is invalid" (bad expression, unknown field, bad settings).
# 401/403 (session), 429 (throttled) and 5xx (BRAIN side) are not the simulation's fault.
REJECTED_SUBMIT_STATUSES = {400, 422}


class BrainClient(ABC):
    @abstractmethod
    def login(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def simulate(self, candidate: AlphaCandidate) -> SimulationHandle:
        raise NotImplementedError

    @abstractmethod
    def poll(self, simulation_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def fetch_result(self, result_id: str) -> SimulationMetrics:
        raise NotImplementedError

    @abstractmethod
    def fetch_self_correlation(self, alpha_id: str) -> CorrelationResult:
        raise NotImplementedError

    @abstractmethod
    def fetch_prod_correlation(self, alpha_id: str) -> CorrelationResult:
        raise NotImplementedError


class RequestsBrainClient(BrainClient):
    def __init__(self, settings: Settings, rate_limiter: RateLimiter) -> None:
        self.settings = settings
        self.rate_limiter = rate_limiter
        self.session = requests.Session()
        self.logged_in = False
        self.last_login_mode: Optional[str] = None

    def login(self) -> None:
        login_url = self.settings.api_base_url + self.settings.api_login_path
        errors: List[str] = []
        for mode in self._auth_attempts():
            try:
                response = self._login_request(login_url, mode)
                if response.status_code >= 400:
                    errors.append(f"{mode}: {response.status_code} {response.text[:500]}")
                    continue
                self.logged_in = True
                self.last_login_mode = mode
                LOGGER.info("WorldQuant login succeeded using %s auth", mode)
                return
            except requests.RequestException as exc:
                errors.append(f"{mode}: {exc}")
        raise RuntimeError("Login failed across auth modes: " + " | ".join(errors))

    def simulate(self, candidate: AlphaCandidate) -> SimulationHandle:
        if not self.logged_in:
            self.login()
        payload = self._build_simulation_payload(candidate)
        response = self._post(self.settings.api_simulate_path, payload)
        if response.status_code in {401, 403}:
            self.logged_in = False
            self.login()
            response = self._post(self.settings.api_simulate_path, payload)
        if response.status_code in REJECTED_SUBMIT_STATUSES:
            raise SimulationRejected(f"Simulation submit failed: status={response.status_code} body={response.text[:1000]}")
        if response.status_code >= 400:
            raise RuntimeError(f"Simulation submit failed: status={response.status_code} body={response.text[:1000]}")
        data = self._safe_json(response)
        simulation_id = str(data.get("id") or data.get("simulation_id") or self._location_to_id(response.headers.get("Location", "")))
        if not simulation_id or simulation_id == "None":
            raise RuntimeError(f"Simulation submit did not return an id. status={response.status_code} body={response.text[:500]}")
        return SimulationHandle(
            simulation_id=simulation_id,
            submitted_at=utc_now_iso(),
            metadata={"response_json": data, "login_mode": self.last_login_mode},
        )

    def poll(self, simulation_id: str) -> Dict[str, Any]:
        if not self.logged_in:
            self.login()
        path = self.settings.api_status_path.format(simulation_id=simulation_id)
        response = self._get(path)
        if response.status_code in {401, 403}:
            self.logged_in = False
            self.login()
            response = self._get(path)
        if response.status_code >= 400:
            raise RuntimeError(f"Simulation poll failed: status={response.status_code} body={response.text[:1000]}")
        return self._safe_json(response)

    def fetch_result(self, result_id: str) -> SimulationMetrics:
        if not self.logged_in:
            self.login()
        alpha_response = self._get(f"/alphas/{result_id}")
        if alpha_response.status_code == 200:
            return self._metrics_from_alpha(result_id, self._safe_json(alpha_response))
        path = self.settings.api_result_path.format(simulation_id=result_id)
        response = self._get(path)
        if response.status_code >= 400:
            raise RuntimeError(f"Simulation result fetch failed: status={response.status_code} body={response.text[:1000]}")
        data = self._safe_json(response)
        return self._metrics_from_flat(result_id, data)

    def fetch_self_correlation(self, alpha_id: str) -> CorrelationResult:
        return self._fetch_correlation(alpha_id, "self", self.settings.api_self_corr_path)

    def fetch_prod_correlation(self, alpha_id: str) -> CorrelationResult:
        return self._fetch_correlation(alpha_id, "prod", self.settings.api_prod_corr_path)

    def _fetch_correlation(self, alpha_id: str, kind: str, path_template: str) -> CorrelationResult:
        """GET a correlation endpoint, honouring BRAIN's Retry-After while the platform computes it.

        A 429 response is retried with a bounded backoff (see ``THROTTLE_*``) and raises
        ``ThrottledError`` when the budget runs out; any other status >= 400 raises ``RuntimeError``.
        """
        if not self.logged_in:
            self.login()
        path = path_template.format(alpha_id=alpha_id)
        last_status: Optional[int] = None
        polls = 0
        throttle_retries = 0
        throttle_waited = 0.0
        while polls < self.settings.max_poll_attempts:
            response = self._get(path)
            if response.status_code in {401, 403}:
                self.logged_in = False
                self.login()
                response = self._get(path)
            last_status = response.status_code
            if response.status_code == THROTTLE_STATUS_CODE:
                delay = self._throttle_delay(self._header(response, "Retry-After"), throttle_retries)
                if throttle_retries >= THROTTLE_MAX_RETRIES or throttle_waited + delay > THROTTLE_MAX_TOTAL_WAIT_SECONDS:
                    raise ThrottledError(
                        f"{kind} correlation fetch for {alpha_id} still throttled after {throttle_retries} retries "
                        f"({throttle_waited:.0f}s waited): status={response.status_code} body={response.text[:1000]}"
                    )
                throttle_retries += 1
                throttle_waited += delay
                LOGGER.warning(
                    "%s correlation for %s throttled (429); retry %d/%d in %.0fs",
                    kind,
                    alpha_id,
                    throttle_retries,
                    THROTTLE_MAX_RETRIES,
                    delay,
                )
                time.sleep(delay)
                continue
            if response.status_code >= 400:
                raise RuntimeError(
                    f"{kind} correlation fetch failed for {alpha_id}: status={response.status_code} body={response.text[:1000]}"
                )
            polls += 1
            data = self._safe_json(response)
            retry_after = self._header(response, "Retry-After")
            if retry_after is not None and not self._has_correlation_payload(data):
                time.sleep(self._retry_delay(retry_after))
                continue
            return parse_correlation_payload(alpha_id, kind, data)
        raise TimeoutError(
            f"{kind} correlation for {alpha_id} was still computing after {self.settings.max_poll_attempts} polls (last status={last_status})"
        )

    @staticmethod
    def _throttle_delay(retry_after: Optional[str], retries_so_far: int) -> float:
        """Seconds to wait after a 429.

        A numeric ``Retry-After`` above zero is honoured, clamped to ``[1, THROTTLE_MAX_DELAY_SECONDS]``.
        A missing, unparsable (for example HTTP-date) or non-positive header falls back to
        ``THROTTLE_BACKOFF_BASE_SECONDS * 2 ** retries_so_far``, with the same cap.
        """
        delay: Optional[float] = None
        if retry_after is not None:
            try:
                delay = float(retry_after)
            except (TypeError, ValueError):
                delay = None
            if delay is not None and not delay > 0:
                delay = None
        if delay is None:
            delay = THROTTLE_BACKOFF_BASE_SECONDS * (2 ** retries_so_far)
        return min(max(delay, 1.0), THROTTLE_MAX_DELAY_SECONDS)

    def _retry_delay(self, retry_after: str) -> float:
        """Seconds to wait before polling a correlation endpoint again.

        BRAIN's ``Retry-After`` is honoured up to ``MAX_RETRY_AFTER_SECONDS`` and never below the floor:
        the configured poll interval, or one second when no interval is configured, so the loop cannot
        spin. The floor wins over the cap, so a poll interval above the cap is still respected. An
        unparsable or non-positive header falls back to the floor.
        """
        floor = self.settings.poll_interval_seconds if self.settings.poll_interval_seconds > 0 else 1.0
        try:
            delay = float(retry_after)
        except (TypeError, ValueError):
            return floor
        if delay <= 0:
            return floor
        return max(min(delay, MAX_RETRY_AFTER_SECONDS), floor)

    @staticmethod
    def _has_correlation_payload(data: Dict[str, Any]) -> bool:
        return bool(data.get("records")) or data.get("max") is not None or data.get("min") is not None

    @staticmethod
    def _header(response: requests.Response, name: str) -> Optional[str]:
        headers = getattr(response, "headers", None)
        try:
            value = headers.get(name) if headers is not None else None
        except AttributeError:
            return None
        return str(value) if isinstance(value, (str, int, float)) else None

    def _auth_attempts(self) -> List[str]:
        mode = self.settings.auth_mode.lower()
        if mode == "auto":
            return ["basic", "json", "form"]
        if mode not in {"basic", "json", "form"}:
            raise ValueError(f"Unknown auth mode: {self.settings.auth_mode}")
        return [mode]

    def _login_request(self, login_url: str, mode: str) -> requests.Response:
        self.rate_limiter.wait()
        timeout = self.settings.request_timeout_seconds
        if mode == "basic":
            return self.session.post(login_url, auth=HTTPBasicAuth(self.settings.username, self.settings.password), timeout=timeout)
        if mode == "json":
            return self.session.post(login_url, json={"username": self.settings.username, "password": self.settings.password}, timeout=timeout)
        return self.session.post(login_url, data={"username": self.settings.username, "password": self.settings.password}, timeout=timeout)

    def _post(self, path: str, payload: Dict[str, Any]) -> requests.Response:
        self.rate_limiter.wait()
        return self.session.post(self.settings.api_base_url + path, json=payload, timeout=self.settings.request_timeout_seconds)

    def _get(self, path: str) -> requests.Response:
        self.rate_limiter.wait()
        return self.session.get(self.settings.api_base_url + path, timeout=self.settings.request_timeout_seconds)

    def _build_simulation_payload(self, candidate: AlphaCandidate) -> Dict[str, Any]:
        settings_payload = self.settings.simulation_settings_payload()
        settings_payload.update(_candidate_settings_override(candidate.metadata))
        return {
            "type": self.settings.simulation_type,
            "settings": settings_payload,
            "regular": candidate.expression,
        }

    @staticmethod
    def _safe_json(response: requests.Response) -> Dict[str, Any]:
        try:
            data = response.json() if response.content else {}
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {"data": data}

    @staticmethod
    def _location_to_id(location: str) -> str:
        return location.rstrip("/").split("/")[-1] if location else ""

    @staticmethod
    def _float_or_none(value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _metrics_from_alpha(self, result_id: str, data: Dict[str, Any]) -> SimulationMetrics:
        metrics = data.get("is") or data.get("train") or data.get("test") or data
        checks = data.get("checks") or metrics.get("checks") or []
        failed_checks = [
            check for check in checks
            if isinstance(check, dict) and str(check.get("result", "")).upper() == "FAIL"
        ]
        return SimulationMetrics(
            alpha_id=str(data.get("id") or result_id),
            status=str(data.get("stage") or data.get("status") or ""),
            sharpe=self._float_or_none(metrics.get("sharpe")),
            fitness=self._float_or_none(metrics.get("fitness")),
            returns=self._float_or_none(metrics.get("returns")),
            drawdown=self._float_or_none(metrics.get("drawdown")),
            turnover=self._float_or_none(metrics.get("turnover")),
            margin=self._float_or_none(metrics.get("margin")),
            checks_failed=len(failed_checks),
            raw=data,
        )

    def _metrics_from_flat(self, result_id: str, data: Dict[str, Any]) -> SimulationMetrics:
        return SimulationMetrics(
            alpha_id=str(data.get("alpha_id") or data.get("id") or result_id),
            status=str(data.get("status") or ""),
            sharpe=self._float_or_none(data.get("sharpe")),
            fitness=self._float_or_none(data.get("fitness")),
            returns=self._float_or_none(data.get("returns")),
            drawdown=self._float_or_none(data.get("drawdown")),
            turnover=self._float_or_none(data.get("turnover")),
            margin=self._float_or_none(data.get("margin")),
            checks_failed=self._float_or_none(data.get("checks_failed")),
            raw=data,
        )


class MockBrainClient(BrainClient):
    def __init__(self, rate_limiter: Optional[RateLimiter] = None) -> None:
        self.rate_limiter = rate_limiter or RateLimiter(0.0)
        self.random = random.Random(23)
        self.results: Dict[str, SimulationMetrics] = {}
        self.correlation_payloads: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.last_login_mode = "mock"

    def login(self) -> None:
        return None

    def simulate(self, candidate: AlphaCandidate) -> SimulationHandle:
        self.rate_limiter.wait()
        simulation_id = hashlib.md5(candidate.expression.encode("utf-8")).hexdigest()[:12]
        base = sum(ord(char) for char in candidate.expression) % 100
        self.results[simulation_id] = SimulationMetrics(
            alpha_id=f"mock-{simulation_id}",
            status="COMPLETE",
            sharpe=round(0.7 + (base % 9) * 0.12, 4),
            fitness=round(0.5 + (base % 11) * 0.1, 4),
            returns=round(0.02 + (base % 8) * 0.01, 4),
            drawdown=round(0.01 + (base % 5) * 0.015, 4),
            turnover=round(0.1 + (base % 6) * 0.03, 4),
            margin=round(0.03 + (base % 7) * 0.01, 4),
            checks_failed=0,
            raw={"mode": "mock"},
        )
        if _candidate_settings_override(candidate.metadata).get("testPeriod"):
            metrics = self.results[simulation_id]
            metrics.raw["test"] = {"startDate": "mock", "sharpe": metrics.sharpe, "fitness": metrics.fitness, "turnover": metrics.turnover}
        return SimulationHandle(simulation_id=simulation_id, submitted_at=utc_now_iso(), metadata={"mode": "mock"})

    def poll(self, simulation_id: str) -> Dict[str, Any]:
        self.rate_limiter.wait()
        return {"status": "complete", "alpha": simulation_id, "simulation_id": simulation_id}

    def fetch_result(self, result_id: str) -> SimulationMetrics:
        self.rate_limiter.wait()
        return self.results[result_id]

    def fetch_self_correlation(self, alpha_id: str) -> CorrelationResult:
        return self._mock_correlation(alpha_id, "self")

    def fetch_prod_correlation(self, alpha_id: str) -> CorrelationResult:
        return self._mock_correlation(alpha_id, "prod")

    def _mock_correlation(self, alpha_id: str, kind: str) -> CorrelationResult:
        """Return a preset payload when a test registered one, otherwise an empty result with no value.

        The default deliberately has no ``max``/``min``: a cached ``0.0`` would look like a real platform
        number and switch off the structural submitted-alpha gate, whereas ``None`` is treated as
        "not covered" by selection.
        """
        self.rate_limiter.wait()
        payload = self.correlation_payloads.get((alpha_id, kind), {"records": [], "mode": "mock"})
        return parse_correlation_payload(alpha_id, kind, payload)


def build_client(settings: Settings, rate_limiter: RateLimiter) -> BrainClient:
    mode = settings.client_mode.lower()
    if mode == "mock" or settings.dry_run:
        return MockBrainClient(rate_limiter)
    if mode == "requests":
        return RequestsBrainClient(settings, rate_limiter)
    raise ValueError(f"Unknown client mode: {settings.client_mode}. Use requests or mock.")


def _candidate_settings_override(metadata: Dict[str, Any]) -> Dict[str, Any]:
    raw = metadata.get("simulation_settings") or metadata.get("settings") or {}
    if not isinstance(raw, dict):
        return {}
    aliases = {
        "instrument_type": "instrumentType",
        "instrumentType": "instrumentType",
        "region": "region",
        "universe": "universe",
        "language": "language",
        "decay": "decay",
        "delay": "delay",
        "truncation": "truncation",
        "neutralization": "neutralization",
        "pasteurization": "pasteurization",
        "lookback": "lookback",
        "max_trade": "maxTrade",
        "maxTrade": "maxTrade",
        "max_position": "maxPosition",
        "maxPosition": "maxPosition",
        "test_period": "testPeriod",
        "testPeriod": "testPeriod",
    }
    return {
        aliases[key]: value
        for key, value in raw.items()
        if key in aliases and value is not None
    }
