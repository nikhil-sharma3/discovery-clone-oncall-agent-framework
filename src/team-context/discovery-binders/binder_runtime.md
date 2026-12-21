# Page Compositor Binder runtime

Focus on host-side behavior in `hs-core-page-compositor`, shared Binder contracts in `hs-core-compositor-binder-common`/`hs-core-commons`, registry lookup, plugin loading and invocation. The widget-binder repository README says compiled team plugins are loaded into Page Compositor pod memory; verify live state before claiming a specific plugin binary is loaded.

Follow the request path: registry path resolution → team plugin and exported IDs → Binder/query-mapper invocation → input/context transformation → result and error propagation.
