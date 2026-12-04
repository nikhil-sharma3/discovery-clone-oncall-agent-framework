import unittest

from src.agents.evidence_requirements import (
    failed_evidence_providers,
    missing_evidence_providers,
    required_evidence_providers,
)


class EvidenceRequirementTests(unittest.TestCase):
    def test_cluster_name_does_not_require_eks_for_coralogix_task(self):
        task = (
            "Compare SGP production PComp memory in hs-eks-prod-api-apse1 and "
            "hs-eks-prod2-api-apse1 by fleet using Coralogix range metrics."
        )
        self.assertEqual(required_evidence_providers(task, "coralogix"), {"coralogix"})

    def test_flag_discovery_does_not_establish_targeting(self):
        task = "Check the flag targeting for this device"
        required = required_evidence_providers(task, "launchdarkly")
        self.assertEqual(required, {"launchdarkly"})
        calls = [{"tool": "ld_list_flags", "output": "found"}]
        self.assertEqual(missing_evidence_providers(calls, required, task), required)
        calls.append({"tool": "ld_get_flag", "output": "flag configuration"})
        self.assertFalse(missing_evidence_providers(calls, required, task))

    def test_explicit_eks_request_is_required(self):
        task = (
            "Use EKS to inspect the live Kubernetes workload in the production cluster."
        )
        self.assertEqual(required_evidence_providers(task, "deployment"), {"eks"})

    def test_deployment_history_requires_a_harness_read(self):
        task = "Compare rollouts, deployed versions and deployment history from Nov 12 onward."
        required = required_evidence_providers(task, "deployment")
        self.assertEqual(required, {"harness"})
        self.assertEqual(
            missing_evidence_providers(
                [{"tool": "repository_search", "output": "pipeline yaml"}],
                required,
                task,
            ),
            {"harness"},
        )
        self.assertEqual(
            missing_evidence_providers(
                [{"tool": "harness_get", "output": "deployment execution"}],
                required,
                task,
            ),
            set(),
        )

    def test_live_deployed_version_requires_eks_but_not_harness(self):
        task = (
            'For the user\'s "auth gateway in pp" request, use inventory evidence to '
            "resolve the exact preprod EKS cluster/namespace/workload, then report the "
            "live deployed image/version and rollout/readiness state from EKS. "
            "Include workload/pod coverage and image-to-commit identity if available."
        )
        self.assertEqual(required_evidence_providers(task, "deployment"), {"eks"})

    def test_historical_image_and_previous_revision_do_not_require_current_cluster_state(
        self,
    ):
        query = "Check deployment history for the Kubernetes workload, including the deployed image/commit and prior revision."
        self.assertEqual(required_evidence_providers(query, "deployment"), {"harness"})

    def test_current_deployed_version_wording_does_not_imply_harness(self):
        task = "What is the current deployed version and readiness of this workload?"
        self.assertEqual(required_evidence_providers(task, "deployment"), {"eks"})

    def test_live_state_and_explicit_history_require_both_sources(self):
        task = "Check the live deployed version and compare it with deployment history."
        self.assertEqual(
            required_evidence_providers(task, "deployment"), {"eks", "harness"}
        )

    def test_a_concrete_provider_error_is_reported_as_blocked_not_missing_to_retry(
        self,
    ):
        calls = [
            {
                "tool": "local_harness_list_executions",
                "output": "Error: Harness API TLS certificate verification failed.",
            },
            {
                "tool": "harness_describe",
                "output": "MCP tool reported an error. Authentication required for harness.",
            },
        ]
        self.assertEqual(failed_evidence_providers(calls, {"harness"}), {"harness"})
        self.assertEqual(
            missing_evidence_providers(calls, {"harness"}, "deployment history"),
            {"harness"},
        )

    def test_deployment_chronology_requires_harness_even_without_history_keyword(self):
        task = "Establish deployment/version chronology from Nov 12 through today."
        self.assertEqual(required_evidence_providers(task, "deployment"), {"harness"})

    def test_memory_task_requires_a_promql_query_not_metric_discovery(self):
        task = "Measure the historical memory trend and replica count."
        required = required_evidence_providers(task, "coralogix")
        self.assertEqual(required, {"coralogix"})
        self.assertEqual(
            missing_evidence_providers(
                [
                    {
                        "tool": "coralogix_prod_search_relevant_metrics",
                        "output": "metric names",
                    }
                ],
                required,
                task,
            ),
            {"coralogix"},
        )
        self.assertEqual(
            missing_evidence_providers(
                [
                    {
                        "tool": "query_coralogix_prod_promql_instant",
                        "output": "current value",
                    }
                ],
                required,
                task,
            ),
            {"coralogix"},
        )
        self.assertEqual(
            missing_evidence_providers(
                [
                    {
                        "tool": "query_coralogix_prod_promql_range",
                        "output": "time series",
                    }
                ],
                required,
                task,
            ),
            set(),
        )
