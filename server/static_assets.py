"""Serve hashed frontend assets precompressed at build time.

Compressing the 850 KB bundle per request would block the audio event loop, and
serving it raw makes every first visit download three times more than needed. The
Vite build writes ``.br`` and ``.gz`` files next to each asset; this mount picks one.
"""
from __future__ import annotations

import mimetypes
import os
import stat

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Scope

_ENCODINGS = (("br", ".br"), ("gzip", ".gz"))
# Vite puts a content hash in every asset name, so a cached copy can never be stale.
_CACHE_CONTROL = "public, max-age=31536000, immutable"


def _preferred_encodings(header: str) -> list[tuple[str, str]]:
    """Parse ``Accept-Encoding`` quality values and order supported encodings best-first."""
    weights: dict[str, float] = {}
    for item in header.lower().split(","):
        parts = [part.strip() for part in item.split(";") if part.strip()]
        if not parts:
            continue
        name = parts[0]
        q = 1.0
        valid = True
        for param in parts[1:]:
            key, sep, val = param.partition("=")
            if sep and key.strip() == "q":
                try:
                    q = float(val.strip())
                except ValueError:
                    valid = False
                break
        if valid and q > 0.0:
            weights[name] = max(weights.get(name, 0.0), min(q, 1.0))
    ranked = [
        (weights[enc], idx, enc, suffix)
        for idx, (enc, suffix) in enumerate(_ENCODINGS)
        if enc in weights
    ]
    ranked.sort(key=lambda row: (-row[0], row[1]))
    return [(enc, suffix) for _, _, enc, suffix in ranked]


class PrecompressedStaticFiles(StaticFiles):
    """``StaticFiles`` that prefers a ``.br`` or ``.gz`` sibling when the client accepts it."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        method = scope.get("method", "GET")
        request_headers = Headers(scope=scope)
        if method in ("GET", "HEAD") and "range" not in request_headers:
            try:
                _, base_stat = self.lookup_path(path)
            except (OSError, ValueError):
                base_stat = None
            if base_stat is not None and stat.S_ISREG(base_stat.st_mode):
                for encoding, suffix in _preferred_encodings(
                    request_headers.get("accept-encoding", "")
                ):
                    try:
                        full_path, stat_result = self.lookup_path(path + suffix)
                    except (OSError, ValueError):
                        continue
                    if stat_result is None or not stat.S_ISREG(stat_result.st_mode):
                        continue
                    media_type = (
                        mimetypes.guess_type(os.fspath(path))[0] or "application/octet-stream"
                    )
                    file_response = FileResponse(
                        full_path,
                        stat_result=stat_result,
                        media_type=media_type,
                        headers={
                            "Content-Encoding": encoding,
                            "Cache-Control": _CACHE_CONTROL,
                            "Vary": "Accept-Encoding",
                        },
                    )
                    if self.is_not_modified(file_response.headers, request_headers):
                        return NotModifiedResponse(file_response.headers)
                    return file_response

        response = await super().get_response(path, scope)
        if response.status_code in (200, 206, 304):
            response.headers["Cache-Control"] = _CACHE_CONTROL
            response.headers.add_vary_header("Accept-Encoding")
        return response
