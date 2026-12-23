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
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import solview.tracing.core as core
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
