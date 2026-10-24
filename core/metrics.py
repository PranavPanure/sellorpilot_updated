"""Prometheus metrics collector and exposition formatter for SellerPilot."""
from __future__ import annotations

import bisect
import threading
from collections import defaultdict
from typing import Any

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


class MetricsCollector:
    """Thread-safe collector for HTTP, LLM, escalation, queue, and DLQ metrics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

        # HTTP request metrics: (method, status) -> count
        self.http_requests_total: dict[tuple[str, int], int] = defaultdict(int)
        self.http_request_duration_seconds_total: float = 0.0
        self.http_duration_bucket_counts: dict[float, int] = defaultdict(int)
        self.http_durations: list[float] = []

        # LLM metrics
        self.llm_cost_total: float = 0.0
        self.llm_tokens_total: dict[str, int] = defaultdict(int)  # type (input, output) -> count
        self.llm_calls_total: dict[tuple[str, str], int] = defaultdict(int)  # (model, status) -> count

        # Escalation metrics
        self.conversations_total: int = 0
        self.escalations_total: dict[str, int] = defaultdict(int)  # reason -> count

        # Webhook queue & DLQ metrics
        self.webhook_processed_total: dict[str, int] = defaultdict(int)  # event_type -> count
        self.webhook_failures_total: dict[str, int] = defaultdict(int)  # event_type -> count
        self.queue_retries_total: dict[str, int] = defaultdict(int)  # event_type -> count
        self.dlq_exhausted_total: dict[str, int] = defaultdict(int)  # event_type -> count
        self.dlq_depth: int = 0
        self.queue_depth: int = 0

    def observe_http_request(self, method: str, status: int, duration_seconds: float) -> None:
        with self._lock:
            self.http_requests_total[(method, status)] += 1
            self.http_request_duration_seconds_total += duration_seconds
            for b in LATENCY_BUCKETS:
                if duration_seconds <= b:
                    self.http_duration_bucket_counts[b] += 1
            # Keep sample window for quantile calculations (p50, p90, p95, p99)
            if len(self.http_durations) >= 5000:
                self.http_durations.pop(0)
            bisect.insort(self.http_durations, duration_seconds)

    def observe_llm_call(
        self,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost: float = 0.0,
        status: str = "success",
    ) -> None:
        with self._lock:
            self.llm_cost_total += cost
            self.llm_tokens_total["input"] += input_tokens
            self.llm_tokens_total["output"] += output_tokens
            self.llm_calls_total[(model, status)] += 1

    def record_conversation(self) -> None:
        with self._lock:
            self.conversations_total += 1

    def record_escalation(self, reason: str = "human_requested") -> None:
        with self._lock:
            self.escalations_total[reason] += 1

    def record_webhook_processed(self, event_type: str) -> None:
        with self._lock:
            self.webhook_processed_total[event_type] += 1

    def record_webhook_failure(self, event_type: str) -> None:
        with self._lock:
            self.webhook_failures_total[event_type] += 1

    def record_queue_retry(self, event_type: str) -> None:
        with self._lock:
            self.queue_retries_total[event_type] += 1

    def record_dlq_exhausted(self, event_type: str) -> None:
        with self._lock:
            self.dlq_exhausted_total[event_type] += 1

    def set_dlq_depth(self, count: int) -> None:
        with self._lock:
            self.dlq_depth = max(0, count)

    def set_queue_depth(self, count: int) -> None:
        with self._lock:
            self.queue_depth = max(0, count)

    def _calculate_quantile(self, q: float) -> float:
        if not self.http_durations:
            return 0.0
        idx = int(q * (len(self.http_durations) - 1))
        return self.http_durations[idx]

    def generate_prometheus_metrics(self) -> str:
        """Render all metrics in standard Prometheus exposition format."""
        with self._lock:
            lines: list[str] = []

            # 1. HTTP Requests Total
            lines.append("# HELP sellerpilot_http_requests_total HTTP requests by method and status.")
            lines.append("# TYPE sellerpilot_http_requests_total counter")
            for (method, status), count in sorted(self.http_requests_total.items()):
                lines.append(f'sellerpilot_http_requests_total{{method="{method}",status="{status}"}} {count}')

            # 2. HTTP Request Duration Total
            lines.append("# HELP sellerpilot_http_request_duration_seconds_total Total observed HTTP request time.")
            lines.append("# TYPE sellerpilot_http_request_duration_seconds_total counter")
            lines.append(f"sellerpilot_http_request_duration_seconds_total {self.http_request_duration_seconds_total:.6f}")

            # 3. HTTP Request Latency Buckets & Quantiles
            lines.append("# HELP sellerpilot_http_request_duration_seconds HTTP request latency histogram and summaries.")
            lines.append("# TYPE sellerpilot_http_request_duration_seconds histogram")
            cum_count = 0
            for b in LATENCY_BUCKETS:
                cum_count = self.http_duration_bucket_counts[b]
                lines.append(f'sellerpilot_http_request_duration_seconds_bucket{{le="{b}"}} {cum_count}')
            lines.append(f'sellerpilot_http_request_duration_seconds_bucket{{le="+Inf"}} {sum(self.http_requests_total.values())}')
            lines.append(f'sellerpilot_http_request_duration_seconds_count {sum(self.http_requests_total.values())}')
            lines.append(f'sellerpilot_http_request_duration_seconds_sum {self.http_request_duration_seconds_total:.6f}')

            # Quantiles (Summary)
            lines.append("# HELP sellerpilot_http_latency_quantile Request latency quantiles in seconds.")
            lines.append("# TYPE sellerpilot_http_latency_quantile gauge")
            lines.append(f'sellerpilot_http_latency_quantile{{quantile="0.50"}} {self._calculate_quantile(0.50):.6f}')
            lines.append(f'sellerpilot_http_latency_quantile{{quantile="0.90"}} {self._calculate_quantile(0.90):.6f}')
            lines.append(f'sellerpilot_http_latency_quantile{{quantile="0.95"}} {self._calculate_quantile(0.95):.6f}')
            lines.append(f'sellerpilot_http_latency_quantile{{quantile="0.99"}} {self._calculate_quantile(0.99):.6f}')

            # 4. LLM Cost & Tokens
            lines.append("# HELP sellerpilot_llm_cost_total Total estimated LLM cost in USD.")
            lines.append("# TYPE sellerpilot_llm_cost_total counter")
            lines.append(f"sellerpilot_llm_cost_total {self.llm_cost_total:.6f}")

            lines.append("# HELP sellerpilot_llm_tokens_total Total LLM tokens consumed by type.")
            lines.append("# TYPE sellerpilot_llm_tokens_total counter")
            for token_type, count in sorted(self.llm_tokens_total.items()):
                lines.append(f'sellerpilot_llm_tokens_total{{type="{token_type}"}} {count}')

            lines.append("# HELP sellerpilot_llm_calls_total Total LLM API calls by model and status.")
            lines.append("# TYPE sellerpilot_llm_calls_total counter")
            for (model, status), count in sorted(self.llm_calls_total.items()):
                lines.append(f'sellerpilot_llm_calls_total{{model="{model}",status="{status}"}} {count}')

            # 5. Escalation Rate
            total_escalations = sum(self.escalations_total.values())
            lines.append("# HELP sellerpilot_conversations_total Total customer conversations started.")
            lines.append("# TYPE sellerpilot_conversations_total counter")
            lines.append(f"sellerpilot_conversations_total {self.conversations_total}")

            lines.append("# HELP sellerpilot_escalations_total Total customer support escalations.")
            lines.append("# TYPE sellerpilot_escalations_total counter")
            for reason, count in sorted(self.escalations_total.items()):
                lines.append(f'sellerpilot_escalations_total{{reason="{reason}"}} {count}')

            lines.append("# HELP sellerpilot_escalation_rate Current customer escalation rate ratio.")
            lines.append("# TYPE sellerpilot_escalation_rate gauge")
            rate = (total_escalations / self.conversations_total) if self.conversations_total > 0 else 0.0
            lines.append(f"sellerpilot_escalation_rate {rate:.4f}")

            # 6. Webhook Queue, Retries, Failures, and DLQ
            lines.append("# HELP sellerpilot_webhook_processed_total Total webhook jobs successfully processed.")
            lines.append("# TYPE sellerpilot_webhook_processed_total counter")
            for event_type, count in sorted(self.webhook_processed_total.items()):
                lines.append(f'sellerpilot_webhook_processed_total{{event_type="{event_type}"}} {count}')

            lines.append("# HELP sellerpilot_webhook_failures_total Total webhook execution failures.")
            lines.append("# TYPE sellerpilot_webhook_failures_total counter")
            for event_type, count in sorted(self.webhook_failures_total.items()):
                lines.append(f'sellerpilot_webhook_failures_total{{event_type="{event_type}"}} {count}')

            lines.append("# HELP sellerpilot_queue_retries_total Total webhook retries scheduled with backoff.")
            lines.append("# TYPE sellerpilot_queue_retries_total counter")
            for event_type, count in sorted(self.queue_retries_total.items()):
                lines.append(f'sellerpilot_queue_retries_total{{event_type="{event_type}"}} {count}')

            lines.append("# HELP sellerpilot_dlq_total Current dead letter queue backlog depth.")
            lines.append("# TYPE sellerpilot_dlq_total gauge")
            lines.append(f"sellerpilot_dlq_total {self.dlq_depth}")

            lines.append("# HELP sellerpilot_queue_depth Current pending webhook queue depth.")
            lines.append("# TYPE sellerpilot_queue_depth gauge")
            lines.append(f"sellerpilot_queue_depth {self.queue_depth}")

            lines.append("# HELP sellerpilot_dlq_exhausted_total Total webhook jobs that exhausted max retries.")
            lines.append("# TYPE sellerpilot_dlq_exhausted_total counter")
            for event_type, count in sorted(self.dlq_exhausted_total.items()):
                lines.append(f'sellerpilot_dlq_exhausted_total{{event_type="{event_type}"}} {count}')

            return "\n".join(lines) + "\n"


# Singleton metrics collector instance
metrics_collector = MetricsCollector()
