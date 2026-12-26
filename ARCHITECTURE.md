# Architecture overview

CloudShift exposes liveness and readiness checks through FastAPI. The readiness check connects to PostgreSQL. A local Docker Compose helper starts a disposable development database.
