Enforcement propagation

Writer: `um-token-enforcer/app/enforce/` (`kafka_consumer.go`,
`enforce_event_handler.go`, `models.go`, `redis.go`). Trace event consumption,
validation, action/ID mapping, effective time, TTL and overwrite priority before
assuming an accepted Kafka event became an active Redis record. Unblock deletes
the relevant namespace. Advisory and hard-block records are distinct.

Builder: `seceng-gateway-enforce-builder-service/app/enforce/` (`cuckoo.go`,
`kafka_consumer.go`, regular/batched handlers, `s3_client.go`). Confirm consumer mode,
event progress, incremental insertion/deletion, Redis scan generation, snapshot
publication and correct S3 target. Regular versus batched subscription is configured;
do not assume both are consumed simultaneously.

Reader: `um-token-validator/app/filter/{consumer.go,cuckoo/cuckoo.go}` and
`app/rule_engine/validator/common_validator/auth_check.go`. Gateway loads snapshots
and applies Kafka updates locally. A negative local filter result skips Redis;
in the reviewed implementation an uninitialized filter returns false too.
A positive result triggers Redis lookup and method/path/time policy evaluation.
Refresh records for older tokens may stop matching after the token's issuedAt
passes effectiveAt. Global and per-rule force-refresh/block settings both matter.

For missing enforcement, follow the same key/action through event -> Redis ->
builder/S3 or gateway incremental event -> gateway filter -> Redis policy match.
Check propagation lag and cluster-specific configuration; a Redis record alone
does not prove the gateway checked it. For unexpected persistent blocking, inspect
unblock namespace, overwrite priority, TTL, effective time and current token claims.
Enforcer's local filter accelerates its own overwrite checks; it is not the gateway
decision authority. Avoid printing raw user identifiers or full Redis values.
