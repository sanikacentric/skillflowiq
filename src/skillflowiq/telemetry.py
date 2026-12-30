"""OpenTelemetry tracing written to a local JSONL file. No collector or paid backend is needed."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode

from . import __version__
from .security import redact


class JsonlExporter(SpanExporter):
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("a", encoding="utf-8")

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        for s in spans:
            ctx = s.get_span_context()
            self._fh.write(json.dumps({
                "trace_id": f"{ctx.trace_id:032x}" if ctx else None,
                "span_id": f"{ctx.span_id:016x}" if ctx else None,
                "parent_id": f"{s.parent.span_id:016x}" if s.parent else None,
                "name": s.name, "start_ns": s.start_time, "end_ns": s.end_time,
                "status": s.status.status_code.name, "attributes": redact(dict(s.attributes or {})),
            }, default=str) + "\n")
        self._fh.flush()
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self._fh.close()


class Telemetry:
    """A private tracer provider, so importing SkillFlowIQ never changes the host's global one.

    Pass any extra OpenTelemetry `SpanExporter` (such as OTLP) in `exporters`.
    """

    def __init__(self, path: Path | None = None, exporters: Sequence[SpanExporter] = ()) -> None:
        self._provider = TracerProvider(resource=Resource.create({"service.name": "skillflowiq"}), shutdown_on_exit=False)
        for exporter in [*([JsonlExporter(path)] if path else []), *exporters]:
            self._provider.add_span_processor(SimpleSpanProcessor(exporter))
        self._tracer = self._provider.get_tracer("skillflowiq", __version__)

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        clean = {k: v if isinstance(v, (str, int, float, bool)) else str(v) for k, v in attributes.items()}
        with self._tracer.start_as_current_span(name, attributes=clean, record_exception=False) as span:
            try:
                yield span  # type: ignore[misc]
            except BaseException as exc:
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                span.set_attribute("error.type", getattr(exc, "code", type(exc).__name__))
                raise

    def close(self) -> None:
        self._provider.shutdown()
