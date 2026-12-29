"""D-LOCK: the images install only what is locked. Each requirements.lock pins every package, direct
or not, with the hashes of its files; requirements.txt says which ones are ours, extras included."""
import re
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[2]


def pins(text: str) -> dict[str, str]:
    """{normalised name: version}, without extras nor markers."""
    found = re.findall(r'^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;\\]+)', text, re.M)
    return {re.sub(r'[-_.]+', '-', name).lower(): version for name, version in found}


@pytest.mark.parametrize('service', ['backend', 'sync'])
def test_the_lock_pins_what_the_service_asks_for_with_hashes(service):
    source = (REPO_DIR / service / 'requirements.txt').read_text(encoding='utf-8')
    asked = pins(source)
    assert len(asked) == len([line for line in source.splitlines() if line.split('#')[0].strip()]), 'every line of requirements.txt fixes its version with =='
    lock = (REPO_DIR / service / 'requirements.lock').read_text(encoding='utf-8')
    locked = pins(lock)
    assert asked and asked == {name: locked.get(name) for name in asked}, 'requirements.txt changed: regenerate requirements.lock (README, Dependencias)'
    ours = re.findall(r'^([A-Za-z0-9._-]+)[^\n]*(?:\n +--hash[^\n]*)+\n    # via(?:\n    #  +[^\n]*)*?\s+(?:#\s+)?-r ', lock, re.M)
    assert {re.sub(r'[-_.]+', '-', name).lower() for name in ours} == set(asked), 'a package no longer asked for is still in the lock'
    entries = re.split(r'^(?=[A-Za-z0-9])', lock, flags=re.M)[1:]
    assert len(entries) == len(locked) > len(asked) and all('--hash=sha256:' in entry for entry in entries)


@pytest.mark.parametrize('service, command', [('backend', 'pip install --no-cache-dir --require-hashes -r requirements.lock'),
                                              ('sync', 'pip install --no-cache-dir --require-hashes -r requirements.lock'), ('frontend', 'npm ci')])
def test_the_images_install_only_what_is_locked(service, command):
    installs = re.findall(r'^RUN (.*install.*|npm ci.*)$', (REPO_DIR / service / 'Dockerfile').read_text(encoding='utf-8'), re.M)
    assert installs == [command]
