"""Web dashboard and WebSocket telemetry server."""


def __getattr__(name: str):
    if name in ("GLOBAL_STATE", "start_web_server"):
        from . import web_dashboard

        return getattr(web_dashboard, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
