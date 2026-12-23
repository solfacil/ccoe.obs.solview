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

# O PostgreSQL imprime o valor da coluna cru no DETAIL, inclusive quebras de linha;
# por isso o DETAIL só termina na próxima linha que o driver, o SQLAlchemy ou o
# traceback põem depois dele, ou no fim do texto (na dúvida, mascara a mais).
_DETAIL_END = (
    r"(?=\n+(?:HINT:|\[SQL:|\[parameters:|\(Background on this error"
    r"|The above exception was|During handling of the above exception"
    r"|Traceback \(most recent call last\))|\Z)"
)
_REDACTIONS = (
    (re.compile(r"DETAIL:.*?" + _DETAIL_END, re.DOTALL), "DETAIL: [REDACTED]"),
    # O SQLAlchemy usa repr() nos parâmetros: quebras de linha saem escapadas.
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
    return _RedactedEvent(event, attributes)


class _RedactedEvent(Event):
    """Evento mascarado que mantém a contagem de atributos descartados do original."""

    def __init__(self, original: Event, attributes: dict):
        super().__init__(
            name=original.name, attributes=attributes, timestamp=original.timestamp
        )
        self._dropped_attributes = original.dropped_attributes

    @property
    def dropped_attributes(self) -> int:
        return self._dropped_attributes


class _RedactedSpan(ReadableSpan):
    """Span mascarado que mantém as contagens de descartes do original.

    O ``ReadableSpan`` só conta descartes quando recebe as estruturas limitadas do SDK
    (``BoundedAttributes``/``BoundedList``); reconstruído, contaria zero e o Tempo
    deixaria de mostrar que o span de erro perdeu atributos, eventos ou links.
    """

    def __init__(self, original: ReadableSpan, status: Status, events: tuple):
        super().__init__(
            name=original.name,
            context=original.context,
            parent=original.parent,
            resource=original.resource,
            attributes=original.attributes,
            events=events,
            links=original.links,
            kind=original.kind,
            status=status,
            start_time=original.start_time,
            end_time=original.end_time,
            instrumentation_scope=original.instrumentation_scope,
        )
        self._dropped_counts = (
            original.dropped_attributes,
            original.dropped_events,
            original.dropped_links,
        )

    @property
    def dropped_attributes(self) -> int:
        return self._dropped_counts[0]

    @property
    def dropped_events(self) -> int:
        return self._dropped_counts[1]

    @property
    def dropped_links(self) -> int:
        return self._dropped_counts[2]


def redact_span(span: ReadableSpan) -> ReadableSpan:
    """Devolve o span com as mensagens de exceção mascaradas (o próprio span, se nada mudar)."""
    description = span.status.description
    redacted_description = redact_text(description)
    events = tuple(_redact_event(event) for event in span.events)
    events_changed = any(new is not old for new, old in zip(events, span.events))
    if redacted_description == description and not events_changed:
        return span
    return _RedactedSpan(
        span, Status(span.status.status_code, redacted_description), events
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
