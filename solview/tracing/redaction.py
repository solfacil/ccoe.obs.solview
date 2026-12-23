"""
Mascaramento de dados pessoais em exceções antes da exportação dos spans.

A solview envia os spans direto ao Tempo, sem um OTel Collector com processor de
redação no meio. Mensagens de erro do PostgreSQL trazem os valores da linha em
``DETAIL: Failing row contains (...)`` / ``DETAIL: Key (...)=(...)`` e o SQLAlchemy
acrescenta ``[parameters: (...)]``; esses trechos chegam ao span pelo
``record_exception``/``set_status`` dos decoradores da solview, pelo ``use_span`` do
SDK e pelos instrumentadores (FastAPI, SQLAlchemy). O exportador abaixo mascara os
trechos em um ponto único, cobrindo todos esses caminhos.
"""

import re
from typing import Optional, Sequence

from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Status

_REDACTIONS = (
    (re.compile(r"DETAIL:[^\n]*"), "DETAIL: [REDACTED]"),
    (re.compile(r"\[parameters:[^\n]*"), "[parameters: REDACTED]"),
)
_EXCEPTION_TEXT_ATTRIBUTES = ("exception.message", "exception.stacktrace")


def redact_text(text: Optional[str]) -> Optional[str]:
    """Mascara os trechos com valores de linha/parâmetros de uma mensagem de erro."""
    if not text:
        return text
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _redact_event(event: Event) -> Event:
    if event.name != "exception" or not event.attributes:
        return event
    attributes = dict(event.attributes)
    changed = False
    for key in _EXCEPTION_TEXT_ATTRIBUTES:
        value = attributes.get(key)
        if isinstance(value, str):
            redacted = redact_text(value) or ""
            if redacted != value:
                attributes[key] = redacted
                changed = True
    if not changed:
        return event
    return Event(name=event.name, attributes=attributes, timestamp=event.timestamp)


def redact_span(span: ReadableSpan) -> ReadableSpan:
    """Devolve o span com as mensagens de exceção mascaradas (o próprio span, se nada mudar)."""
    description = span.status.description
    redacted_description = redact_text(description)
    events = tuple(_redact_event(event) for event in span.events)
    events_changed = any(new is not old for new, old in zip(events, span.events))
    if redacted_description == description and not events_changed:
        return span
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=span.attributes,
        events=events,
        links=span.links,
        kind=span.kind,
        status=Status(span.status.status_code, redacted_description),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class RedactingSpanExporter(SpanExporter):
    """Envolve um ``SpanExporter`` e mascara as mensagens de exceção antes de exportar."""

    def __init__(self, exporter: SpanExporter):
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._exporter.export([redact_span(span) for span in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)
