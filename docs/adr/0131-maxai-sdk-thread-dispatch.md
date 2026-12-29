# ADR-0131: Dispatch synchronous MaxAI tools through Pydantic AI

## Status

Accepted

## Context

Pydantic AI 2.77.0 already dispatches synchronous tool functions to worker threads. Its default timeout handling converts exceptions of type `TimeoutError` raised by the tool into retries.

## Decision

Register the original functions and let the SDK dispatch them. Keep the per-operation cancellation scope around both dispatch paths so a deadline can release the caller while the thread finishes. Classify a timeout only when that scope caught its own cancellation. Toolbench and [local run tracing](0169-maxai-tracing.md) measure a copy of the SDK call schema to retain thread timings. Only Toolbench waits for an abandoned worker.
