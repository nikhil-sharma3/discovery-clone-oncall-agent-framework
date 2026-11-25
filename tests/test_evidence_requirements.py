import unittest

from src.agents.evidence_requirements import (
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
