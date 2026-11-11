Lazy spaces

PComp source: api/v2_impl/builder/build_page.go:getSpaceBuilderOutputs and
getSpaceBuilderOutputsV1; api/v2_impl/get_space_by_name.go; get_space.go;
handler/http/routes/v2.go:getSpaceFunc; model/page.go.
Commons: external/layout_service/layout_http/resolve_space_id.go and layout_cache/.

Page layout marks a space IsLazy. Both serial and parallel initial-page build
loops skip it. This is intentional postponed space construction, not an automatic
Layout Service or DDS failure. Inspect the page binder/output contract and the
client's subsequent request rather than assuming every selected layout space
must already have a fully hydrated SpaceBuilderOutput in the initial response.

The same GET space endpoint handles numeric IDs and space names. GetSpaceByName
enriches the relevant cohort context, reads the derived cohort for Lazy_Space,
calls ResolveSpaceID with PageId/SpaceName/CohortId, then invokes GetSpace with
the resolved numeric ID and pagination parameters. It does not directly execute
the space binder using the textual space name.

For an absent/wrong lazy space, separate these questions:
1. Is the intended space marked lazy in the selected page layout?
2. Did the client receive/use the expected navigation or space reference?
3. Was the later call numeric-ID based or name based, with the same page context?
4. For name-based resolution, which derived cohort and numeric ID were returned?
5. Did GetSpace obtain the expected layout/widget range and execution intent?
6. Did query mapping, hydration, binding or cache/fallback change the final space?

Use page_enum, platform/proto/country, cohort, offset/size and deferred parameters
when comparing requests. A named lazy space can select different IDs by cohort;
do not infer that a single editorial space name is a stable global numeric ID.
Cache-intent resolution metrics can help locate this boundary, but metric names
and live selectors should be verified in source/panels before querying.

Lazy spaces, deferred-widget requests and dynamic-LS placeholders can coexist.
Diagnose the failed boundary without substituting one mechanism for the others.
