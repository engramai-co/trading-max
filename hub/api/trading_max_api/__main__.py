"""Run the Trading Max FastAPI service with validated runtime settings."""

from __future__ import annotations

from .logging_setup import (
    SERVICE_NAME,
    configure_logging,
    emit_fatal_service_error,
    managed_process_output,
)


def main() -> None:
    with managed_process_output(
        service_name=SERVICE_NAME,
        restore_on_exit=False,
    ) as raw_stderr:
        try:
            configure_logging(
                service_name=SERVICE_NAME,
                log_filename="trading-max-api.jsonl",
                stderr_stream=raw_stderr,
            )
            import uvicorn

            from .config import Settings

            settings = Settings.from_env()
            settings.validate_runtime_mode()
            uvicorn.run(
                "trading_max_api.app:create_app",
                factory=True,
                host=settings.api_host,
                port=settings.api_port,
                reload=False,
                workers=1,
                access_log=False,
                log_config=None,
                use_colors=False,
            )
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        except SystemExit as exc:
            if exc.code is None or isinstance(exc.code, int):
                raise
            emit_fatal_service_error(
                exc,
                service_name=SERVICE_NAME,
                raw_stderr=raw_stderr,
                logger_name=SERVICE_NAME,
                message="api failed",
            )
            raise SystemExit(1) from None
        except BaseException as exc:
            emit_fatal_service_error(
                exc,
                service_name=SERVICE_NAME,
                raw_stderr=raw_stderr,
                logger_name=SERVICE_NAME,
                message="api failed",
            )
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
