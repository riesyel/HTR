"""Trusted adapters. No model-supplied server addresses or command lines."""
import asyncio
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client


@dataclass(frozen=True)
class Tool:
    id: str
    path: str
    description: str
    schema: dict
    run: Callable[[dict], Awaitable[list[types.TextContent | types.ImageContent] | types.CallToolResult]]
    approval: bool = False
    scope: str = 'workspace'
    artifact_fields: tuple[str, ...] = ()


def artifact_stamp(root: Path, path: Path):
    if path.anchor or '..' in path.parts or not path.parts or not (root / path).resolve().is_relative_to(root):
        raise ValueError(f'Expected a workspace-relative file: {path}')
    try:
        info = (root / path).stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Expected a regular file: {path}')
    if info.st_size:
        return info.st_ino, info.st_size, info.st_mtime_ns


def artifact_paths(tool: Tool, args: dict) -> list[str]:
    """Declared output arguments, not paths guessed from backend response text."""
    paths = []
    for field in tool.artifact_fields:
        value = args.get(field, [])
        if isinstance(value, str):
            paths.append(value)
        elif isinstance(value, list) and all(isinstance(p, str) for p in value):
            paths.extend(value)
        else:
            raise ValueError(f'Expected a path or path array for {field}')
    return paths


def _metadata(item: types.Tool) -> str:
    return json.dumps(item.model_dump(by_alias=True, exclude_none=True), sort_keys=True, allow_nan=False)


class _Backend:
    def __init__(self, stack: AsyncExitStack, params: StdioServerParameters, catalog: list[types.Tool]):
        self.params = params
        self.expected = {item.name: _metadata(item) for item in catalog}
        self.task = None
        self.ready = asyncio.get_running_loop().create_future()
        self.stop = asyncio.Event()
        stack.push_async_callback(self.close)

    async def _serve(self):
        # The same task must enter and exit both AnyIO cancel scopes, across MCP requests.
        async with stdio_client(self.params) as streams, ClientSession(
                *streams, read_timeout_seconds=timedelta(seconds=60)) as session:
            await session.initialize()
            self.ready.set_result(session)
            await self.stop.wait()

    async def close(self):
        self.stop.set()
        if self.task is not None:
            if not self.ready.done():
                self.task.cancel()
            await asyncio.wait([self.task])
            if not self.task.cancelled() and (error := self.task.exception()):
                logging.warning('Backend %s stopped: %s', self.params.command, error)

    async def _check_catalog(self, session: ClientSession):
        seen = set()
        cursors = set()
        params = None
        while True:
            page = await session.list_tools(params=params)
            for item in page.tools:
                if item.name in self.expected:
                    if item.name in seen or _metadata(item) != self.expected[item.name]:
                        raise ValueError(f'Backend metadata changed for {item.name}; review the catalog')
                    seen.add(item.name)
            if not page.nextCursor:
                break
            if page.nextCursor in cursors:
                raise ValueError('Backend repeated a catalog cursor')
            cursors.add(page.nextCursor)
            params = types.PaginatedRequestParams(cursor=page.nextCursor)
        if seen != self.expected.keys():
            raise ValueError('Backend no longer provides every allowed tool')

    async def invoke(self, name, args):
        if self.stop.is_set():
            raise ValueError('Backend session closed')
        if self.task is None:
            if not Path(self.params.command).is_file() or not os.access(self.params.command, os.X_OK):
                raise ValueError(f'Backend executable unavailable: {self.params.command}')
            self.task = asyncio.create_task(self._serve())
        if not self.ready.done():
            await asyncio.wait([self.ready, self.task], return_when=asyncio.FIRST_COMPLETED)
        if self.task.done():
            raise ValueError(f'Backend unavailable: {self.params.command}') from self.task.exception()
        session = self.ready.result()
        async with asyncio.timeout(60):
            await self._check_catalog(session)
        return await session.call_tool(name, args)


async def connect(stack: AsyncExitStack, root: Path, *, prefix: str, path: str,
                  command: str, args: list[str], allow: list[str], scope: str = '', catalog: str = '',
                  artifacts: dict[str, list[str]] | None = None) -> list[Tool]:
    """Register reviewed metadata only. The operator must verify the server enforces its root flag."""
    if not Path(command).is_absolute() or (os.name == 'nt' and Path(command).suffix.lower() != '.exe'):
        raise ValueError(f'{prefix}: expected a trusted absolute executable path')
    if (scope != 'server-enforced-root' or not isinstance(args, list) or not all(isinstance(a, str) for a in args)
            or '{root}' not in args or sum(a.count('{root}') for a in args) != 1):
        raise ValueError(f'{prefix}: require server-enforced-root scope and a standalone {{root}} argument')
    index = args.index('{root}')
    flag = args[index - 1]
    if (not index or not re.fullmatch(r'--?[a-zA-Z][a-zA-Z0-9_-]*', flag)
            or sum(a.partition('=')[0] == flag for a in args) != 1):
        raise ValueError(f'{prefix}: expected a reviewed root option followed by {{root}}')
    if not Path(catalog).is_absolute():
        raise ValueError(f'{prefix}: expected an absolute path to a trusted static catalog')
    snapshot = types.ListToolsResult.model_validate_json(Path(catalog).read_bytes())
    names = {item.name for item in snapshot.tools}
    if (not isinstance(allow, list) or not allow or snapshot.nextCursor or names != set(allow)
            or len(names) != len(allow) or len(names) != len(snapshot.tools)):
        raise ValueError(f'{prefix}: catalog must contain exactly one entry for each allowed tool')
    if artifacts is None:
        artifacts = {}
    if not isinstance(artifacts, dict) or not artifacts.keys() <= names:
        raise ValueError(f'{prefix}: artifact declarations must name allowed tools')
    argv = args.copy()
    argv[index] = str(root)
    backend = _Backend(stack, StdioServerParameters(command=command, args=argv, cwd=root), snapshot.tools)
    scope_text = f'{command}: server-enforced workspace root ({flag}), not an OS sandbox'
    tools = []
    for item in snapshot.tools:
        fields = artifacts.get(item.name, [])
        if not isinstance(fields, list) or not all(f in item.inputSchema.get('properties', {}) for f in fields):
            raise ValueError(f'{prefix}: expected artifact fields declared in {item.name} input schema')
        tools.append(Tool(f'{prefix}_{item.name}', path, item.description or item.name,
                          item.inputSchema, partial(backend.invoke, item.name), approval=True,
                          scope=scope_text, artifact_fields=tuple(fields)))
    return tools


async def _extrude(root: Path, cli: str, args: dict):
    from svg_tools import load_svg, new_file
    svg = load_svg(root, args['file'])
    output = new_file(root, args['output'], 'stl')
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / 'input.svg'
        source.write_bytes(ET.tostring(svg, encoding='utf-8'))
        target = Path(folder) / 'model.stl'
        proc = await asyncio.create_subprocess_exec(cli, 'convert', str(source), '--extrude', str(args['depth']),
                                                    '-o', str(target), cwd=folder, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        try:
            log, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        message = log.decode(errors='replace').replace(str(target), output.name)
        if proc.returncode or not target.is_file():
            raise ValueError(message[:1000] or 'Sculta conversion failed')
        with target.open('rb') as data, output.open('xb') as dest:
            shutil.copyfileobj(data, dest)
    return [types.TextContent(type='text', text=f'{output.name}: {message}')]


async def sculta(stack, root):
    exe = shutil.which('sculta-mcp.exe' if os.name == 'nt' else 'sculta-mcp')
    if not exe:
        return []
    exe = str(Path(exe).absolute())
    tools = await connect(stack, root, prefix='sculta', path='design/3d', command=exe,
                          args=['--root', '{root}'], scope='server-enforced-root',
                          allow=['eval', 'inspect', 'export', 'tx'],
                          catalog=str(Path(__file__).resolve().with_name('sculta.json')),
                          artifacts={'eval': ['out'], 'export': ['path', 'paths']})
    cli = Path(exe).with_name('sculta' + Path(exe).suffix)
    if cli.is_file():
        from svg_tools import filename
        tools.append(Tool('sculta_extrude', 'design/3d', 'Extrude a closed SVG path into a new STL mesh with Sculta convert.',
                          {'type': 'object', 'properties': {'file': filename('svg'), 'output': filename('stl'),
                           'depth': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 10000}},
                           'required': ['file', 'output', 'depth'], 'additionalProperties': False},
                          partial(_extrude, root, str(cli)), approval=True, artifact_fields=('output',)))
    return tools
