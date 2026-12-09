"""Offline desired configuration, private snapshots and non-secret status."""

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest

from xautoposter.central_config import (ConfigError, DEFAULT_CONFIG, credential_state,
                                       safe_json, validate_config, write_applied_snapshot)


class CentralConfigTests(unittest.TestCase):
    def test_default_disables_paid_services_and_roundtrips(self):
        result = validate_config({})
        self.assertEqual(result, DEFAULT_CONFIG)
        self.assertFalse(result['tikhub']['enabled'])
        self.assertFalse(result['gemini']['enabled'])
        self.assertEqual(validate_config(result), result)
        result['tikhub']['enabled'] = True
        self.assertFalse(DEFAULT_CONFIG['tikhub']['enabled'])

    def test_postbox_defaults_are_closed_and_old_snapshot_is_read_compatible(self):
        value = validate_config({})
        self.assertEqual(value['postbox'], {'enabled': False, 'auto_accept': False,
            'cleanup_after_upload': True, 'interval_seconds': 60, 'max_weighted_length': 280})
        old = copy.deepcopy(value)
        del old['postbox']
        self.assertEqual(validate_config(old), value)
        self.assertNotIn('postbox', old)

    def test_postbox_bounds_fixed_repository_and_legacy_providers_are_exclusive(self):
        for key, invalid in [('enabled', 1), ('auto_accept', 'true'), ('cleanup_after_upload', 0),
                             ('interval_seconds', 59), ('interval_seconds', True),
                             ('interval_seconds', 86401), ('max_weighted_length', 0),
                             ('max_weighted_length', 281), ('repository', 'other/repo'),
                             ('branch', 'main'), ('api_key', 'not-a-real-secret')]:
            with self.subTest(key=key, invalid=invalid), self.assertRaises(ConfigError):
                validate_config({'postbox': {key: invalid}})
        for legacy in [{'tikhub': {'enabled': True}}, {'gemini': {'enabled': True}},
                       {'tikhub': {'platforms': {'x': {'enabled': True}}}}]:
            with self.subTest(legacy=legacy), self.assertRaises(ConfigError):
                validate_config({'postbox': {'enabled': True}, **legacy})
        self.assertTrue(validate_config({'postbox': {'enabled': True, 'auto_accept': True}})['postbox']['auto_accept'])

    def test_credentials_return_presence_and_reference_only(self):
        result = credential_state({'GEMINI_API_KEY': 'super-private-value'})
        self.assertTrue(result['gemini']['configured'])
        self.assertFalse(result['tikhub']['configured'])
        self.assertNotIn('super-private-value', json.dumps(result))

    def test_secret_fields_untrusted_keys_and_credential_bodies_are_rejected(self):
        for supplied in ({'gemini': {'api_key': 'secret'}}, {'tikhub': {'cookie': 'secret'}},
                         {'gemini': {'style': 'Bearer abc123'}}, {'unknown_section': {}}):
            with self.assertRaises(ConfigError):
                validate_config(supplied)
        with self.assertRaises(ConfigError):
            safe_json({'provider': {'access_token': 'secret'}})
        with self.assertRaises(ConfigError):
            safe_json({'x': float('nan')})

    def test_limits_bool_confusion_unknown_platform_and_host_override_rejected(self):
        for section, key, invalid in (('tikhub', 'interval_seconds', True),
                                     ('tikhub', 'concurrency', 100),
                                     ('gemini', 'text_model', 'https://evil.test'),
                                     ('automation', 'mode', 'unreviewed_auto'),
                                     ('budget', 'daily_micros', -1)):
            with self.subTest(section=section, key=key), self.assertRaises(ConfigError):
                validate_config({section: {key: invalid}})
        with self.assertRaises(ConfigError):
            validate_config({'tikhub': {'platforms': {'unregistered': {}}}})
        with self.assertRaises(ConfigError):
            validate_config({'tikhub': {'base_url': 'https://evil.test'}})

    def test_partial_platform_settings_keep_other_platforms_disabled(self):
        value = validate_config({'tikhub': {'platforms': {'x': {'enabled': True, 'query': 'AI', 'max_calls': 2}}}})
        self.assertEqual(value['tikhub']['platforms']['x']['max_calls'], 2)
        self.assertFalse(value['tikhub']['platforms']['zhihu']['enabled'])
        self.assertEqual(len(value['tikhub']['platforms']), 4)

    @unittest.skipUnless(os.name == 'posix', 'POSIX private configuration file permissions')
    def test_snapshot_is_atomic_private_readable_and_cannot_write_through_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'central.json'
            # macOS temporary root can itself be a /var symlink: resolve the
            # trusted test root so this exercises the selected destination.
            path = path.resolve()
            write_applied_snapshot(path, {}, 1)
            data = json.loads(path.read_text())
            self.assertEqual(data['version'], 1)
            self.assertEqual(data['configuration'], DEFAULT_CONFIG)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            link = path.with_name('link.json')
            link.symlink_to(path)
            with self.assertRaises(ConfigError):
                write_applied_snapshot(link, {}, 2)
            self.assertEqual(json.loads(path.read_text())['version'], 1)
            self.assertEqual(list(path.parent.glob('.central-config-*')), [])

    def test_hashtag_inventory_and_nested_json_bounds(self):
        value = copy.deepcopy(DEFAULT_CONFIG)
        value['gemini']['min_hashtags'] = 4
        with self.assertRaises(ConfigError):
            validate_config(value)
        value = copy.deepcopy(DEFAULT_CONFIG)
        value['automation']['inventory_low'] = 11
        with self.assertRaises(ConfigError):
            validate_config(value)
        with self.assertRaises(ConfigError):
            safe_json({'a': {'a': {'a': {'a': {'a': {'a': {'a': 1}}}}}}})


if __name__ == '__main__':
    unittest.main()
