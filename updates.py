"""Dependency update notifications for LabLoom.

This module only *notifies*: it compares the versions installed in the
running image against the latest releases on PyPI and reports what is
available. It never installs, upgrades, or changes anything. Updating a
dependency means editing requirements.txt and rebuilding the image by hand.

Checks are cached for CHECK_INTERVAL seconds so the dashboard never hits
PyPI on every poll. A failed check keeps the last good results instead of
breaking the dashboard.
"""
import json
import re
import urllib.error
import urllib.request
from importlib import metadata
from pathlib import Path
from threading import Lock
from time import time

CHECK_INTERVAL = 24 * 3600  # seconds between automatic PyPI checks
TIMEOUT = 10
CACHE = {'checked_at': 0.0, 'packages': None, 'error': None}
LOCK = Lock()
CHECKING = False


def parse_requirements(text):
    """Parse requirements.txt lines into (name, specifier) pairs."""
    requirements = []
    for line in text.splitlines():
        line = line.split('#', 1)[0].strip()
        if not line or line.startswith('-'):
            continue
        match = re.match(r'^([A-Za-z0-9_.-]+)\s*(.*)$', line)
        if match:
            requirements.append((match.group(1), match.group(2).strip()))
    return requirements


def load_requirements(path=None):
    return parse_requirements((Path(path) if path else Path(__file__).parent / 'requirements.txt').read_text())


def version_key(value):
    """Sortable key for dotted numeric versions; non-numeric tails sort last."""
    parts = []
    for chunk in re.split(r'[.\-+]', str(value or '')):
        parts.append((0, int(chunk)) if chunk.isdigit() else (1, chunk))
    return tuple(parts)


def satisfies(version, specifier):
    """Check a version against the simple specifiers used in requirements.txt."""
    if not specifier:
        return True
    for clause in specifier.split(','):
        clause = clause.strip()
        match = re.match(r'^(===?|!=|>=|<=|>|<|~=)?\s*([^\s,]+)$', clause)
        if not match:
            return False
        operator, wanted = match.groups()
        if operator in (None, '=='):
            if version_key(version) != version_key(wanted):
                return False
        elif operator == '!=':
            if version_key(version) == version_key(wanted):
                return False
        elif operator == '>=':
            if version_key(version) < version_key(wanted):
                return False
        elif operator == '<=':
            if version_key(version) > version_key(wanted):
                return False
        elif operator == '>':
            if version_key(version) <= version_key(wanted):
                return False
        elif operator == '<':
            if version_key(version) >= version_key(wanted):
                return False
        elif operator == '~=':
            # ~=X.Y means >=X.Y and <X+1 (the last given component may bump).
            if version_key(version) < version_key(wanted) or version_key(version) >= version_key(wanted.split('.')[0] + '.0'):
                return False
    return True


def installed_version(name):
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def fetch_latest(name, opener=None):
    """Return the latest published version of a package from PyPI."""
    request = urllib.request.Request(
        f'https://pypi.org/pypi/{name}/json',
        headers={'Accept': 'application/json', 'User-Agent': 'LabLoom'})
    try:
        with (opener or urllib.request.urlopen)(request, timeout=TIMEOUT) as response:
            data = json.loads(response.read())
    except (OSError, urllib.error.URLError, ValueError) as error:
        raise ValueError(f'PyPI did not answer for {name}: {type(error).__name__}.') from error
    version = (data.get('info') or {}).get('version')
    if not version:
        raise ValueError(f'PyPI returned no version for {name}.')
    return str(version)


def assess(name, specifier, installed, latest):
    if installed is None:
        status = 'not_installed'
    elif latest and version_key(latest) > version_key(installed):
        status = 'available' if satisfies(latest, specifier) else 'out_of_range'
    else:
        status = 'current'
    return {'name': name, 'requirement': specifier or '', 'installed': installed,
            'latest': latest, 'status': status,
            'url': f'https://pypi.org/project/{name}/'}


def check(force=False, requirements=None, fetcher=None):
    """Return cached results unless forced or older than CHECK_INTERVAL."""
    global CHECKING
    with LOCK:
        if not force and CACHE['packages'] is not None and time() - CACHE['checked_at'] < CHECK_INTERVAL:
            return _snapshot()
        if CHECKING:
            return _snapshot()
        CHECKING = True
    try:
        packages = []
        errors = []
        for name, specifier in (requirements if requirements is not None else load_requirements()):
            try:
                packages.append(assess(name, specifier, installed_version(name),
                                       (fetcher or fetch_latest)(name)))
            except ValueError as error:
                errors.append(str(error))
        with LOCK:
            CACHE['checked_at'] = time()
            if packages:
                CACHE['packages'] = packages
            if errors:
                CACHE['error'] = errors[0]  # keep last good packages, but surface the failure
            elif packages:
                CACHE['error'] = None
            elif CACHE['packages'] is None:
                CACHE['error'] = 'No dependencies could be checked.'
            return _snapshot()
    finally:
        with LOCK:
            CHECKING = False


def _snapshot():
    packages = CACHE['packages']
    return {'checked_at': CACHE['checked_at'] or None,
            'packages': packages or [],
            'error': CACHE['error'],
            'has_update': bool(packages) and any(item['status'] in ('available', 'out_of_range') for item in packages)}


def visible_updates(packages, dismissed):
    """Packages worth notifying about, minus those dismissed at this version.

    ``dismissed`` maps package name -> the latest version the user dismissed.
    A package reappears when PyPI reports a newer version than dismissed.
    """
    return [item for item in packages
            if item['status'] in ('available', 'out_of_range')
            and dismissed.get(item['name']) != item['latest']]
