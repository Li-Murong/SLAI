import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from maintenance_agent.config import DEFAULT_TEXT_PROVIDER, load_provider
from maintenance_agent.providers.vision import Vision


class ModelConfigTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.apis = Path(root.name) / "APIs"
        self.apis.mkdir()
        env = patch.dict(os.environ, {}, clear=True)
        catalog_root = patch("maintenance_agent.config.ROOT", self.apis.parent)
        env.start()
        self.addCleanup(env.stop)
        catalog_root.start()
        self.addCleanup(catalog_root.stop)

    def test_default_roles_use_separate_existing_local_keys(self):
        (self.apis / "deepseek API key.txt").write_text("test-deepseek", encoding="utf-8")
        (self.apis / "OPENAI API key.txt").write_text("test-openai", encoding="utf-8")
        text = load_provider(DEFAULT_TEXT_PROVIDER)
        vision = Vision.configured()
        self.assertEqual((text.name, text.key), ("deepseek", "test-deepseek"))
        self.assertEqual((vision.model, vision.key), ("gpt-4.1-mini", "test-openai"))

    def test_dedicated_vision_key_overrides_the_shared_openai_key(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "shared", "SLAI_VISION_API_KEY": "vision-only"}):
            self.assertEqual(Vision.configured().key, "vision-only")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "shared"}):
            self.assertEqual(Vision.configured().key, "shared")

    def test_custom_endpoint_requires_explicit_vision_key(self):
        endpoint = "https://vision.example/v1/responses"
        with patch.dict(os.environ, {"OPENAI_API_KEY": "shared", "SLAI_VISION_ENDPOINT": endpoint}):
            with self.assertRaisesRegex(ValueError, "SLAI_VISION_API_KEY"):
                Vision.configured()
            with patch.dict(os.environ, {"SLAI_VISION_API_KEY": "vision-only"}):
                vision = Vision.configured()
                self.assertEqual((vision.endpoint, vision.key), (endpoint, "vision-only"))

    def test_missing_openai_key_keeps_local_image_uploads_available(self):
        self.assertIsNone(Vision.configured())

    def test_demo_does_not_automatically_enable_vision_with_shared_key(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "shared"}):
            self.assertIsNone(Vision.configured(allow_shared_key=False))
            with patch.dict(os.environ, {"SLAI_VISION_API_KEY": "vision-only"}):
                self.assertEqual(Vision.configured(allow_shared_key=False).key, "vision-only")
