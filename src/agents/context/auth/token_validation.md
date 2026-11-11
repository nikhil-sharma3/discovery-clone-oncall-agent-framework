Token validation

Start in `um-token-validator/app/rule_engine/engine.go` (`Run`) and
`app/rule_engine/validator/common_validator/common_validator.go` (`Validate`).
Rules are selected by domain, method, path, header/parameter matches and overrides;
the default common validator also applies. Confirm the selected validator config,
not just a rule containing a similar URL. Validators run in defined order and an
error, deny or nil Passport can stop the chain before enrichment.

`common_validator.Validate` extracts `X-HS-UserToken` unless an earlier validator
already populated `pipelineResult.Token`. Cache-intent handling is a separate
branch: it can allow a cacheable request without the normal user-token path.
Check cache context before diagnosing a missing token as an unexpected allow.
Without cache intent, a missing token yields `ERR_TS_011` and a deny.

`TokenEngine.Validate` in `user_token_manager.go` calls ShallowValidate then
DeepValidate from `commons/validator/shallow_validator.go`. Inspect those validators
and their called checks for parsing, signing-key/signature and claim/time failures.
Token-signature enforcement depends on the selected validator config. An expiry
error (`ERR_TS_008`) is converted into refresh-required state; lifetime expiry and
other errors have different outcomes. Do not conflate all expiration-like errors.

Compare the error code, `IsAllowed`, token refresh state, selected validator names,
platform/tenant and configured checks. Decode only the needed token/Passport fields;
do not expose full tokens in the final answer. Follow `request_decisions` or
`token_refresh` for what happens after validation.
