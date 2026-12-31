"""
Locust load profile for the BaselithCore API.

Drives the public request paths — health probes, chat, and feedback — at
configurable concurrency so you can measure latency and throughput against a
running instance (local, staging, or a load environment). It is **not** part of
the unit suite; run it explicitly against a deployed target:

    pip install -e ".[load]"
    BASELITH_API_KEY=sk-... \\
      locust -f tests/load/locustfile.py --host http://localhost:8000

    # Headless smoke (50 users, 30s):
    BASELITH_API_KEY=sk-... locust -f tests/load/locustfile.py \\
      --host http://localhost:8000 --headless -u 50 -r 10 -t 30s

Set ``BASELITH_API_KEY`` for authenticated paths; without it only the public
health probe is exercised meaningfully. Set ``BASELITH_PERF_SKIP_CHAT=true``
where no LLM provider is reachable, so chat failures do not swamp the run.

Chat needs a model. The scheduled smoke run gives it a deterministic one - the
stub in ``benchmarks/fake_llm.py`` behind ``python -m benchmarks.serve`` - so
the numbers are the framework's, not a provider's. Locally (``benchmarks.serve``
also needs the ``qdrant`` extra, and ``RATE_LIMIT_USER_PER_MINUTE`` raised: every
simulated user shares one API key)::

    python -m benchmarks.fake_llm --port 8099 &
    LLM_PROVIDER=openai LLM_API_KEY=x LLM_API_BASE=http://127.0.0.1:8099/v1 \
      python -m benchmarks.serve &

The streaming task records **time to first token** as its own Locust request,
``TTFT POST /chat/stream`` (type ``TTFT``): the ``POST /chat/stream`` row is the
whole stream, the TTFT row is what a user waits before the first word.
"""

from __future__ import annotations

import os
import time
import uuid

import requests
from locust import HttpUser, between, events, task

_API_KEY = os.getenv("BASELITH_API_KEY", "")
_API_PREFIX = os.getenv("BASELITH_API_PREFIX", "/v1")
# `/chat` needs a reachable LLM provider. Where there is none — the scheduled CI
# smoke run has no model server — every chat request fails, which drowns the
# signal from the paths that *can* succeed and makes a failure budget
# meaningless. Set BASELITH_PERF_SKIP_CHAT=true there.
_SKIP_CHAT = os.getenv("BASELITH_PERF_SKIP_CHAT", "").strip().lower() in {
    "1",
    "true",
    "yes",
}

# A turn whose retrieval failed is still a 200: the API answers with this text.
# Counted as a success, a run in which no chat ever reached the model looks fast.
_ERROR_ANSWER = "An error occurred"


class BaselithUser(HttpUser):
    """A synthetic API client mixing health, chat, and feedback traffic."""

    # Think-time between tasks so the profile resembles real usage.
    wait_time = between(0.5, 2.5)

    def on_start(self) -> None:
        self._headers = {"Content-Type": "application/json"}
        if _API_KEY:
            self._headers["X-API-Key"] = _API_KEY
        self._conversation_id = str(uuid.uuid4())

    @task(5)
    def health(self) -> None:
        # Liveness probe is unauthenticated and unversioned.
        self.client.get("/health", name="GET /health")

    @task(10)
    def chat(self) -> None:
        if _SKIP_CHAT:
            return
        with self.client.post(
            f"{_API_PREFIX}/chat",
            json={
                # Unique, so it misses the answer caches and costs a model call.
                "query": f"What is BaselithCore? ({uuid.uuid4().hex[:8]})",
                "conversation_id": self._conversation_id,
            },
            headers=self._headers,
            catch_response=True,
            name="POST /chat",
        ) as response:
            # Any other status keeps Locust's own verdict.
            if response.status_code == 200 and _ERROR_ANSWER in response.text:
                response.failure("the answer is an error message")

    @task(5)
    def chat_stream(self) -> None:
        """One streamed chat turn; reports the whole stream and its TTFT."""
        if _SKIP_CHAT:
            return
        started = time.perf_counter()
        ttft_ms: float | None = None
        finished = False
        failed_answer = False
        with self.client.post(
            f"{_API_PREFIX}/chat/stream",
            json={
                "query": f"Stream an answer about BaselithCore ({uuid.uuid4().hex[:8]})",
                "conversation_id": self._conversation_id,
            },
            headers={**self._headers, "Accept": "text/event-stream"},
            stream=True,
            catch_response=True,
            name="POST /chat/stream",
        ) as response:
            try:
                for raw in response.iter_lines():
                    line = raw.decode("utf-8", "replace") if raw else ""
                    failed_answer = failed_answer or _ERROR_ANSWER in line
                    if "[DONE]" in line:
                        finished = True
                    elif ttft_ms is None and line.startswith("data:"):
                        ttft_ms = (time.perf_counter() - started) * 1000
            except requests.RequestException as exc:
                response.failure(exc)
                return
            # Locust stops the clock when the headers arrive; a stream is over
            # when its last frame is, so the row must say that.
            response.request_meta["response_time"] = (
                time.perf_counter() - started
            ) * 1000
            if failed_answer:
                response.failure("the answer is an error message")
                return
            if response.status_code == 200 and ttft_ms is not None and finished:
                response.success()
            else:
                response.failure("stream ended without a data frame and [DONE]")
                return
        events.request.fire(
            request_type="TTFT",
            name="TTFT POST /chat/stream",
            response_time=ttft_ms,
            response_length=0,
            response=None,
            context={},
            exception=None,
        )

    @task(2)
    def feedback(self) -> None:
        self.client.post(
            f"{_API_PREFIX}/feedback",
            json={
                "query": "What is BaselithCore?",
                "answer": "An orchestration engine for agentic AI.",
                "feedback": "positive",
                "conversation_id": self._conversation_id,
            },
            headers=self._headers,
            name="POST /feedback",
        )
