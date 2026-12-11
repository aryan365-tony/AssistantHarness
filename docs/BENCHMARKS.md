# Benchmarks & Performance

## Suites

- **53-Case End-to-End Benchmark Suite** (`benchmarks/suite.py`, `harness benchmark`): Covers conversational intelligence, Linux operations, coding, file management, internet research, real Chromium browser workflows, desktop AT-SPI actions, tool creation, memory, autonomous scheduled execution, multi-turn long runs, crash lease recovery, and multi-agent coordination.
- **105-Case Memory Evaluation** (`tests/test_memory_eval.py`): Evaluates precision@1, recall@5, contradiction supersession, cross-restart recall, forgetting, and 10,000-memory retrieval latency.
- **Runtime Performance Evaluator** (`benchmarks/perf_eval.py`): Measures module import time, daemon boot recovery, idle RAM RSS, idle CPU %, task queue dispatch latency, 10k-memory query latency, and AT-SPI action overhead.

## Observed Results (Current Host)

See `reports/benchmark_results.json` and `reports/performance_results.json` for exact measured JSON artifacts.
Physical Raspberry Pi 4 ARM64 hardware measurements and 24h/72h sustained soak runs are **pending** execution on physical Pi hardware.
