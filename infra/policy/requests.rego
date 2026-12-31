package cloudshift.requests

import rego.v1

default allow := false

# Compare the complete objects, including metadata, after replacing just two leaves.
allow if {
	input.operation == "preview"
	before := input.before
	after := input.after
	before.apiVersion == "apps/v1"
	before.kind == "Deployment"
	before.metadata.name == "invoice"
	regex.match("^finops-test-[a-f0-9]{16}$", input.namespace)
	before.metadata.namespace == input.namespace
	before.spec.replicas == 1
	pod := before.spec.template.spec
	count(pod.containers) == 1
	pod.automountServiceAccountToken == false
	container := pod.containers[0]
	container.name == "invoice"
	container.image == "cloudshift.local/invoice:v3"
	container.securityContext.allowPrivilegeEscalation == false
	object.keys(container.resources.requests) == {"cpu", "memory"}
	old := input.current
	new := input.proposed
	valid(old)
	valid(new)
	new != old
	new.cpu_millicores <= old.cpu_millicores
	new.memory_bytes <= old.memory_bytes
	container.resources.requests == quantities(old)
	after == json.patch(before, [
		{"op": "replace", "path": "/spec/template/spec/containers/0/resources/requests/cpu", "value": quantities(new).cpu},
		{"op": "replace", "path": "/spec/template/spec/containers/0/resources/requests/memory", "value": quantities(new).memory},
	])
}

valid(x) if {
	object.keys(x) == {"cpu_millicores", "memory_bytes"}
	is_number(x.cpu_millicores)
	is_number(x.memory_bytes)
	x.cpu_millicores == floor(x.cpu_millicores)
	x.cpu_millicores >= 50
	x.memory_bytes >= 67108864
	x.memory_bytes % 1048576 == 0
}

quantities(x) := {"cpu": sprintf("%dm", [x.cpu_millicores]), "memory": sprintf("%dMi", [x.memory_bytes / 1048576])}
