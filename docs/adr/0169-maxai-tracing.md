# ADR-0169 · Keep MaxAI chat traces on the Hub

Accepted.

An HTTP 200 can precede a failed stream. For each admitted chat turn, the
[service](../../hub/api/trading_max_api/agent/service.py) owns one terminal
span from preparation through stream close, including disconnects. Preparation
errors end it before streaming. The random OpenTelemetry trace ID is independent
of incoming headers and conversation IDs. The existing stream attempt ID is
`att_` followed by that ID. Search the hex suffix once across all segments with
`rg -F "$trace_id" "$data_root/logs/maxai/"`.

The request and first model event durations start at turn admission. Pydantic AI
Instrumentation supplies agent, model and tool spans. The Hub times sentence
validation and conversation saves. Disable content, binary capture and model
request parameters. A private provider sends spans only to the local
[exporter](../../hub/api/trading_max_api/agent/tracing.py). It writes UTC end
time, elapsed milliseconds, trace ID, stage and allowlisted tool, model,
reasoning, outcome and error codes. Unregistered models and tools get fixed
labels. Never serialize span names from providers, events, exception text,
messages, arguments, results, amounts or conversation identifiers.

Write JSONL under the Hub state root in `logs/maxai/`. Rotate by UTC
hour and at about 1 MiB. Keep the latest 168 hourly buckets and at most
160 MiB, deleting oldest segments first after export, at startup and hourly.
Batch on the SDK worker thread and flush at shutdown. A full queue, process
crash or disk failure can lose traces. Answers never wait for disk export.

Each generated reading, valuation draft, connection probe, manual diagnostic
and direct synthesis completion uses its own terminal span. Cached readings
and configuration checks do not start model runs. Preset chat blocks share the
owning run. The Hub records partial tool failures and matching recoveries
separately from the final outcome.

The SDK tool span ID links the operation deadline (`tool_timeout`) to
`worker_finished`. Both measure from dispatch. The latter can arrive after
the terminal span. It includes exclusive thread queue, artifact read and
decode, listing, calendar and event timings where applicable. Evidence
assembly and verified block serialization (`presentation`) are Hub timings.
Browser paint is measured separately under [ADR-0112](0112-assistant-motion-and-progress.md).

Use the [local viewer](../operations/logging-redaction.md#maxai-run-diagnostics)
to inspect recent failures, including those after HTTP headers were sent.
