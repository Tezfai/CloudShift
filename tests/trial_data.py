"""Synthetic five-pair evidence, never a usable grant."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from tests.planning_data import example
from tests.safety_data import fixture_gate

from cloudshift import study
from cloudshift.cpu import CpuEvidence
from cloudshift.evidence import queries, selectors
from cloudshift.experiments import Load, Protocol, Setup, Trial
from cloudshift.opencost import allocation_query, metric_checks
from cloudshift.pricing import price, prorate
from cloudshift.safety import Ticket
from cloudshift.workstation import STEP_SECONDS, Reading

PROTOCOL = Protocol(mode="controlled", script_sha256="d" * 64)


def protocol_v6(*, windows: bool = False, pairs: int = 5) -> Protocol:
    return Protocol(
        version="invoice-paired-v6-windows" if windows else "invoice-paired-v6-linux",
        mode="controlled",
        script_sha256=PROTOCOL.script_sha256,
        host_digest="c" * 64,
        design=study.Design(calibration_id="d" * 64, evidence_digest="e" * 64, pairs=pairs),
    )


def setup_for(ticket: Ticket) -> Setup:
    assert ticket.basis is not None
    return Setup(
        protocol=PROTOCOL,
        cluster_id=ticket.cluster.id,
        cluster=ticket.cluster.name,
        namespace=ticket.sandbox.namespace,
        namespace_uid=ticket.sandbox.uid,
        kubernetes="test",
        worker=ticket.cluster.name + "-worker",
        host_cpus=4,
        host_memory_bytes=8 * 1024**3,
        image_id="fixture",
        source_digest=ticket.source_digest,
        current=ticket.basis.current,
        proposed=ticket.basis.proposed,
        candidate_id=ticket.candidate_id,
        review_id=ticket.review_id,
    )


def trials(
    setup: Setup | None = None, *, age: timedelta = timedelta()
) -> tuple[Setup, list[Trial]]:
    if setup is None:
        gate = fixture_gate()
        gate.experiment_digest = PROTOCOL.fingerprint
        setup = setup_for(gate.prepare())
    p = setup.protocol
    _, _, bundle = example()
    rows = []
    for i, arm in enumerate(p.order):
        usage = setup.current if arm == "baseline" else setup.proposed
        assert usage is not None and bundle.cost
        uid = uuid4()
        o = bundle.observation.model_copy(deep=True)
        o.workload.pod_uid = str(uid)
        o.workload.workload_uid = str(uuid4())
        o.window_end += timedelta(seconds=(i + 1) * 600) - age
        o.window_start = o.window_end - timedelta(seconds=p.seconds)
        o.collected_at = o.window_end + timedelta(seconds=12)
        o.coverage["up_invoice-trial"] = o.coverage.pop("up_invoice")
        raw = selectors(o.workload, setup.namespace, source_cpu=p.v6)
        if p.v6:
            for key in ("cpu_source", "process_cpu", "up_invoice-cpu-source"):
                o.coverage[key] = o.coverage["cpu"].model_copy(deep=True)
        n = p.seconds // 5
        for key, c in o.coverage.items():
            c.sample_count = n
            c.last_sample_at = o.window_end - timedelta(seconds=2)
            c.query = f"{raw[key]}[{p.seconds}s]"
        for key, (_, expr) in queries(raw, p.seconds).items():
            o.measurements[key].query = expr
        assert o.usage
        o.usage.cpu_millicores = [100.0] * (n - 1)
        o.usage.cpu_scrape_offsets_ms = [3000 + 5000 * j for j in range(n)] if p.timed else None
        if p.v6:
            series = tuple((3000 + 5000 * j, 1.0 + 0.5 * j) for j in range(n))
            o.usage.cpu_evidence = CpuEvidence(source=series, scrapes=series, process=series)
        o.usage.memory_bytes = [40.0 * 1024**2] * n
        cpu = Decimal(usage.cpu_millicores) / 1000
        mem = Decimal(usage.memory_bytes)
        o.measurements["cpu_request"].value = float(cpu)
        o.measurements["memory_request"].value = float(mem)
        cost = bundle.cost.model_copy(deep=True)
        cost.target.namespace = setup.namespace
        cost.target.cluster = setup.cluster
        cost.target.node = setup.worker
        cost.window.start = o.window_start
        cost.window.end = o.window_end
        cost.collected_at = o.collected_at
        cost.pod_uid = uid
        cost.request_cores = cpu
        cost.request_bytes = int(mem)
        cost.allocated_core_hours = cpu * p.seconds / 3600
        cost.allocated_byte_hours = mem * p.seconds / 3600
        cost.hourly_request_estimate = price(cpu, mem)
        cost.window_request_estimate = prorate(cost.hourly_request_estimate, p.seconds)
        cost.workload_allocation_cost = cost.window_request_estimate
        cost.allocation_query = allocation_query(int(o.window_end.timestamp()), p.seconds)
        for key, (q, _) in metric_checks(setup.worker, cpu, mem, setup.namespace).items():
            cost.coverage[key] = o.coverage["cpu"].model_copy(
                update={"query": f"{q}[{p.seconds}s]"}
            )
        offsets = tuple(range(0, (p.warmup + p.seconds) * 1000, 1000 // p.rate)) if p.timed else ()
        if p.v6:
            offsets = tuple(study.scheduled_ms(k) for k in range(len(offsets)))
        load = Load(
            started=o.window_start - timedelta(seconds=p.warmup),
            warmup_completed=p.warmup * p.rate,
            latencies_ms=(10.0,) * (p.seconds * p.rate),
            errors=0,
            dropped=0,
            start_offsets_ms=offsets,
            finish_offsets_ms=tuple(t + 10 for t in offsets),
        )
        samples = tuple(
            Reading(
                at=o.window_start + timedelta(seconds=s),
                total_ticks=s * 100,
                idle_ticks=s * 90,
                memory_fraction=0.4,
            )
            for s in range(0, p.seconds + 1, STEP_SECONDS)
        )
        rows.append(
            Trial(
                index=i,
                arm=arm,
                run_id=setup.run_id,
                protocol_digest=p.fingerprint,
                load=load,
                observation=o,
                host=bundle.host,
                windows_samples=samples if p.monitor_windows else (),
                linux_samples=samples if p.version == "invoice-paired-v6-linux" else (),
                cost=cost,
                unschedulable=False,
            )
        )
    return setup, rows
