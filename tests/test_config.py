import unittest

from pipeline.config import IngestConfig


class BudgetTests(unittest.TestCase):
    def test_local_document_budget_includes_output_and_prompt_reservations(self):
        config = IngestConfig.model_validate({
            "providers": {"local": {"context_window": 12000, "max_output_tokens": 8000}},
            "prompt_reserve_tokens": 500,
        })
        self.assertEqual(config.shard_budget, 3500)

    def test_partial_astra_descriptor_preserves_ceiling(self):
        config = IngestConfig.model_validate({
            "provider": "astra",
            "providers": {"astra": {"model": "gpt-6.2-astra"}},
            "context_budget_tokens": 1000000,
        })
        self.assertEqual(config.shard_budget, 922000 - config.prompt_reserve_tokens)
