#!/usr/bin/env python
import argparse
import base64
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

HTTP_TIMEOUT = 30
GIT_TIMEOUT = 15 * 60

try:
    import tomllib
except ModuleNotFoundError:
    print('Python 3.11+ is required (tomllib is missing).', file=sys.stderr)
    sys.exit(2)


@dataclass(frozen=True)
class Target:
    raw: str
    kind: str
    owner: str
    repo: Optional[str]
    token: Optional[str]


def configure_logging(level: str) -> None:
    normalized = level.strip().upper()
    allowed = {'INFO': logging.INFO, 'WARN': logging.WARNING, 'ERROR': logging.ERROR}
    if normalized not in allowed:
        raise ValueError(f'Unsupported log level: {level}. Allowed: INFO, WARN, ERROR')

    logging.basicConfig(
        level=allowed[normalized],
        stream=sys.stderr,
        format='%(asctime)s %(levelname)s %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )


def load_config(path: Path) -> dict:
    with path.open('rb') as f:
        return tomllib.load(f)


def parse_target(raw: str, token: Optional[str]) -> Target:
    value = raw.strip()
    if not value:
        raise ValueError('Empty target value is not allowed.')

    parts = value.split('/')
    if len(parts) == 1:
        owner = parts[0]
        return Target(raw=value, kind='owner', owner=owner, repo=None, token=token)
    if len(parts) == 2 and parts[0] and parts[1]:
        owner, repo = parts
        return Target(raw=value, kind='repo', owner=owner, repo=repo, token=token)

    raise ValueError(
        f'Invalid target format: {value}. Expected OWNER, or OWNER/REPO'
    )


def parse_targets(config: dict) -> List[Target]:
    items = config.get('sources')
    if not isinstance(items, list) or not items:
        raise ValueError('Config must contain non-empty array: sources')

    targets: List[Target] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f'sources[{index}] must be table/object')
        if 'target' not in item:
            raise ValueError(f'sources[{index}] must contain "target"')
        if not isinstance(item['target'], str):
            raise ValueError(f'sources[{index}].target must be string')
        token = item.get('token')
        if token is not None and not isinstance(token, str):
            raise ValueError(f'sources[{index}].token must be string')
        targets.append(parse_target(item['target'], token))

    return targets


def github_request(url: str, token: Optional[str]) -> Tuple[List[dict], Optional[str]]:
    req = urllib.request.Request(url)
    req.add_header('Accept', 'application/vnd.github+json')
    req.add_header('X-GitHub-Api-Version', '2022-11-28')
    req.add_header('User-Agent', 'github-mirror-script')
    if token:
        req.add_header('Authorization', f'Bearer {token}')

    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read()
            links = resp.headers.get('Link', '')
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode('utf-8', errors='replace')
        raise RuntimeError(f'GitHub API error {exc.code} for {url}: {payload}') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f'Network error for {url}: {exc}') from exc

    data = json.loads(body.decode('utf-8'))
    if not isinstance(data, list):
        raise RuntimeError(f'Unexpected API payload for {url}: expected list')
    return data, parse_next_link(links)


def parse_next_link(link_header: str) -> Optional[str]:
    if not link_header:
        return None
    for part in link_header.split(','):
        piece = part.strip()
        if 'rel="next"' in piece:
            start = piece.find('<')
            end = piece.find('>')
            if start != -1 and end != -1 and start < end:
                return piece[start + 1 : end]
    return None


def list_owner_repos(
    owner: str, token: Optional[str], ignore_forks: bool
) -> List[Tuple[str, str, str]]:
    repos: List[Tuple[str, str, str]] = []

    owner_type = detect_owner_type(owner, token)
    if owner_type == 'org':
        base_url = f'https://api.github.com/orgs/{urllib.parse.quote(owner)}/repos?per_page=100&type=all'
    else:
        base_url = f'https://api.github.com/users/{urllib.parse.quote(owner)}/repos?per_page=100&type=owner'

    next_url: Optional[str] = base_url
    while next_url:
        page, next_url = github_request(next_url, token)
        for repo in page:
            full_name = repo.get('full_name')
            clone_url = repo.get('clone_url')
            repo_name = repo.get('name')
            owner_name = repo.get('owner', {}).get('login')
            is_fork = repo.get('fork')
            if ignore_forks and is_fork is True:
                continue
            if all(isinstance(v, str) for v in [full_name, clone_url, repo_name, owner_name]):
                repos.append((owner_name, repo_name, clone_url))

    return repos


def detect_owner_type(owner: str, token: Optional[str]) -> str:
    url = f'https://api.github.com/users/{urllib.parse.quote(owner)}'
    req = urllib.request.Request(url)
    req.add_header('Accept', 'application/vnd.github+json')
    req.add_header('X-GitHub-Api-Version', '2022-11-28')
    req.add_header('User-Agent', 'github-mirror-script')
    if token:
        req.add_header('Authorization', f'Bearer {token}')

    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode('utf-8', errors='replace')
        raise RuntimeError(f'Failed to detect owner type for {owner}: {exc.code} {payload}') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f'Network error while reading owner {owner}: {exc}') from exc

    owner_type = data.get('type')
    if owner_type == 'Organization':
        return 'org'
    return 'user'


def get_repo(owner: str, repo: str, token: Optional[str]) -> Tuple[str, str, str, bool]:
    url = f'https://api.github.com/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}'
    req = urllib.request.Request(url)
    req.add_header('Accept', 'application/vnd.github+json')
    req.add_header('X-GitHub-Api-Version', '2022-11-28')
    req.add_header('User-Agent', 'github-mirror-script')
    if token:
        req.add_header('Authorization', f'Bearer {token}')

    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode('utf-8', errors='replace')
        raise RuntimeError(f'Failed to read repo {owner}/{repo}: {exc.code} {payload}') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f'Network error while reading repo {owner}/{repo}: {exc}') from exc

    clone_url = data.get('clone_url')
    owner_name = data.get('owner', {}).get('login')
    repo_name = data.get('name')
    is_fork = data.get('fork')
    if not all(isinstance(v, str) for v in [clone_url, owner_name, repo_name]):
        raise RuntimeError(f'Unexpected repo payload for {owner}/{repo}')
    if not isinstance(is_fork, bool):
        raise RuntimeError(f'Unexpected repo payload for {owner}/{repo}: missing fork flag')
    return owner_name, repo_name, clone_url, is_fork


def run_git(
    args: List[str], *, token: Optional[str] = None, capture_output: bool = False
) -> str:
    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'
    if token:
        # Pass credentials only to Git's HTTPS transport for this command.
        index = int(env.get('GIT_CONFIG_COUNT', '0'))
        auth = base64.b64encode(f'x-access-token:{token}'.encode()).decode('ascii')
        env[f'GIT_CONFIG_KEY_{index}'] = 'http.https://github.com/.extraHeader'
        env[f'GIT_CONFIG_VALUE_{index}'] = f'Authorization: Basic {auth}'
        env['GIT_CONFIG_COUNT'] = str(index + 1)

    command = ' '.join(args)
    logging.info('Running: %s', command)
    with subprocess.Popen(
        args, env=env, stdout=subprocess.PIPE if capture_output else None,
        text=True, start_new_session=True,
    ) as process:
        try:
            stdout, _ = process.communicate(timeout=GIT_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise RuntimeError(f'Git timed out after {GIT_TIMEOUT}s: {command}') from exc
        if process.returncode:
            raise RuntimeError(f'Git command failed ({process.returncode}): {command}')
    return stdout or ''


def sync_bare_repo(
    root_dir: Path, owner: str, repo: str, clone_url: str, token: Optional[str], prune: bool
) -> None:
    repo_dir = root_dir / 'github.com' / owner / repo
    repo_parent = repo_dir.parent
    repo_parent.mkdir(parents=True, exist_ok=True)

    if not repo_dir.exists():
        logging.info('Cloning mirror: %s/%s', owner, repo)
        with tempfile.TemporaryDirectory(prefix='.mirror-', dir=repo_parent) as temp_dir:
            staged_repo = Path(temp_dir) / 'repo.git'
            run_git(['git', 'clone', '--mirror', '--origin', 'origin', clone_url, str(staged_repo)],
                    token=token)
            staged_repo.rename(repo_dir)
        return

    if not (repo_dir / 'HEAD').exists():
        raise RuntimeError(f'Path exists but is not bare git repo: {repo_dir}')

    logging.info('Fetching mirror: %s/%s', owner, repo)
    git = ['git', '-C', str(repo_dir)]
    # Replace any credential-bearing origin left by an older version.
    run_git([*git, 'remote', 'set-url', 'origin', clone_url])
    prune_flag = '--prune' if prune else '--no-prune'
    run_git([*git, 'fetch', '--atomic', '--tags', prune_flag, 'origin', '+refs/*:refs/*'],
            token=token)

    remote_head = run_git([*git, 'ls-remote', '--symref', 'origin', 'HEAD'],
                          token=token, capture_output=True)
    for line in remote_head.splitlines():
        target, separator, name = line.partition('\t')
        if separator and name == 'HEAD' and target.startswith('ref: refs/heads/'):
            ref = target.removeprefix('ref: ')
            run_git([*git, 'show-ref', '--verify', '--quiet', ref])
            run_git([*git, 'symbolic-ref', 'HEAD', ref])
            break


def collect_repos(
    targets: Iterable[Target], ignore_forks: bool
) -> Dict[Tuple[str, str], Tuple[str, Optional[str]]]:
    repos: Dict[Tuple[str, str], Tuple[str, Optional[str]]] = {}
    for target in targets:
        if target.kind == 'repo' and target.repo:
            owner, repo, clone_url, is_fork = get_repo(target.owner, target.repo, target.token)
            if ignore_forks and is_fork:
                continue
            repos[(owner, repo)] = (clone_url, target.token)
            continue

        owner_repos = list_owner_repos(target.owner, target.token, ignore_forks)
        for owner, repo, clone_url in owner_repos:
            key = (owner, repo)
            if key not in repos or target.token:
                repos[key] = (clone_url, target.token)
    return repos


def main() -> int:
    parser = argparse.ArgumentParser(description='Mirror GitHub repositories as bare git repos.')
    parser.add_argument('config', help='Path to TOML config file')
    args = parser.parse_args()

    config_path = Path(args.config).expanduser().resolve()
    config = load_config(config_path)

    root_dir_raw = config.get('root_dir')
    if not isinstance(root_dir_raw, str) or not root_dir_raw.strip():
        raise ValueError('Config field root_dir must be a non-empty string')

    log_level = config.get('log_level', 'INFO')
    if not isinstance(log_level, str):
        raise ValueError('Config field log_level must be string')
    configure_logging(log_level)

    prune = config.get('prune', True)
    if not isinstance(prune, bool):
        raise ValueError('Config field prune must be boolean')

    ignore_forks = config.get('ignore_forks', True)
    if not isinstance(ignore_forks, bool):
        raise ValueError('Config field ignore_forks must be boolean')

    root_dir = Path(root_dir_raw).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    targets = parse_targets(config)
    logging.info('Parsed %d source targets', len(targets))

    repos = collect_repos(targets, ignore_forks)
    logging.info('Resolved %d repositories to sync', len(repos))

    failed: Set[str] = set()
    for (owner, repo), (clone_url, token) in sorted(repos.items()):
        try:
            sync_bare_repo(root_dir, owner, repo, clone_url, token, prune)
        except Exception as exc:  # pylint: disable=broad-except
            failed.add(f'{owner}/{repo}')
            logging.error('Failed to sync %s/%s: %s', owner, repo, exc)

    if failed:
        logging.error('Sync completed with failures: %d', len(failed))
        for item in sorted(failed):
            logging.error('Failed repo: %s', item)
        return 1

    logging.info('Sync completed successfully.')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:  # pylint: disable=broad-except
        logging.error('%s', exc)
        sys.exit(1)
