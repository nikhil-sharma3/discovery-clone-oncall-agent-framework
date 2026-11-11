"""Bounded repository evidence backed by real MCP tools and request-local files."""
from __future__ import annotations

import base64
import json
import re
import threading
from typing import Any

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context

_ROLES = ['pcomp', 'gql_router', 'layout_service', 'auth_services', 'deployment', 'launchdarkly', 'core']
_ERRORS = ('error:', 'tool error', 'mcp tool reported an error', 'tool execution failed')


class FileRead(BaseModel):
    repo: str
    path: str
    ref: str = 'HEAD'
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    pattern: str = Field(default='', description='Optional literal term; return matching lines with context instead of a blind range.')


class ReadFiles(BaseModel):
    files: list[FileRead] = Field(min_length=1, max_length=6)


class SearchCode(BaseModel):
    repo: str
    query: str = Field(min_length=1, max_length=200, description='Literal symbol or phrase, not regex or GitHub qualifiers.')
    path: str = Field(default='', description='Directory or file prefix; use wiki for repository LLM wiki pages.')


def _repo(value: str) -> str:
    value = value.removeprefix('https://').removeprefix('github.com/').removeprefix('hotstar/').strip('/')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', value):
        raise ValueError('Use a repository name or github.com/hotstar/<repository>.')
    return value


def _file_text(raw: str) -> tuple[str, str]:
    match = re.match(r'successfully downloaded text file \(SHA: ([0-9a-f]+)\)\n', raw)
    if match:
        return raw[match.end():], match.group(1)
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get('type') == 'file' and isinstance(data.get('content'), str):
            body = data['content']
            if data.get('encoding') == 'base64':
                body = base64.b64decode(body).decode('utf-8')
            return body, str(data.get('sha', ''))
    except (ValueError, UnicodeError):
        pass
    raise ValueError('GitHub response was not a complete text file; do not treat a listing or truncated response as file evidence.')


def create_repository_tools(mcp_tools: list[ToolDef]) -> list[ToolDef]:
    remote = {tool.name: tool for tool in mcp_tools}
    if not remote.get('github_get_file_contents') and not remote.get('sourcebot_read_file'):
        return []

    def call(name: str, args: dict, *, file_summary: bool = False) -> str:
        tool = remote.get(name)
        if tool is None:
            return f'Error: {name} is unavailable'
        result = tool.invoke(args)
        ctx = current_request_context.get()
        summary = result
        if file_summary and not result.lower().startswith(_ERRORS):
            summary = f'Fetched file through GitHub MCP ({len(result)} characters); full file cached privately. Selected content is returned by the repository evidence tools.'
        ctx.tool_calls_log.append({'tool': name, 'input': args, 'output': summary, 'internal': True})
        return result

    def fetch_file(repo: str, path: str, ref: str) -> tuple[str, str]:
        state = current_request_context.get().request_state
        cache = state.setdefault('_repository_files', {})
        failures = state.setdefault('_repository_file_errors', {})
        lock = state.setdefault('_repository_files_lock', threading.RLock())
        key = (_repo(repo), path, ref)
        with lock:
            if key in cache:
                return cache[key]
            if key in failures:
                raise ValueError(f'Previously unavailable in this investigation: {failures[key]}')
            args = {'owner': 'hotstar', 'repo': key[0], 'path': path}
            if re.fullmatch('[0-9a-fA-F]{40}', ref):
                args['sha'] = ref
            elif ref != 'HEAD':
                args['ref'] = ref
            raw = call('github_get_file_contents', args, file_summary=True)
            try:
                if raw.lower().startswith(_ERRORS):
                    raise ValueError(raw[:400])
                cache[key] = _file_text(raw)
            except ValueError as error:
                failures[key] = str(error)
                raise
            return cache[key]

    def read_files(files: list[Any]) -> str:
        state = current_request_context.get().request_state
        cache = state.setdefault('_repository_files', {})
        results = []
        for value in files:
            item = FileRead.model_validate(value)
            repo = _repo(item.repo)
            key = (repo, item.path, item.ref)
            cached = key in cache
            try:
                body, sha = fetch_file(repo, item.path, item.ref)
            except ValueError as error:
                fallback = call('sourcebot_read_file', {'repo': f'github.com/hotstar/{repo}', 'path': item.path, 'ref': item.ref, 'offset': item.start_line, 'limit': min(120, max(1, (item.end_line or item.start_line+119)-item.start_line+1))})
                results.append(f'{repo}/{item.path}: GitHub unavailable: {error}\nSourcebot fallback (partial):\n{fallback[:7000]}')
                continue
            lines = body.splitlines()
            if item.pattern:
                matches = [i for i, line in enumerate(lines) if item.pattern.lower() in line.lower()]
                indices = sorted({j for i in matches[:8] for j in range(max(0, i-5), min(len(lines), i+9))})
            else:
                indices = list(range(item.start_line-1, min(len(lines), item.end_line or item.start_line+119, item.start_line+119)))
            selected = indices[:120]
            excerpt = '\n'.join(f'{i+1}: {lines[i]}' for i in selected)
            results.append(f'Repo: hotstar/{repo}\nPath: {item.path}\nRef: {item.ref}; file SHA: {sha}; cached: {cached}\nURL: https://github.com/hotstar/{repo}/blob/{item.ref}/{item.path}\nFile has {len(lines)} lines, fully cached for this investigation.\n{excerpt or "No matching lines."}\n' + ('Excerpt shortened; refine pattern or request another range from cache.' if len(indices)>120 or len(excerpt)>7000 else ''))
            results[-1] = results[-1][:8000]
        return '\n\n---\n\n'.join(results)

    def search(repo: str, query: str, path: str = '') -> str:
        repo = _repo(repo)
        query = query.strip()
        if not query:
            raise ValueError('Use a nonempty literal search term.')
        path = path.strip()
        while path.startswith('./'):
            path = path[2:]
        path = '' if path in {'', '.'} else path.rstrip('/')
        if path and not re.fullmatch(r'[A-Za-z0-9_./-]+', path):
            raise ValueError('Use a repository-relative directory or file path.')
        state = current_request_context.get().request_state
        # Current full-file evidence wins over either search index.
        cached_hits = []
        for (cached_repo, filename, ref), (body, sha) in state.get('_repository_files', {}).items():
            if cached_repo != repo or ref != 'HEAD' or (path and not filename.startswith(path)):
                continue
            if not path.startswith('wiki') and (filename.startswith('wiki/') or '/wiki/' in filename):
                continue
            matches = [(i, line) for i, line in enumerate(body.splitlines(), 1) if query.casefold() in line.casefold()]
            if matches:
                cached_hits.append(f'{filename} (cached GitHub file SHA {sha}, ref {ref}):\n' + '\n'.join(f'{i}: {line}' for i, line in matches[:12]))
        if cached_hits:
            return ('Existing GitHub file evidence; zero new provider calls. Read these cached files for context.\n' + '\n\n'.join(cached_hits))[:7000]
        searches = state.setdefault('_repository_searches', {})
        key = (repo, query.casefold(), path)
        if key in searches:
            return searches[key]
        # Build the scope ourselves; never send path:. or rely on model qualifiers.
        q = f'{json.dumps(query, ensure_ascii=False)} repo:hotstar/{repo}'
        if path:
            q += ' path:' + path
        primary = call('github_search_code', {'query': q, 'perPage': 5, 'fields': ['name', 'path', 'sha']})
        try:
            data = json.loads(primary)
            items = data.get('items', []) if isinstance(data, dict) else data
            usable = isinstance(items, list) and any(isinstance(item, dict) and isinstance(item.get('path'), str) and item['path'] for item in items)
        except (ValueError, TypeError):
            usable = False
        if usable and not primary.lower().startswith(_ERRORS):
            result = ('GitHub MCP search identified files:\n' + primary[:6000]
                      + '\nUse repository_read_files to inspect them; partial search results with usable paths do not require another provider.')
        elif remote.get('sourcebot_grep') is not None:
            args = {'repo': f'github.com/hotstar/{repo}', 'pattern': re.escape(query), 'limit': 20}
            if path:
                args['path'] = path
            fallback = call('sourcebot_grep', args)
            result = ('GitHub search returned no usable paths; Sourcebot fallback executed.\n'
                      + 'GitHub:\n' + primary[:2000] + '\nSourcebot:\n' + fallback[:4500]
                      + '\nRead discovered files with repository_read_files. Do not repeat this search; narrow the term/path for a different question.')
        else:
            result = 'GitHub MCP search:\n' + primary[:6000] + '\nNo Sourcebot fallback is configured. Refine the search or read known files directly.'
        searches[key] = result
        return result

    from src.agents.tools.llm_wiki_context import create_wiki_context_tool

    return [
        create_wiki_context_tool(fetch_file),
        ToolDef(name='repository_read_files', description='Preferred code/wiki reader. Batch up to six known paths. Fetches full files with GitHub MCP once per request and returns numbered excerpts. Overlapping ranges and pattern searches reuse cached files across agents. Use repository_wiki_context for task-specific LLM Wiki routing; read targeted source only for unresolved details. No directory listings.', args_schema=ReadFiles, func=read_files, agent_roles=_ROLES),
        ToolDef(name='repository_search', description='Preferred scoped code or LLM-wiki search. Supply a precise literal symbol/phrase and optional path=wiki. Reuses cached implementation evidence first. Searches GitHub first; uses Sourcebot only when GitHub is unavailable or returns no usable file paths. Repeated searches reuse request-local results. Returns paths; batch-read relevant files next.', args_schema=SearchCode, func=search, agent_roles=_ROLES),
    ]
