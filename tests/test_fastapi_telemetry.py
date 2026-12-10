def test_main_disables_incompatible_fastapi_otel_logs():
    """FastAPI 0.165.x uses the pre-1.46 positional OpenTelemetry logger API."""
    import main

    telemetry = main.app._telemetry

    assert telemetry["logs"] is False
    # Keep request tracing and metrics available when providers are configured.
    assert telemetry["tracing"] is True
    assert telemetry["metrics"] is True
