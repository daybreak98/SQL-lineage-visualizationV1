"""Opt-in, single-local-user fact snapshots. No ASTs, reviews or disk writes.

SUBFIELD_FACT_CACHE=1 enables this for the existing 30-second local guard.
Unset/0 bypasses and clears the ordinary facts store. Automatic A03 writes
have a separate bounded snapshot store; explicit 0 also clears that store.
This is not a multi-user cache. Payload bounds are not a process RSS bound.
"""
from collections import OrderedDict
import json
import os
from threading import Lock
from time import monotonic

from fastapi import Request
from fastapi.routing import APIRoute
import sqlglot

from app.middleware.local_delivery import LocalDeliveryGuardMiddleware, SQL_TIMEOUT_SECONDS, is_loopback_client


class FactSnapshots:
    def __init__(self, *, max_entries=2, max_bytes=256 * 1024,
                 max_entry_bytes=128 * 1024, ttl=30, clock=monotonic):
        self.entries = OrderedDict()
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self.max_entry_bytes, self.ttl, self.clock = max_entry_bytes, ttl, clock
        self.lock = Lock()
        self.generation = 0

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.generation += 1

    def _expire(self):
        now = self.clock()
        for key, (expires, _) in list(self.entries.items()):
            if expires <= now:
                del self.entries[key]

    def get(self, key):
        with self.lock:
            self._expire()
            entry = self.entries.get(key)
            return entry[1] if entry else None

    def put(self, key, value, generation):
        # Key contains the process-local analyzer identity, parser version and
        # exact descriptor bytes. Count the variable key text as retained data.
        size = len(key[1].encode("utf-8")) + len(key[2]) + len(value)
        if size > self.max_entry_bytes or size > self.max_bytes:
            return
        with self.lock:
            if generation != self.generation:
                return
            self._expire()
            self.entries.pop(key, None)
            self.entries[key] = (self.clock() + self.ttl, value)
            while (len(self.entries) > self.max_entries or
                   sum(len(k[1].encode("utf-8")) + len(k[2]) + len(v[1])
                       for k, v in self.entries.items()) > self.max_bytes):
                self.entries.popitem(last=False)


snapshots = FactSnapshots()
etl_snapshots = FactSnapshots()
ETL_SNAPSHOT_VERSION = "etl-write-scope-static-v1"
MAX_DESCRIPTOR_BYTES = 16 * 1024
MAX_FILL_SECONDS = 0.25


def enabled(request):
    if os.environ.get("SUBFIELD_FACT_CACHE") != "1":
        snapshots.clear()
        return False
    return _trusted_local(request)


def etl_enabled(request):
    # Preserve an explicit cache disable. A default A03 request has a
    # separate bounded cache without enabling ordinary fact caching.
    if (os.environ.get("SUBFIELD_FACT_CACHE") not in (None, "1")
            or getattr(request.app.state, "etl_write_scope_enabled", False) is not True):
        etl_snapshots.clear()
        return False
    return _trusted_local(request)


def _trusted_local(request):
    # There is no authenticated user/tenant model in the current workbench.
    # Never enable this cache for authenticated requests or a changed guard.
    guards = [m for m in request.app.user_middleware if m.cls is LocalDeliveryGuardMiddleware]
    return (is_loopback_client(request.client.host if request.client else None)
            and not any(h in request.headers for h in ("authorization", "cookie", "x-api-key"))
            and "user" not in request.scope and "session" not in request.scope
            and SQL_TIMEOUT_SECONDS == 30.0 and len(guards) == 1
            and guards[0].kwargs.get("sql_timeout_seconds", SQL_TIMEOUT_SECONDS) == 30.0)


class FactCacheRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def route(request: Request):
            started = monotonic()
            states = []
            for attr, store, policy in (
                ("subfield_fact_cache", snapshots, enabled),
                ("subfield_etl_fact_cache", etl_snapshots, etl_enabled),
            ):
                try:
                    if policy(request):
                        state = {"pending": None, "generation": store.generation}
                        setattr(request.state, attr, state)
                        states.append((attr, store, policy, state))
                except Exception:
                    pass  # Optional cache must not change the API error contract.
            try:
                response = await original(request)
                # The sync worker only proposes bytes. Cancelled and slow
                # paths cannot populate either independent cache.
                if response.status_code == 200 and monotonic() - started <= MAX_FILL_SECONDS:
                    for _, store, policy, state in states:
                        try:
                            if state["pending"] and policy(request):
                                key, value = state["pending"]
                                store.put(key, value, state["generation"])
                        except Exception:
                            pass
                return response
            finally:
                for attr, _, _, state in states:
                    state["pending"] = None
                    setattr(request.state, attr, None)

        return route


def _state(request, etl):
    return getattr(request.state, "subfield_etl_fact_cache" if etl else "subfield_fact_cache", None)


def fact_key(request, sql, dialect, schemas, analyzer, *, etl=False):
    if request is None or not _state(request, etl):
        return None
    try:
        # No sorting/folding/SQL normalization; JSON lists and dict order stay.
        version = ETL_SNAPSHOT_VERSION if etl else "facts-v2:two-step-v1"
        raw = json.dumps([version, sql, dialect, schemas], ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
        return (analyzer, sqlglot.__version__, raw) if len(raw) <= MAX_DESCRIPTOR_BYTES else None
    except Exception:
        return None


def read_facts(key, *, etl=False):
    try:
        store = etl_snapshots if etl else snapshots
        raw = store.get(key) if key is not None else None
        return json.loads(raw) if raw is not None else None
    except Exception:
        return None


def propose_facts(request, key, result, *, etl=False):
    if key is None:
        return
    try:
        state = _state(request, etl)
        store = etl_snapshots if etl else snapshots
        if ("etl_write_scope" in result) != etl:
            return
        coverage = result.get("coverage", {})
        # Semantic unknowns are static evidence too; keep them exactly. Only
        # failed/partial parsing is excluded, never upgrade review conclusions.
        if (state is None or "review" in result or coverage.get("parsed") is not True
                or coverage.get("partial")):
            return
        raw = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(raw) + len(key[2]) + len(key[1].encode("utf-8")) <= store.max_entry_bytes:
            state["pending"] = (key, raw)
    except Exception:
        pass
