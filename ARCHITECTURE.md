# Architecture overview

CloudShift exposes liveness and readiness checks through FastAPI. The readiness check connects to PostgreSQL. A local Docker Compose helper starts a disposable development database.

An independent kind cluster runs a synthetic invoice service and a short-lived client. The local operator verifies the response and records a container resource sample. The API has no access to the cluster.
