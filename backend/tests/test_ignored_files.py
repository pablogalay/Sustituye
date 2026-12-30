"""Keys, encrypted backups and copies with personal data never enter an image nor the repository."""
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[2]
PATTERNS = {'**/*.key', '**/*.age', '**/copia*.json', '**/backup-*.json', '**/informe-ensayo-*.md'}


@pytest.mark.parametrize('path', ['backend/.dockerignore', 'sync/.dockerignore', 'frontend/.dockerignore', '.gitignore'])
def test_keys_and_copies_are_ignored(path):
    lines = [line.strip() for line in (REPO_DIR / path).read_text(encoding='utf-8').splitlines()]
    assert PATTERNS <= set(lines)
    last = max(lines.index(pattern) for pattern in PATTERNS)
    assert not [line for line in lines[last:] if line.startswith('!')], 'a later exception could bring them back'


@pytest.mark.parametrize('service', ['backend', 'sync', 'frontend'])
def test_no_image_receives_an_env_file(service):
    lines = (REPO_DIR / service / '.dockerignore').read_text(encoding='utf-8').splitlines()
    assert '**/.env*' in lines
