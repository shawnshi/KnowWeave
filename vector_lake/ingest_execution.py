"""Owned runner circuit state and bounded, non-content phase measurements."""
from __future__ import annotations

import hashlib
import json
import math
import os
from collections import deque
from pathlib import Path
from statistics import median
import threading
import time

FAILURE_LIMIT = 3
METRIC_WINDOW = 128
PHASES = ("queue_wait", "claim", "model", "finalize", "cycle")
FAILURE_CODES = frozenset({"process_exit", "timeout", "launch_error", "output_invalid", "delivery_error", "host_runtime_error"})


class BackendFailure(str):
    """String-compatible diagnostic; the host keeps a separate safe failure code."""

    def __new__(cls, message: str, code: str):
        result = super().__new__(cls, message)
        result.code = code if code in FAILURE_CODES | {"source_changed", "paused"} else "delivery_error"
        return result


class BackendCircuit:
    """One root consumer owns this file; worker threads serialize through this lock."""

    def __init__(self, path: Path, backend: str, command: str, *, reset: bool = False, clock=time.time):
        self.path = path
        self.clock = clock
        self.backend = backend
        self.key = hashlib.sha256(f"{backend}\0{command}".encode()).hexdigest()
        self.lock = threading.RLock()
        self.samples = {phase: deque(maxlen=METRIC_WINDOW) for phase in PHASES}
        self.counts = dict.fromkeys(PHASES, 0)
        self.invalid_samples = 0
        self.state = self._closed()
        if reset:
            self._save()
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._save()
            return
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Backend circuit state is unreadable; explicit owner reset is required") from exc
        if not self._valid(payload):
            raise RuntimeError("Backend circuit state is invalid; explicit owner reset is required")
        if payload["backend_key"] == self.key:
            self.state = payload

    def _closed(self):
        return {"version": 1, "backend_key": self.key, "status": "closed", "failures": 0,
                "retry_at": 0.0, "last_code": ""}

    @staticmethod
    def _valid(payload):
        if not isinstance(payload, dict) or set(payload) != {"version", "backend_key", "status", "failures", "retry_at", "last_code"}:
            return False
        count, retry = payload["failures"], payload["retry_at"]
        if (isinstance(payload["version"], bool) or payload["version"] != 1 or not isinstance(payload["backend_key"], str)
                or len(payload["backend_key"]) != 64 or any(character not in "0123456789abcdef" for character in payload["backend_key"])
                or isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= FAILURE_LIMIT
                or isinstance(retry, bool) or not isinstance(retry, (int, float)) or not math.isfinite(retry) or retry < 0
                or not isinstance(payload["last_code"], str) or payload["last_code"] not in FAILURE_CODES | {""}):
            return False
        return ((payload["status"] == "closed" and count == 0 and retry == 0 and payload["last_code"] == "")
                or (payload["status"] == "cooldown" and 0 < count < FAILURE_LIMIT and payload["last_code"] in FAILURE_CODES)
                or (payload["status"] == "open" and count == FAILURE_LIMIT and retry == 0 and payload["last_code"] in FAILURE_CODES))

    def _save(self, state=None):
        import time as _time

        payload = self.state if state is None else state
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True))
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(temporary, self.path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                _time.sleep(0.05 * (attempt + 1))

    def _effective_retry_at(self) -> float:
        import time as _time

        now_wall = float(self.clock())
        retry_at = float(self.state["retry_at"])
        if self.clock is _time.time and self.state["status"] == "cooldown":
            mono_until = getattr(self, "_mono_until", None)
            if mono_until is not None:
                return now_wall + (mono_until - _time.monotonic())
            max_backoff = float(5 * (2 ** max(0, FAILURE_LIMIT - 1))) + 1.0
            if retry_at - now_wall > max_backoff:
                return now_wall + max_backoff
        return retry_at

    def ready(self) -> bool:
        with self.lock:
            if self.state["status"] == "open":
                return False
            if self.state["status"] == "closed":
                return True
            return float(self.clock()) >= self._effective_retry_at()

    def failure(self, code: str):
        import time as _time

        with self.lock:
            count = min(FAILURE_LIMIT, self.state["failures"] + 1)
            is_open = count == FAILURE_LIMIT
            backoff = 0.0 if is_open else float(5 * (2 ** (count - 1)))
            next_state = dict(self.state)
            next_state.update(
                failures=count,
                last_code=code if code in FAILURE_CODES else "delivery_error",
                status="open" if is_open else "cooldown",
                retry_at=0.0 if is_open else float(self.clock()) + backoff,
            )
            self._save(next_state)
            self.state = next_state
            if self.clock is _time.time and not is_open:
                self._mono_until = _time.monotonic() + backoff
            else:
                self._mono_until = None

    def success(self):
        with self.lock:
            # An already-in-flight success cannot silently reopen an owner-paused backend.
            if self.state["status"] == "open" or self.state["status"] == "closed":
                return
            next_state = self._closed()
            self._save(next_state)
            self.state = next_state
            self._mono_until = None

    def snapshot(self):
        with self.lock:
            return {"backend": self.backend, "status": self.state["status"], "failures": self.state["failures"],
                    "failure_limit": FAILURE_LIMIT, "retry_at": self.state["retry_at"], "last_code": self.state["last_code"]}

    def delay(self, idle_seconds: float) -> float:
        with self.lock:
            if self.state["status"] in {"open", "closed"}:
                return max(5.0, idle_seconds)
            return max(1.0, min(max(5.0, idle_seconds), self._effective_retry_at() - float(self.clock())))

    def observe(self, phase: str, milliseconds: float):
        with self.lock:
            if phase not in self.samples or not math.isfinite(milliseconds) or milliseconds < 0:
                self.invalid_samples += 1
                return
            self.samples[phase].append(milliseconds)
            self.counts[phase] += 1

    def timings(self):
        with self.lock:
            phases = {}
            for phase, values in self.samples.items():
                ordered = sorted(values)
                phases[phase] = {"count": self.counts[phase], "window_count": len(ordered),
                                 "p50_ms": median(ordered) if ordered else None,
                                 "p95_ms": ordered[max(0, math.ceil(len(ordered) * .95) - 1)] if ordered else None}
            return {"unit": "ms", "window_limit": METRIC_WINDOW, "invalid_samples": self.invalid_samples, "phases": phases}
