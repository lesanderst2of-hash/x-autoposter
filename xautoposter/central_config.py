"""Validated, credential-free desired configuration for the central worker.

Secrets stay in server environment files. Applying a configuration writes a
private, atomic snapshot; a database receipt is recorded only after readback.
"""

import copy
import json
import math
import os
from pathlib import Path
import re
import tempfile

PLATFORMS = ('x', 'zhihu', 'xiaohongshu', 'bilibili')
SECRET_NAMES = {'tikhub': 'TIKHUB_API_KEY', 'gemini': 'GEMINI_API_KEY', 'buffer': 'BUFFER_API_KEY'}
DEFAULT_CONFIG = {
    'postbox': {'enabled': False, 'auto_accept': False, 'cleanup_after_upload': True,
        'interval_seconds': 60, 'max_weighted_length': 280},
    'tikhub': {'enabled': False, 'interval_seconds': 1800, 'timeout_seconds': 30,
        'concurrency': 1, 'platforms': {name: {'enabled': False, 'mode': 'search',
            'query': '', 'options': {}, 'max_pages': 1, 'max_items': 20,
            'max_calls': 1, 'cost_micros_per_call': 0} for name in PLATFORMS}},
    'gemini': {'enabled': False, 'text_model': '', 'audit_model': '', 'image_model': '',
        'max_output_tokens': 2048, 'timeout_seconds': 45, 'temperature': 0.7,
        'rates': {}, 'max_weighted_length': 280, 'max_hashtags': 3,
        'min_hashtags': 1, 'style': '用中文解释热点，区分事实与推测，避免夸大。'},
    'automation': {'mode': 'manual_review', 'inventory_low': 3, 'inventory_high': 10,
                   'publication_scope': 'all'},
    'budget': {'daily_micros': 0, 'monthly_micros': 0, 'per_call_micros': 0},
    'secret_refs': SECRET_NAMES,
}
FORBIDDEN_KEY = re.compile(r'(?:secret|password|authorization|cookie|api.?key|access.?token|refresh.?token)', re.I)
UNSAFE_VALUE = re.compile(r'(?:Bearer\s+\S+|-----BEGIN .*PRIVATE KEY|(?:postgres(?:ql)?|mysql)://)', re.I)


class ConfigError(ValueError):
    pass


def safe_json(value, *, limit=32768):
    """Reject credential fields and unbounded provider payloads before persistence."""
    def check(item, depth=0):
        if depth > 6:
            raise ConfigError('invalid_configuration')
        if isinstance(item, dict):
            if len(item) > 64:
                raise ConfigError('invalid_configuration')
            for key, child in item.items():
                if not isinstance(key, str) or len(key) > 80 or (FORBIDDEN_KEY.search(key) and key != 'secret_refs'):
                    raise ConfigError('configuration_contains_secret')
                check(child, depth + 1)
        elif isinstance(item, list):
            if len(item) > 100:
                raise ConfigError('invalid_configuration')
            for child in item:
                check(child, depth + 1)
        elif isinstance(item, str):
            if len(item) > 4096 or UNSAFE_VALUE.search(item) or '\x00' in item:
                raise ConfigError('configuration_contains_secret')
        elif item is not None and type(item) not in (int, float, bool):
            raise ConfigError('invalid_configuration')
        elif type(item) is float and not math.isfinite(item):
            raise ConfigError('invalid_configuration')
    check(value)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if len(raw.encode()) > limit:
        raise ConfigError('invalid_configuration')
    return json.loads(raw)


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ConfigError('invalid_configuration')


def validate_config(value):
    value = safe_json(value)
    if not isinstance(value, dict) or set(value) - set(DEFAULT_CONFIG) - {'schedule'}:
        raise ConfigError('invalid_configuration')
    result = copy.deepcopy(DEFAULT_CONFIG)
    for section in ('postbox', 'tikhub', 'gemini', 'automation', 'budget'):
        supplied = value.get(section, {})
        if not isinstance(supplied, dict) or set(supplied) - set(result[section]):
            raise ConfigError('invalid_configuration')
        result[section].update(supplied)
    postbox = result['postbox']
    if any(type(postbox[key]) is not bool for key in ('enabled', 'auto_accept', 'cleanup_after_upload')):
        raise ConfigError('invalid_configuration')
    integer(postbox['interval_seconds'], 60, 86400)
    integer(postbox['max_weighted_length'], 1, 280)
    tikhub, gemini, automation, budget = (result[k] for k in ('tikhub', 'gemini', 'automation', 'budget'))
    if type(tikhub['enabled']) is not bool or type(gemini['enabled']) is not bool:
        raise ConfigError('invalid_configuration')
    integer(tikhub['interval_seconds'], 60, 86400)
    integer(tikhub['timeout_seconds'], 5, 120)
    integer(tikhub['concurrency'], 1, 4)
    if not isinstance(tikhub['platforms'], dict) or set(tikhub['platforms']) - set(PLATFORMS):
        raise ConfigError('invalid_configuration')
    platforms = {}
    for name in PLATFORMS:
        settings = copy.deepcopy(DEFAULT_CONFIG['tikhub']['platforms'][name])
        supplied = tikhub['platforms'].get(name, {})
        if not isinstance(supplied, dict) or set(supplied) - set(settings):
            raise ConfigError('invalid_configuration')
        settings.update(supplied)
        if type(settings['enabled']) is not bool or settings['mode'] not in ('search', 'hot', 'popular', 'trends'):
            raise ConfigError('invalid_configuration')
        if not isinstance(settings['query'], str) or len(settings['query']) > 200:
            raise ConfigError('invalid_configuration')
        if not isinstance(settings['options'], dict):
            raise ConfigError('invalid_configuration')
        integer(settings['max_pages'], 1, 5)
        integer(settings['max_items'], 1, 100)
        integer(settings['max_calls'], 1, 10)
        integer(settings['cost_micros_per_call'], 0, 100_000_000)
        platforms[name] = settings
    tikhub['platforms'] = platforms
    if postbox['enabled'] and (tikhub['enabled'] or gemini['enabled']
            or any(platform['enabled'] for platform in platforms.values())):
        raise ConfigError('invalid_configuration')
    for key in ('text_model', 'audit_model', 'image_model'):
        if not isinstance(gemini[key], str) or gemini[key] and not re.fullmatch(r'[A-Za-z0-9._/-]{1,120}', gemini[key]):
            raise ConfigError('invalid_configuration')
    integer(gemini['max_output_tokens'], 128, 16384)
    integer(gemini['timeout_seconds'], 5, 120)
    integer(gemini['max_weighted_length'], 100, 25000)
    integer(gemini['min_hashtags'], 0, 5)
    integer(gemini['max_hashtags'], gemini['min_hashtags'], 5)
    if (type(gemini['temperature']) not in (int, float) or not 0 <= gemini['temperature'] <= 2
            or not isinstance(gemini['style'], str) or len(gemini['style']) > 2000
            or not isinstance(gemini['rates'], dict)):
        raise ConfigError('invalid_configuration')
    if automation['mode'] not in ('manual', 'manual_review', 'auto_approved_inventory'):
        raise ConfigError('invalid_configuration')
    if automation['publication_scope'] not in ('all', 'studio_only'):
        raise ConfigError('invalid_configuration')
    integer(automation['inventory_low'], 0, 100)
    integer(automation['inventory_high'], automation['inventory_low'], 1000)
    for amount in budget.values():
        integer(amount, 0, 1_000_000_000_000)
    if value.get('secret_refs', SECRET_NAMES) != SECRET_NAMES:
        raise ConfigError('invalid_configuration')
    if 'schedule' in value:
        if not isinstance(value['schedule'], dict):
            raise ConfigError('invalid_configuration')
        result['schedule'] = value['schedule']
    return result


def credential_state(environ=None):
    environ = os.environ if environ is None else environ
    return {name: {'reference': reference, 'configured': bool(environ.get(reference))}
            for name, reference in SECRET_NAMES.items()}


def write_applied_snapshot(path, value, version):
    """No environment values are copied; atomically replace a private local file."""
    value = validate_config(value)
    integer(version, 1, 2_147_483_647)
    target = Path(path)
    if target.is_symlink() or any(parent.is_symlink() for parent in target.parents):
        raise ConfigError('invalid_configuration_path')
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = json.dumps({'version': version, 'configuration': value}, ensure_ascii=False, sort_keys=True).encode()
    descriptor, temporary = tempfile.mkstemp(prefix='.central-config-', dir=target.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if Path(temporary).read_bytes() != raw:
            raise ConfigError('configuration_readback_failed')
        os.replace(temporary, target)
        if target.read_bytes() != raw:
            raise ConfigError('configuration_readback_failed')
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()
    return value
