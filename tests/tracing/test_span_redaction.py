"""
Exceções de banco não podem levar os valores da linha (PII) aos spans exportados.

A mensagem do PostgreSQL traz ``DETAIL: Failing row contains (...)`` e o SQLAlchemy
acrescenta ``[parameters: (...)]``. Esses trechos chegam ao span pelo decorador de
negócio, pelo ``use_span`` do SDK e pelos instrumentadores; o exportador configurado
por ``setup_tracer_provider()`` precisa mascará-los antes de enviar.
"""

import asyncio
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace import SpanLimits, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Link

import solview.tracing.core as core
import solview.tracing.redaction as core_redaction
from solview.config import setup_settings
from solview.instrumentation.business import business_operation_instrumentation
from solview.settings import SolviewSettings

# Valores fictícios no formato da mensagem real do PostgreSQL + SQLAlchemy.
DB_ERROR_MESSAGE = (
    "(sqlalchemy.dialects.postgresql.asyncpg.IntegrityError) "
    "<class 'asyncpg.exceptions.NotNullViolationError'>: "
    'null value in column "birth_date" of relation "person" violates not-null constraint\n'
    "DETAIL:  Failing row contains (FULANO DE TAL, 00000000000, RUA FICTICIA 1).\n"
    "[SQL: INSERT INTO person (name, document, address) VALUES ($1, $2, $3)]\n"
    "[parameters: ('FULANO DE TAL', '00000000000', 'RUA FICTICIA 1')]"
)
LEAKS = ("FULANO", "00000000000", "RUA FICTICIA", "Failing row contains")


class FakeIntegrityError(Exception):
    pass


@pytest.fixture
def reset_tracer_state():
    core._state["tracer_provider_initialized"] = False
    core._state["tracer_provider"] = None
    yield
    core._state["tracer_provider_initialized"] = False
    core._state["tracer_provider"] = None


def _provider_exporting_to(memory_exporter, monkeypatch):
    monkeypatch.setenv("PYTHON_ENV", "")
    setup_settings(
        SolviewSettings(
            service_name="test-service",
            use_console_exporter_on_unittest=False,
            tracing_settings={
                "otlp_exporter_host": "localhost",
                "otlp_exporter_port": 4317,
            },
        )
    )
    with (
        patch.object(core, "_get_otlp_span_exporter", return_value=memory_exporter),
        patch.object(core, "BatchSpanProcessor", SimpleSpanProcessor),
        patch.object(core, "set_tracer_provider"),
    ):
        return core.setup_tracer_provider()


def _exported_texts(span):
    texts = [span.status.description or ""]
    for event in span.events:
        if event.name == "exception":
            texts.append(str(event.attributes.get("exception.message", "")))
            texts.append(str(event.attributes.get("exception.stacktrace", "")))
    return texts


def test_exported_span_has_no_postgres_detail(monkeypatch, reset_tracer_state):
    memory_exporter = InMemorySpanExporter()
    provider = _provider_exporting_to(memory_exporter, monkeypatch)

    @business_operation_instrumentation("create_person")
    async def create_person():
        raise FakeIntegrityError(DB_ERROR_MESSAGE)

    with patch(
        "solview.instrumentation.business.trace.get_tracer",
        side_effect=provider.get_tracer,
    ):
        with pytest.raises(FakeIntegrityError):
            asyncio.run(create_person())

    spans = memory_exporter.get_finished_spans()
    assert [s.name for s in spans] == ["business.create_person"]
    span = spans[0]

    exception_events = [e for e in span.events if e.name == "exception"]
    assert exception_events, "o span deve continuar registrando a exceção"
    for event in exception_events:
        assert event.attributes["exception.type"].endswith("FakeIntegrityError")

    for text in _exported_texts(span):
        for leak in LEAKS:
            assert leak not in text, f"{leak!r} vazou no span: {text!r}"

    # O que ajuda a depurar e não é dado pessoal continua no span.
    assert "violates not-null constraint" in span.status.description
    assert "DETAIL: [REDACTED]" in span.status.description
    assert "[parameters: REDACTED]" in span.status.description


def test_redact_text_masks_detail_value_with_line_break():
    # O PostgreSQL imprime o valor da coluna cru: uma quebra de linha no valor não
    # pode encerrar o mascaramento no meio do DETAIL.
    message = (
        '(asyncpg.exceptions.NotNullViolationError) null value in column "birth_date"\n'
        "DETAIL:  Failing row contains (FULANO DE TAL, RUA FICTICIA 1\n"
        "APTO 2 00000000000, null).\n"
        "[SQL: INSERT INTO person (name, address) VALUES ($1, $2)]\n"
        "[parameters: ('FULANO DE TAL', 'RUA FICTICIA 1\\nAPTO 2 00000000000')]\n"
        "(Background on this error at: https://sqlalche.me/e/20/gkpj)"
    )

    redacted = core_redaction.redact_text(message)

    for leak in ("FULANO", "RUA FICTICIA", "APTO 2", "00000000000"):
        assert leak not in redacted, f"{leak!r} vazou: {redacted!r}"
    assert "DETAIL: [REDACTED]" in redacted
    assert "[SQL: INSERT INTO person" in redacted
    assert "[parameters: REDACTED]" in redacted
    assert "(Background on this error" in redacted


def test_redact_text_masks_detail_in_chained_stacktrace():
    # No stacktrace, a exceção do asyncpg vem antes da do SQLAlchemy; o mascaramento
    # do DETAIL termina onde começa a exceção seguinte.
    stacktrace = (
        "Traceback (most recent call last):\n"
        '  File "app.py", line 1, in <module>\n'
        "asyncpg.exceptions.NotNullViolationError: null value\n"
        "DETAIL:  Failing row contains (FULANO DE TAL,\n00000000000).\n"
        "\n"
        "The above exception was the direct cause of the following exception:\n"
        "\n"
        "Traceback (most recent call last):\n"
        '  File "app.py", line 2, in <module>\n'
        "sqlalchemy.exc.IntegrityError: (IntegrityError) null value\n"
        "DETAIL:  Failing row contains (FULANO DE TAL,\n00000000000).\n"
    )

    redacted = core_redaction.redact_text(stacktrace)

    assert "FULANO" not in redacted and "00000000000" not in redacted, redacted
    assert "The above exception was the direct cause" in redacted
    assert "sqlalchemy.exc.IntegrityError" in redacted


def test_redacted_span_keeps_dropped_counts():
    # Mascarar não pode apagar a informação de que o span perdeu atributos,
    # eventos ou links por causa dos limites do SDK.
    plain = InMemorySpanExporter()
    redacted = InMemorySpanExporter()
    provider = TracerProvider(
        span_limits=SpanLimits(
            max_span_attributes=2, max_events=2, max_links=1, max_event_attributes=5
        )
    )
    provider.add_span_processor(SimpleSpanProcessor(plain))
    provider.add_span_processor(
        SimpleSpanProcessor(core_redaction.RedactingSpanExporter(redacted))
    )
    tracer = provider.get_tracer("test")
    other = tracer.start_span("other")
    other_context = other.get_span_context()
    other.end()

    links = [Link(other_context), Link(other_context)]
    with tracer.start_as_current_span(
        "op", links=links, record_exception=False, set_status_on_exception=False
    ) as span:
        for i in range(4):
            span.set_attribute(f"attr.{i}", i)
        for _ in range(3):
            span.record_exception(
                FakeIntegrityError(DB_ERROR_MESSAGE), attributes={"a": 1, "b": 2}
            )

    original = next(s for s in plain.get_finished_spans() if s.name == "op")
    exported = next(s for s in redacted.get_finished_spans() if s.name == "op")

    assert exported is not original, "o span deveria ter sido mascarado"
    assert (
        original.dropped_attributes,
        original.dropped_events,
        original.dropped_links,
    ) == (2, 1, 1)
    assert exported.dropped_attributes == original.dropped_attributes
    assert exported.dropped_events == original.dropped_events
    assert exported.dropped_links == original.dropped_links
    assert [e.dropped_attributes for e in exported.events] == [
        e.dropped_attributes for e in original.events
    ]
    assert all(e.dropped_attributes == 1 for e in original.events)
