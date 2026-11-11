Start, state machines and sub-controller actions

PComp source: api/v2_impl/fetch_start.go, fetch_page.go, fetch_widget.go;
sub_controller/handler_impl/init.go; external/state_machine/sm_impl/;
external/state_machine/onboarding/{factory.go,evaluators/,states/};
external/state_machine/sm_builder/; handler/http/routes/v2.go.

POST /v2/start and /v2/freshstart reach the start handler with distinct gateway/
request handling assumptions. FetchStart resolves the relevant state-machine
response before composing the selected page, menu and other response components.
The state-machine path chooses evaluators/transitions according to request/state
context and configuration. Inspect getSMClient/getPageInfoFromStateMachine,
state serialization, terminal-state handling and the selected evaluator/state;
not every start problem is a page-layout problem. The source includes login,
silent-login, profile, language, consent, paywall, device-restriction and watch
states/evaluators; trace the selected journey rather than assuming all run.
Prefetch has a separate branch
that can choose home without the ordinary state-machine decision.

Sub-controllers handle explicit actions and can call identity/discovery/payment/
other APIs. They return presentation instructions/data to PComp; do not confuse
them with the source-of-truth domain services. Page and widget handler factories
are separate. The page factory prioritizes configured action cases then page
cases, while the widget factory maps actions such as verification or profile
operations to their handlers. Check exact dispatch and input contract.

FetchPage may bypass action execution and call GetPage directly if no applicable
handler exists or action execution is not required. Otherwise handler output can
change PageName, requested widgets, query params and DomainResp, then normal page
composition follows. Some page-specific branches require action execution even
without the ordinary action flag; inspect getIsActionRequired.

FetchWidget runs its action handler, validates the returned target, resolves WTI
identity when applicable, updates query parameters, calls GetWidget and attaches
action metadata. FetchWTI has a separate path for WTI-based composition. Preserve
the current widget, target widget/WTI, action payload, returned domain data and
state context when tracing a wrong next screen or missing action result.

A successful domain action followed by a layout/binder failure differs from an
action that never executed. Trace dispatch -> domain call -> returned target/
metadata -> composition -> response headers, including token/passport updates
where present. Respect downstream ownership for business-policy changes.
