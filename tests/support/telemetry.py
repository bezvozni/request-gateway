"""In-memory telemetry for the tests: the spans the code made, and metrics read back (D-156).

OpenTelemetry takes one tracer provider per process. ``spans()`` sets one the first time
(or joins the SDK provider already set) and hands back its exporter, which a test clears
in ``setUp``. The code's module tracers (``trace.get_tracer(__name__)``) follow it. A
meter is the test's own: ``meter()`` gives one with its reader, ``points`` reads a metric.

Nothing here is exported anywhere: the spans stay in memory.
"""
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_EXPORTER = []


def spans():
    """The process's in-memory span exporter: ``get_finished_spans()``, ``clear()``."""
    if not _EXPORTER:
        if not isinstance(trace.get_tracer_provider(), TracerProvider):
            trace.set_tracer_provider(TracerProvider())
        exporter = InMemorySpanExporter()
        trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
        _EXPORTER.append(exporter)
    return _EXPORTER[0]


def meter():
    """A meter of the test's own and the reader to read it with."""
    reader = InMemoryMetricReader()
    return MeterProvider(metric_readers=[reader]).get_meter('test'), reader


def points(reader, name):
    """{attributes as sorted pairs: value (a histogram: its count)} of metric ``name``."""
    found = {}
    data = reader.get_metrics_data()
    for resource in data.resource_metrics if data else ():
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == name:
                    for point in metric.data.data_points:
                        value = point.count if hasattr(point, 'count') else point.value
                        found[tuple(sorted(point.attributes.items()))] = value
    return found


def key(attributes):
    """A dict of attributes as ``points`` keys them."""
    return tuple(sorted(attributes.items()))
