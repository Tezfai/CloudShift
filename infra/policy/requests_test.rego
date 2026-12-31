package cloudshift.requests_test

import data.cloudshift.requests.allow
import rego.v1

namespace := "finops-test-9876543210abcdef"

deployment(cpu, ram) := {
	"apiVersion": "apps/v1", "kind": "Deployment",
	"metadata": {"name": "invoice", "namespace": namespace},
	"spec": {"replicas": 1, "template": {"spec": {
		"automountServiceAccountToken": false,
		"containers": [{
			"name": "invoice", "image": "cloudshift.local/invoice:v3",
			"securityContext": {"allowPrivilegeEscalation": false},
			"resources": {"requests": {"cpu": cpu, "memory": ram}, "limits": {"cpu": "1"}},
		}],
	}}},
}

fixture := {
	"operation": "preview", "namespace": namespace,
	"before": deployment("500m", "256Mi"), "after": deployment("250m", "128Mi"),
	"current": {"cpu_millicores": 500, "memory_bytes": 268435456},
	"proposed": {"cpu_millicores": 250, "memory_bytes": 134217728},
}

test_bounded_change if {
	allow with input as fixture
}

test_every_other_field_is_forbidden if {
	every path in [
		"/metadata/namespace", "/metadata/annotations", "/kind", "/spec/replicas",
		"/spec/template/spec/volumes", "/spec/template/spec/serviceAccountName",
		"/spec/template/spec/containers/0/env", "/spec/template/spec/containers/0/image",
		"/spec/template/spec/containers/0/command", "/spec/template/spec/containers/0/securityContext",
		"/spec/template/spec/containers/0/resources/limits/cpu",
		"/spec/template/spec/containers/0/resources/requests/ephemeral-storage",
	] {
		bad := json.patch(fixture, [{"op": "add", "path": concat("", ["/after", path]), "value": "changed"}])
		not allow with input as bad
	}
}

test_reject_removed_requests if {
	bad := json.patch(fixture, [{"op": "remove", "path": "/after/spec/template/spec/containers/0/resources/requests"}])
	not allow with input as bad
}

test_reject_wrong_scope if {
	every name in ["kube-system", "default", "finops-bench", "finops-test-", "finops-test-abc/other"] {
		bad := json.patch(fixture, [
			{"op": "replace", "path": "/namespace", "value": name},
			{"op": "replace", "path": "/before/metadata/namespace", "value": name},
			{"op": "replace", "path": "/after/metadata/namespace", "value": name},
		])
		not allow with input as bad
	}
}

test_deny_zero_or_increase if {
	every cpu in [0, 1, 501, 1000] {
		bad := json.patch(fixture, [
			{"op": "replace", "path": "/proposed/cpu_millicores", "value": cpu},
			{"op": "replace", "path": "/after/spec/template/spec/containers/0/resources/requests/cpu", "value": sprintf("%dm", [cpu])},
		])
		not allow with input as bad
	}
}

test_cannot_authorize_execution if {
	not allow with input as object.union(fixture, {"operation": "deploy"})
	not allow with input as {}
}
