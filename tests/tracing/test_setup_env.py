import os
from fastapi import FastAPI
from solview.tracing.core import setup_tracer_from_env


def test_setup_tracer(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "tracetesthost")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT_PORT", "55680")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    monkeypatch.setenv("PYTHON_ENV", "unittest")
    monkeypatch.setenv("SOLVIEW_SERVICE_NAME", "test_service")
    app = FastAPI()
    provider = setup_tracer_from_env(app)
    assert provider is not None
    # Deve configurar otlp exporter (no modo unittest pode ser só ConsoleSpanExporter)


def test_tempo_host_used_when_otlp_exporter_host_unset(monkeypatch):
    from solview.settings import TracingSettings

    monkeypatch.delenv("OTLP_EXPORTER_HOST", raising=False)
    monkeypatch.setenv(
        "TEMPO_HOST", "grafana-tempo-distributor.monitoring.svc.cluster.local"
    )
    assert (
        TracingSettings().otlp_exporter_host
        == "grafana-tempo-distributor.monitoring.svc.cluster.local"
    )


def test_otlp_exporter_host_wins_over_tempo_host(monkeypatch):
    from solview.settings import TracingSettings

    monkeypatch.setenv("OTLP_EXPORTER_HOST", "otel-collector")
    monkeypatch.setenv("TEMPO_HOST", "grafana-tempo")
    assert TracingSettings().otlp_exporter_host == "otel-collector"


def test_empty_otlp_exporter_host_falls_back_to_tempo_host(monkeypatch):
    from solview.settings import TracingSettings

    monkeypatch.setenv("OTLP_EXPORTER_HOST", "")
    monkeypatch.setenv("TEMPO_HOST", "grafana-tempo")
    assert TracingSettings().otlp_exporter_host == "grafana-tempo"


def test_otlp_exporter_host_defaults_to_tempo(monkeypatch):
    from solview.settings import TracingSettings

    monkeypatch.delenv("OTLP_EXPORTER_HOST", raising=False)
    monkeypatch.delenv("TEMPO_HOST", raising=False)
    assert TracingSettings().otlp_exporter_host == "tempo"
