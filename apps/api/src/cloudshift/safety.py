"""Verify a bounded request change against live state and strict admission previews."""

from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, FiniteFloat

from cloudshift.evidence import Identity
from cloudshift.inventory import Cluster, Digest, Object, Record, Scan, Workload, digest
from cloudshift.inventory_store import StoredWorkload
from cloudshift.planner import MAX_AGE, Candidate, Decision, PlanningEvidence, analyze, request_diff
from cloudshift.pricing import Charges
from cloudshift.sizing import MIB, Derivation, Estimate, Policy, Profile, Requests

Namespace = Annotated[str, Field(pattern=r"^finops-test-[a-f0-9]{16}$")]
REVIEW_LIFETIME = timedelta(minutes=3)


class Blocked(RuntimeError):
    """Only fixed error codes may cross the review boundary."""


class Scope(Record):
    namespace: Namespace
    uid: UUID


class Snapshot(Record):
    workload: StoredWorkload
    evidence: PlanningEvidence
    decision: Decision


class Live(Record):
    inventory: Scan
    pod: Identity
    scope: Scope


class ReviewBasis(Record):
    """The exact evidence and assumptions a reviewer needs, without raw manifests."""

    profile: Profile
    current: Requests
    proposed: Requests
    estimate: Estimate
    observed_window_allocation_usd: Charges
    window_start: AwareDatetime
    window_end: AwareDatetime
    completed_requests: int
    throughput_per_second: FiniteFloat
    latency_p95_seconds: FiniteFloat
    error_fraction: FiniteFloat
    throttle_fraction: FiniteFloat
    policy: Policy
    derivation: Derivation
    candidate_tested: Literal[False] = False

    @classmethod
    def from_snapshot(cls, snapshot: Snapshot, candidate: Candidate) -> "ReviewBasis":
        decision, data = snapshot.decision, snapshot.evidence
        obs = data.observation
        if not (decision.policy and decision.derivation and data.cost):
            raise Blocked("incomplete_review")

        def metric(key: str) -> float:
            reading = obs.measurements.get(key)
            if reading is None or reading.value is None:
                raise Blocked("incomplete_review")
            return reading.value

        return cls(
            profile=decision.profile,
            current=candidate.current,
            proposed=candidate.proposed,
            estimate=candidate.estimate,
            observed_window_allocation_usd=data.cost.workload_allocation_cost,
            window_start=obs.window_start,
            window_end=obs.window_end,
            completed_requests=data.traffic.completed,
            throughput_per_second=metric("throughput"),
            latency_p95_seconds=metric("latency_p95"),
            error_fraction=metric("error_rate"),
            throttle_fraction=metric("throttle_fraction"),
            policy=decision.policy,
            derivation=decision.derivation,
        )


class Ticket(Record):
    purpose: Literal["isolated_experiment"] = "isolated_experiment"
    candidate_id: Digest
    workload_id: UUID
    scan_id: UUID
    evidence_id: Digest
    cluster: Cluster
    deployment_uid: UUID
    resource_version: str
    source_digest: Digest
    sandbox: Scope
    policy_digest: Digest
    admitted_digest: Digest
    diff: str
    # Pre-summary local reports can still be inspected with their original IDs.
    basis: ReviewBasis | None = None
    # An ordinary dry-run review can never be redeemed by the trial executor.
    experiment_digest: Digest | None = None
    issued_at: AwareDatetime
    expires_at: AwareDatetime

    @property
    def review_id(self) -> str:
        missing = {key for key in ("basis", "experiment_digest") if getattr(self, key) is None}
        return digest(self.model_dump(mode="json", exclude=missing))


def utcnow() -> datetime:
    return datetime.now(UTC)


def _quantities(value: Requests) -> dict[str, str]:
    if value.memory_bytes % MIB:
        raise Blocked("invalid_memory_unit")
    return {"cpu": f"{value.cpu_millicores}m", "memory": f"{value.memory_bytes // MIB}Mi"}


def _container(obj: Object, scope: Scope) -> Object:
    try:
        containers = obj["spec"]["template"]["spec"]["containers"]
        if (
            obj["apiVersion"] != "apps/v1"
            or obj["kind"] != "Deployment"
            or obj["metadata"]["namespace"] != scope.namespace
            or obj["metadata"]["name"] != "invoice"
            or obj["spec"]["replicas"] != 1
            or len(containers) != 1
            or containers[0]["name"] != "invoice"
        ):
            raise Blocked("wrong_target")
        container: Object = containers[0]
        return container
    except (KeyError, TypeError, IndexError):
        raise Blocked("invalid_manifest") from None


def proposed_manifest(before: Object, candidate: Candidate, scope: Scope) -> Object:
    """The only manifest transformation. Never merge client-supplied fields."""
    result = deepcopy(before)
    container = _container(result, scope)
    old, new = candidate.current, candidate.proposed
    if (
        container.get("resources", {}).get("requests") != _quantities(old)
        or new == old
        or new.cpu_millicores > old.cpu_millicores
        or new.memory_bytes > old.memory_bytes
        or candidate.diff != request_diff(old, new)
    ):
        raise Blocked("invalid_requests")
    container["resources"]["requests"] = _quantities(new)
    return result


def allowed_pair(before: Object, after: Object, candidate: Candidate, scope: Scope) -> None:
    if digest(proposed_manifest(before, candidate, scope)) != digest(after):
        raise Blocked("forbidden_field")


def policy_input(before: Object, after: Object, candidate: Candidate, scope: Scope) -> Object:
    return {
        "operation": "preview",
        "namespace": scope.namespace,
        "before": before,
        "after": after,
        "current": candidate.current.model_dump(),
        "proposed": candidate.proposed.model_dump(),
    }


def admitted(obj: Object, scope: Scope) -> Object:
    """Discard volatile server fields only. Preserve labels, annotations and pod defaults."""
    _container(obj, scope)
    metadata = dict(obj["metadata"])
    for key in ("uid", "resourceVersion", "creationTimestamp", "managedFields", "generation"):
        metadata.pop(key, None)
    return {
        "apiVersion": obj["apiVersion"],
        "kind": obj["kind"],
        "metadata": metadata,
        "spec": obj["spec"],
    }


def check_live(snapshot: Snapshot, live: Live, scope: Scope, now: datetime) -> Candidate:
    item, data = snapshot.workload, snapshot.evidence
    current = analyze(item, data, snapshot.decision.profile, now)
    if current != snapshot.decision or not current.candidate:
        raise Blocked("stale_or_invalid_plan")
    check_source(snapshot, live, scope)
    return current.candidate


def check_source(snapshot: Snapshot, live: Live, scope: Scope) -> None:
    item, data = snapshot.workload, snapshot.evidence
    records = [w for w in live.inventory.workloads if w.name == item.name]
    expected = Workload.model_validate(item.model_dump(include=set(Workload.model_fields)))
    if (
        live.scope != scope
        or live.inventory.cluster != data.cluster
        or live.inventory.namespace != item.namespace
        or records != [expected]
        or live.pod != data.observation.workload
    ):
        raise Blocked("live_state_changed")


class Gate:
    """Only the local operator supplies adapters. The HTTP client cannot select a manifest."""

    def __init__(
        self,
        snapshot: Snapshot,
        scope: Scope,
        baseline: Object,
        read_live: Callable[[], Live],
        policy: Callable[[Object], bool],
        policy_digest: Callable[[], str],
        dry_run: Callable[[Object], Object],
        clock: Callable[[], datetime] = utcnow,
        experiment_digest: Digest | None = None,
    ) -> None:
        self.snapshot = snapshot
        self.scope = scope
        self.baseline = deepcopy(baseline)
        self.read_live = read_live
        self.policy = policy
        self.policy_digest = policy_digest
        self.dry_run = dry_run
        self.clock = clock
        self.experiment_digest = experiment_digest

    def _fresh(self) -> Candidate:
        live = self.read_live()
        return check_live(self.snapshot, live, self.scope, self.clock())

    def _validate(self) -> tuple[Candidate, str, str]:
        candidate = self._fresh()
        before = deepcopy(self.baseline)
        after = proposed_manifest(before, candidate, self.scope)
        allowed_pair(before, after, candidate, self.scope)
        fingerprint = self.policy_digest()
        if not self.policy(policy_input(before, after, candidate, self.scope)):
            raise Blocked("policy_denied")
        original = admitted(self.dry_run(before), self.scope)
        changed = admitted(self.dry_run(after), self.scope)
        allowed_pair(original, changed, candidate, self.scope)
        # Reverse only the intentional relocation and compare to the inventoried source.
        identity = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "name": "invoice",
            "namespace": self.snapshot.workload.namespace,
            "labels": original["metadata"].get("labels", {}),
            "spec": original["spec"],
        }
        if (
            digest(identity) != self.snapshot.workload.manifest_digest
            or original["metadata"] != before["metadata"]
        ):
            raise Blocked("admission_changed_source")
        if self.policy_digest() != fingerprint or self._fresh() != candidate:
            raise Blocked("review_inputs_changed")
        return candidate, fingerprint, digest(changed)

    def prepare(self) -> Ticket:
        candidate, policy_hash, admitted_hash = self._validate()
        now = self.clock()
        item, data = self.snapshot.workload, self.snapshot.evidence
        deadline = min(data.observation.window_end + MAX_AGE, now + REVIEW_LIFETIME)
        if deadline <= now:
            raise Blocked("review_expired")
        return Ticket(
            candidate_id=candidate.id,
            workload_id=item.id,
            scan_id=item.scan_id,
            evidence_id=data.evidence_id,
            cluster=data.cluster,
            deployment_uid=item.deployment_uid,
            resource_version=item.resource_version,
            source_digest=item.manifest_digest,
            sandbox=self.scope,
            policy_digest=policy_hash,
            admitted_digest=admitted_hash,
            diff=candidate.diff,
            basis=ReviewBasis.from_snapshot(self.snapshot, candidate),
            experiment_digest=self.experiment_digest,
            issued_at=now,
            expires_at=deadline,
        )

    def recheck(self, ticket: Ticket) -> None:
        if not ticket.issued_at <= self.clock() < ticket.expires_at:
            raise Blocked("review_expired")
        current = self.prepare()
        if (
            current.model_copy(
                update={"issued_at": ticket.issued_at, "expires_at": ticket.expires_at}
            )
            != ticket
            or current.expires_at < ticket.expires_at
            or self.clock() >= ticket.expires_at
        ):
            raise Blocked("review_changed")
