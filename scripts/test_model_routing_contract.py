"""Every caller-facing model name routes to the GLM coding plan; paid DeepSeek flash is only the fallback."""
import unittest
from pathlib import Path
import yaml


class ModelRoutingContract(unittest.TestCase):
    def test_mypc_uses_an_immutable_image_and_effective_drop_params(self):
        root = Path(__file__).resolve().parents[1]
        inventory = yaml.safe_load((root / 'inventories/mypc/group_vars/mypc.yml').read_text())
        self.assertRegex(inventory['litellm_image'], r'/berriai/litellm@sha256:[a-f0-9]{64}$')
        self.assertEqual(inventory['litellm_published_ports'], ['127.0.0.1:4000:4000'])
        config = yaml.safe_load((root / 'roles/infra-bootstrap/templates/litellm-config.yaml.j2').read_text())
        self.assertIs(config['litellm_settings']['drop_params'], True)
        self.assertNotIn('drop_params', config.get('general_settings', {}))

    def test_every_alias_uses_glm_first_and_deepseek_flash_only_as_fallback(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / 'roles/infra-bootstrap/templates/litellm-config.yaml.j2').read_text()
        config = yaml.safe_load(text)
        models = {item['model_name']: item['litellm_params'] for item in config['model_list']}
        for alias in ['glm-5.3-flash', 'glm-5', 'glm-5.1', 'deepseek-chat', 'deepseek-v4-flash-vision-exp', 'multimodal-vision', 'deepseek-flash']:
            self.assertEqual(models[alias]['model'], 'openai/glm-5.3-flash')
            self.assertEqual(models[alias]['api_base'], 'https://open.bigmodel.cn/api/coding/paas/v4')
            self.assertEqual(models[alias]['api_key'], 'os.environ/ZAI_API_KEY')
        self.assertEqual(models['dpsk-flash-fallback']['model'], 'openai/deepseek-flash')
        self.assertEqual(models['dpsk-flash-fallback']['api_base'], 'https://api.deepseek.com')
        self.assertEqual(models['dpsk-flash-fallback']['api_key'], 'os.environ/DEEPSEEK_API_KEY')
        self.assertEqual(text.count('api.deepseek.com'), 1)
        router = config['router_settings']
        callers = [name for name in models if name != 'dpsk-flash-fallback']
        self.assertEqual(router['fallbacks'], [{name: ['dpsk-flash-fallback']} for name in callers])
        self.assertIs(router['disable_cooldowns'], True)
        self.assertEqual(router['retry_policy'], {'RateLimitErrorRetries': 1})
        self.assertEqual(router['num_retries'], 1)

    def test_paid_fallback_has_budget_and_positive_token_prices(self):
        root = Path(__file__).resolve().parents[1]
        config = yaml.safe_load((root / 'roles/infra-bootstrap/templates/litellm-config.yaml.j2').read_text())
        fallback = next(item for item in config['model_list'] if item['model_name'] == 'dpsk-flash-fallback')
        params = fallback['litellm_params']
        self.assertIn('max_budget', params)
        self.assertGreater(params['max_budget'], 0)
        self.assertIn('budget_duration', params)
        self.assertTrue(params['budget_duration'])
        self.assertIn('model_info', fallback)
        model_info = fallback.get('model_info', {})
        for field in ['input_cost_per_token', 'output_cost_per_token', 'cache_read_input_token_cost']:
            with self.subTest(field=field):
                price = model_info.get(field)
                self.assertIsNotNone(price)
                if price is not None:
                    self.assertGreater(price, 0)

    def test_employee_aliases_think_at_low_by_default(self):
        # issue 2152 supersedes the effort default; thinking remains enabled.
        config = yaml.safe_load((Path(__file__).resolve().parents[1] / 'roles/infra-bootstrap/templates/litellm-config.yaml.j2').read_text())
        models = {item['model_name']: item['litellm_params'] for item in config['model_list']}
        for alias in ['glm-5.3-flash', 'glm-5', 'glm-5.1', 'deepseek-chat', 'deepseek-v4-flash-vision-exp', 'multimodal-vision', 'deepseek-flash', 'dpsk-flash-fallback']:
            self.assertEqual(models[alias]['extra_body'], {'thinking': {'type': 'enabled'}, 'reasoning_effort': 'low'})

    def test_silence_is_bounded_separately_from_the_total_budget(self):
        # 2026-09-29: timeout 600 alone let a hung GLM stream hold a turn for 21 minutes.
        config = yaml.safe_load((Path(__file__).resolve().parents[1] / 'roles/infra-bootstrap/templates/litellm-config.yaml.j2').read_text())
        router = config['router_settings']
        self.assertEqual(router['timeout'], 600)
        self.assertLessEqual(router['stream_timeout'], 120)
        self.assertLess(router['stream_timeout'], router['timeout'])

if __name__ == '__main__':
    unittest.main()
