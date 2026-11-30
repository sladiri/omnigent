"""Omnigent REST calls the controller needs; attempt state lives in worker session labels."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from omnigent.cli_auth import load_token, refresh_stored_token

TOKEN_MIN_REMAINING_S = 120.0


class SessionError(RuntimeError):
    """An Omnigent API call failed."""


@dataclass(frozen=True)
class Attempt:
    """One worker session of a run, as recorded in its labels."""

    session_id: str
    title: str
    status: str
    runner_online: bool
    labels: dict[str, str]

    @property
    def task_key(self) -> str:
        return self.labels.get("orch.key", "")

    @property
    def number(self) -> int:
        return int(self.labels.get("orch.attempt", "0"))

    @property
    def state(self) -> str:
        return self.labels.get("orch.state", "")


def message_id(*parts: object) -> str:
    """Deterministic ``stable_id``: a retried send after a lost response is not a new message."""
    return uuid.uuid5(uuid.NAMESPACE_URL, "omnigent-orch:" + ":".join(map(str, parts))).hex


class SessionApi(Protocol):
    """The session operations the controller uses; tests substitute a scripted fake."""

    def agent_id(self, name: str) -> str: ...

    def create(
        self,
        *,
        agent_id: str,
        host_id: str,
        workspace: str,
        title: str,
        labels: dict[str, str],
        managed: bool = False,
    ) -> str: ...

    def send(self, session_id: str, text: str, stable_id: str) -> int: ...

    def get(self, session_id: str) -> dict: ...

    def turn_finished(self, session_id: str) -> bool: ...

    def labels(self, session_id: str) -> dict[str, str]: ...

    def set_labels(self, session_id: str, labels: dict[str, str]) -> None: ...

    def fence(self, session_id: str, *, timeout: float = 60.0) -> bool: ...

    def run_attempts(self, run_id: str) -> list[Attempt]: ...


class OmnigentSessions:
    """Thin client over the session API, authenticated with the stored CLI grant.

    :param server: Server URL, e.g. ``"http://127.0.0.1:8799"``.
    """

    def __init__(self, server: str, *, http: httpx.Client | None = None) -> None:
        self.server = server
        self._http = http or httpx.Client(base_url=server, timeout=60)

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        token = load_token(
            self.server, min_remaining_seconds=TOKEN_MIN_REMAINING_S
        ) or refresh_stored_token(self.server)
        if not token:
            raise SessionError(f"no stored login for {self.server}")
        response = self._http.request(
            method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs
        )
        if response.status_code >= 500:
            raise SessionError(f"{method} {path}: HTTP {response.status_code}")
        return response

    def agent_id(self, name: str) -> str:
        agents = self._request("GET", "/v1/agents").json().get("data", [])
        for agent in agents:
            if agent.get("name") == name:
                return agent["id"]
        raise SessionError(f"no agent named {name}")

    def create(
        self,
        *,
        agent_id: str,
        host_id: str,
        workspace: str,
        title: str,
        labels: dict[str, str],
        managed: bool = False,
    ) -> str:
        """Create a worker session on an existing host, or in a new managed sandbox VM."""
        body: dict = {
            "agent_id": agent_id,
            "workspace": workspace,
            "title": title,
            "labels": labels,
        }
        body.update(
            {"host_type": "managed"} if managed else {"host_type": "external", "host_id": host_id}
        )
        response = self._request("POST", "/v1/sessions", json=body)
        if response.status_code != 201:
            raise SessionError(
                f"create {title}: HTTP {response.status_code} {response.text[:300]}"
            )
        return response.json()["id"]

    def send(self, session_id: str, text: str, stable_id: str) -> int:
        """Queue a user message; returns the HTTP status (409 means the session is fenced)."""
        event = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
                "stable_id": stable_id,
            },
        }
        return self._request("POST", f"/v1/sessions/{session_id}/events", json=event).status_code

    def get(self, session_id: str) -> dict:
        return self._request("GET", f"/v1/sessions/{session_id}").json()

    def turn_finished(self, session_id: str) -> bool:
        """Whether the newest item ends a turn (an assistant reply or an error)."""
        items = (
            self._request(
                "GET", f"/v1/sessions/{session_id}/items", params={"limit": 5, "order": "desc"}
            )
            .json()
            .get("data", [])
        )
        for item in items:
            if item.get("type") == "error" or (
                item.get("type") == "message" and item.get("role") == "assistant"
            ):
                return True
            if item.get("type") == "message" and item.get("role") == "user":
                return False
        return False

    def labels(self, session_id: str) -> dict[str, str]:
        return self._request("GET", f"/v1/sessions/{session_id}/labels").json().get("labels", {})

    def set_labels(self, session_id: str, labels: dict[str, str]) -> None:
        """Merge labels into the session (keys not given stay unchanged)."""
        response = self._request("PATCH", f"/v1/sessions/{session_id}", json={"labels": labels})
        if response.status_code != 200:
            raise SessionError(f"label update {session_id}: HTTP {response.status_code}")

    def fence(self, session_id: str, *, timeout: float = 60.0) -> bool:
        """Refuse new input, stop the runner and wait until it is offline; ``True`` once fenced."""
        self.set_labels(session_id, {"omnigent.closed": "true"})
        self._request("POST", f"/v1/sessions/{session_id}/events", json={"type": "stop_session"})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.get(session_id).get("runner_online"):
                return True
            time.sleep(2)
        return False

    def run_attempts(self, run_id: str) -> list[Attempt]:
        """Every worker session of the run: found by title, confirmed by its ``orch.run`` label."""
        params = {
            "search_query": f"orch:{run_id}:",
            "search_scope": "title",
            "include_archived": "true",
            "limit": 500,
            "visibility": "mine",  # only this user's sessions can be attempts of the run
            "kind": "any",
        }
        found = self._request("GET", "/v1/sessions", params=params).json().get("data", [])
        attempts = []
        for session in found:
            if not str(session.get("title", "")).startswith(f"orch:{run_id}:"):
                continue
            labels = self.labels(session["id"])
            if labels.get("orch.run") == run_id:
                attempts.append(
                    Attempt(
                        session["id"],
                        session["title"],
                        session.get("status", ""),
                        bool(session.get("runner_online")),
                        labels,
                    )
                )
        return attempts
