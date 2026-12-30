"""D-LOCK: the images install only what is locked. Each requirements.lock pins every package, direct
or not, with the hashes of its files; requirements.txt says which ones are ours, extras included."""
import re
from importlib import metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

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


LINUX = {'sys_platform': 'linux', 'platform_system': 'Linux', 'os_name': 'posix', 'platform_machine': 'x86_64'}
WINDOWS = {'sys_platform': 'win32', 'platform_system': 'Windows', 'os_name': 'nt', 'platform_machine': 'AMD64'}


def needs(package: str, extras, platforms) -> set[str]:
    """What the installed package declares it needs, with those extras, on Python 3.12 and 3.13."""
    found = set()
    for requirement in map(Requirement, metadata.requires(package) or []):
        for platform in platforms:
            for python in ('3.12', '3.13'):
                environment = {**platform, 'python_version': python, 'python_full_version': f'{python}.0', 'implementation_name': 'cpython', 'platform_python_implementation': 'CPython'}
                if requirement.marker is None or any(requirement.marker.evaluate({**environment, 'extra': extra}) for extra in ('', *extras)):
                    found.add(canonicalize_name(requirement.name))
    return found


def extras_problems(source: str, lock: str) -> list[str]:
    """The extras asked for against the packages of the lock (which does not write the extras)."""
    locked, problems = pins(lock), []
    parents = {}
    for entry in re.split(r'^(?=[A-Za-z0-9])', lock, flags=re.M)[1:]:
        name = canonicalize_name(re.match(r'[A-Za-z0-9._-]+', entry)[0])
        parents[name] = {canonicalize_name(p) for p in re.findall(r'^    #(?: via)? +([A-Za-z0-9][A-Za-z0-9._-]*)$', entry, re.M) if p != 'via'}
    for asked in (Requirement(line.split('#')[0]) for line in source.splitlines() if line.split('#')[0].strip()):
        name = canonicalize_name(asked.name)
        try: installed = metadata.version(name)
        except metadata.PackageNotFoundError: installed = None
        if installed != pins(source)[name]:  # another service's: its metadata is not here
            if asked.extras: problems.append(f'{asked}: cannot check its extras, {installed or "nothing"} is installed')
            continue
        unknown = {canonicalize_name(e) for e in asked.extras} - {canonicalize_name(e) for e in metadata.metadata(name).get_all('Provides-Extra') or []}
        problems += [f'{name} has no extra {extra}' for extra in sorted(unknown)]
        problems += [f'{asked}: {package} is not in the lock' for package in sorted(needs(name, asked.extras, [LINUX]) - set(locked))]
        children = {package for package, above in parents.items() if name in above}
        problems += [f'{asked}: {package} is in the lock for an extra nobody asks for' for package in sorted(children - needs(name, asked.extras, [LINUX, WINDOWS]))]
    return problems


@pytest.mark.parametrize('service', ['backend', 'sync'])
def test_the_lock_has_the_packages_of_the_extras_asked_for(service):
    source, lock = ((REPO_DIR / service / name).read_text(encoding='utf-8') for name in ('requirements.txt', 'requirements.lock'))
    assert '[' in source and extras_problems(source, lock) == []


@pytest.mark.parametrize('before, after, problem', [
    ('httpx==', 'httpx[http2]==', 'h2 is not in the lock'), ('uvicorn[standard]==', 'uvicorn==', 'watchfiles is in the lock for an extra nobody asks for'),
    ('psycopg[binary]==', 'psycopg==', 'psycopg-binary is in the lock'), ('httpx==', 'httpx[nothing]==', 'has no extra nothing')])
def test_a_change_of_extras_without_a_new_lock_is_noticed(before, after, problem):
    source, lock = ((REPO_DIR / 'backend' / name).read_text(encoding='utf-8') for name in ('requirements.txt', 'requirements.lock'))
    assert before in source
    assert any(problem in found for found in extras_problems(source.replace(before, after), lock))


@pytest.mark.parametrize('service, command', [('backend', 'pip install --no-cache-dir --require-hashes -r requirements.lock'),
                                              ('sync', 'pip install --no-cache-dir --require-hashes -r requirements.lock'), ('frontend', 'npm ci')])
def test_the_images_install_only_what_is_locked(service, command):
    installs = re.findall(r'^RUN (.*install.*|npm ci.*)$', (REPO_DIR / service / 'Dockerfile').read_text(encoding='utf-8'), re.M)
    assert installs == [command]
