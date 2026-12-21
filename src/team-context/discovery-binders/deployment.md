# Discovery Binders deployment

Use EKS tools for current workloads and Harness execution tools for pipeline history. The Harness repository mapping documents service `discovery-binders` (`discoveryBinders`), default/cell input sets `discoveryBinders` and `discoveryBindersCell`, and pipelines `BindersDeployment` / `BindersCellDeployment`. These are lookup mappings only: verify exact execution, target stage, artifact, cluster and live image before stating deployment status.

Resolve names against current inventory/config. Treat imageID and running pods as live evidence; Harness records historical execution and artifact provenance.
