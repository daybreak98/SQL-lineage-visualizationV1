"""Optional API provenance for already-rendered SQL; no rendering or fallback parse."""
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from types import MappingProxyType

from app.services.rendered_handoff import RejectedRender, RenderVerifier, TrustPin

_HEX = re.compile(r"[0-9a-f]{64}")
_PARAM = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_REQUEST_KEYS = {"receipt_id", "original_sql", "parameters", "mappings"}
_REGISTRY_FIELDS = {"provider", "task_id", "original_sha256", "rendered_sha256", "parameter", "value", "map_sha256"}
_MAX_REGISTRY_BYTES = 128 * 1024
_MAX_APPROVALS = 128
_MAX_ANCHORS = 16


def _short(value):
    return type(value) is str and 1 <= len(value) <= 128 and value.isprintable()


@lru_cache(maxsize=2)
def load_approved(path, expected_sha256):
    """Only server-selected, local, capped, pinned receipts; default unavailable."""
    if (not path or not expected_sha256 or not _HEX.fullmatch(expected_sha256)
            or not Path(path).is_absolute() or path.startswith(("\\", "//"))):
        return None
    try:
        file = Path(path)
        if not file.is_file():
            return None
        with file.open("rb") as f:
            data = f.read(_MAX_REGISTRY_BYTES + 1)
        if len(data) > _MAX_REGISTRY_BYTES or sha256(data).hexdigest() != expected_sha256:
            return None
        rows = json.loads(data)
        if type(rows) is not dict or not 0 < len(rows) <= _MAX_APPROVALS:
            return None
        pins = {}
        for key, row in rows.items():
            if (not _short(key) or type(row) is not dict or set(row) != _REGISTRY_FIELDS
                    or not _short(row["provider"]) or not _short(row["task_id"]) or type(row["parameter"]) is not str
                    or not _PARAM.fullmatch(row["parameter"]) or type(row["value"]) is not bool
                    or any(type(row[k]) is not str or not _HEX.fullmatch(row[k])
                           for k in ("original_sha256", "rendered_sha256", "map_sha256"))):
                return None
            pins[key] = TrustPin(**row)
        return MappingProxyType(pins)
    except (OSError, ValueError, RecursionError):
        return None


def _reject(reason):
    return {"version": 1, "status": "REJECTED", "reason": reason}


def _locate(verified, site):
    if not isinstance(site, dict):
        return None
    start, end = site.get("start"), site.get("end")
    original = verified.original_span(start, end)
    if original is None:
        return None
    return {"rendered": {"start": start, "end": end}, "original": original}


def template_render_receipt(context, rendered_sql, dialect, facts, *, trusted_task_id):
    """Provenance only. Ordinary facts and review already belong to rendered_sql."""
    if dialect != "spark":
        return _reject("UNSUPPORTED_DIALECT")
    if (type(context) is not dict or len(context) != len(_REQUEST_KEYS)
            or set(context) != _REQUEST_KEYS):
        return _reject("INVALID_RECEIPT_CONTEXT")
    if not _short(trusted_task_id):
        return _reject("RECEIPT_TASK_CONTEXT_UNAVAILABLE")
    approved = load_approved(os.environ.get("SUBFIELD_RENDER_RECEIPT_FILE"),
                             os.environ.get("SUBFIELD_RENDER_RECEIPT_SHA256"))
    if approved is None:
        return _reject("RECEIPT_REGISTRY_UNAVAILABLE")

    from app.services.template_control_scan import observe_unrendered_template

    def scan(src, dialect):
        return observe_unrendered_template(src, dialect, include_token_bounds=True)

    verdict = RenderVerifier(approved_receipts=approved, scan=scan).verify(
        rendered_sql=rendered_sql, trusted_task_id=trusted_task_id, **context)
    if isinstance(verdict, RejectedRender):
        return _reject(verdict.reason)

    coverage = facts.get("coverage", {})
    if (coverage.get("parsed") is not True or coverage.get("partial")
            or coverage.get("sql_sha256") != verdict.pin.rendered_sha256
            or coverage.get("dialect") != dialect):
        return _reject("RENDERED_ANALYSIS_UNVERIFIED")
    anchors = []
    for i, row in enumerate(facts["uses"]):
        if row.get("kind") != "EXTRACT":
            continue
        call = _locate(verdict, row.get("position"))
        path = _locate(verdict, row.get("json_path_position"))
        if call is not None and path is not None:
            if len(anchors) >= _MAX_ANCHORS:
                return _reject("ANCHOR_LIMIT_EXCEEDED")
            anchors.append({"use_index": i, "call": call, "path": path})

    return {"version": 1, "status": "ORIGIN_MAP_VERIFIED", "scope": "COORDINATES_ONLY",
            "receipt_id": verdict.receipt_id, "provider": verdict.pin.provider,
            "original_sql_sha256": verdict.pin.original_sha256,
            "rendered_sql_sha256": verdict.pin.rendered_sha256, "map_sha256": verdict.pin.map_sha256,
            "parameter": verdict.pin.parameter, "branch_value": verdict.pin.value,
            "anchors": anchors, "rowset_verified": False, "pruning_authorized": False}
