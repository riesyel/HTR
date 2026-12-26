"""One HTR session per stdio connection. The full and routed modes share execution policy."""
import argparse
import asyncio
import json
import re
import sys
import tomllib
from itertools import chain
from contextlib import AsyncExitStack
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from backends import Tool, artifact_paths, artifact_stamp, connect, sculta


def compact(value):
    return json.dumps(value, separators=(',', ':'), allow_nan=False)


def text(value):
    return [types.TextContent(type='text', text=compact(value))]


def definition(name, description, properties=None, required=()):
    return types.Tool(name=name, description=description, inputSchema={
        'type': 'object', 'properties': properties or {}, 'required': list(required), 'additionalProperties': False})


CORE = [definition('session_compact', 'Host control: clear inspected schemas after conversation compaction.'),
        definition('workspace_list', 'List local SVG, PNG and STL filenames.')]
ROUTED = {'tools_list', 'tools_search', 'tools_inspect', 'tools_execute'}
PAGE_SIZE = 12


def _validate(validator, args):
    errors = validator.iter_errors(args)
    error = next(errors, None)
    if error is None:
        return None
    message = f'{error.json_path}: {error.message[:250]}'
    # Use only constraints the validator actually applied, not inactive branches.
    missing = {}
    seen = set()
    for issue in chain((error,), errors):
        if issue.path or issue.validator not in ('required', 'dependentRequired'):
            raise ValueError(message)
        # A $ref and its sibling can share a path. Scan each rule object once.
        rule = id(issue.validator_value)
        if rule in seen:
            continue
        seen.add(rule)
        if issue.validator == 'required':
            keys = issue.validator_value
        else:
            keys = (key for trigger, fields in issue.validator_value.items() if trigger in args for key in fields)
        for key in keys:
            if key not in args:
                missing[key] = None
    return types.CallToolResult(isError=True, _meta={'missing_required': list(missing)},
                                content=[types.TextContent(type='text', text=message)])


class Router:
    def __init__(self, root: Path, tools: list[Tool], approve, *, full=False):
        self.root, self.approve, self.full = root, approve, full
        self.tools = {}
        self.validators = {}
        self.inspected = set()
        self.lock = asyncio.Lock()
        for tool in sorted(tools, key=lambda x: x.id):
            if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', tool.id) or tool.id in self.tools or tool.id in ROUTED | {d.name for d in CORE}:
                raise ValueError(f'Duplicate, invalid or reserved tool ID: {tool.id}')
            if not re.fullmatch(r'[a-z0-9_-]+/[a-z0-9_-]+', tool.path):
                raise ValueError(f'Expected category/subcategory: {tool.path}')
            Draft202012Validator.check_schema(tool.schema)
            self.validators[tool.id] = Draft202012Validator(tool.schema)
            self.tools[tool.id] = tool
        self.leaves = {}
        for tool in self.tools.values():
            self.leaves.setdefault(tool.path, []).append(tool)
        self.directory = sorted({path.split('/')[0] for path in self.leaves})
        self.definitions = self._definitions()
        self.controls = {d.name: Draft202012Validator(d.inputSchema)
                         for d in self.definitions if d.name not in self.tools}

    def _definitions(self):
        if self.full:
            return CORE + [types.Tool(name=t.id, description=t.description, inputSchema=t.schema) for t in self.tools.values()]
        string = {'type': 'string', 'minLength': 1, 'maxLength': 200}
        directory = ', '.join(sorted(self.leaves) if len(self.leaves) <= PAGE_SIZE else self.directory[:PAGE_SIZE])
        return CORE + [
            definition('tools_list', f'Browse paths or leaf tool summaries, 12 per page, offset starts at 0. Paths include: {directory}',
                       {'path': string, 'offset': {'type': 'integer', 'minimum': 0}}),
            definition('tools_search', 'Find tool IDs by keyword.', {'query': string}, ['query']),
            definition('tools_inspect', 'Get one schema by tool ID once per context.', {'id': string}, ['id']),
            definition('tools_execute', 'Call an inspected tool. Intent describes the task, not permission.',
                       {'id': string, 'arguments': {'type': 'object'},
                        'intent': {'type': 'string', 'enum': ['create', 'inspect', 'modify', 'fix', 'verify']}},
                       ['id', 'intent', 'arguments'])]

    def _page(self, path, offset):
        page = slice(offset, offset + PAGE_SIZE)
        if not path:
            return self.directory[page]
        if path in self.directory:
            return sorted(leaf for leaf in self.leaves if leaf.startswith(path + '/'))[page]
        if path not in self.leaves:
            raise ValueError('Unknown path. Use tools_list.')
        return [self._brief(t) for t in self.leaves[path][page]]

    @staticmethod
    def _brief(tool):
        return {'id': tool.id, 'path': tool.path, 'description': tool.description.splitlines()[0][:140],
                'approval': tool.approval}

    def _discover(self, name, args):
        if name == 'tools_list':
            return self._page(args.get('path'), args.get('offset', 0))
        if name == 'tools_search':
            query = args['query'].strip()
            words = set(re.findall(r'[a-z0-9]+', query.lower()))
            ranked = []
            for t in self.tools.values():
                fields = f'{t.id} {t.path} {t.description.splitlines()[0]}'.lower()
                score = len(words) + 1 if t.id == query else sum(word in fields for word in words)
                if score:
                    ranked.append((score, self._brief(t)))
            return [row for _, row in sorted(ranked, key=lambda x: -x[0])[:10]]
        tool = self._lookup(args['id'])
        if tool.id in self.inspected:
            return {'id': tool.id, 'status': 'already inspected; use tools_execute'}
        self.inspected.add(tool.id)
        return {'id': tool.id, 'path': tool.path, 'description': tool.description, 'schema': tool.schema,
                'approval': tool.approval}

    def _lookup(self, tool_id):
        if tool_id not in self.tools:
            raise ValueError('Unknown tool ID')
        return self.tools[tool_id]

    async def call(self, name, args):
        async with self.lock:
            if name in self.controls:
                if failure := _validate(self.controls[name], args):
                    return failure
            if name == 'session_compact':
                self.inspected.clear()
                return text({'cleared': True})
            if name == 'workspace_list':
                return text(sorted(p.name for p in self.root.iterdir() if p.suffix.lower() in {'.svg', '.png', '.stl'}
                                   and not p.is_symlink() and p.is_file()))
            if not self.full and name in ROUTED - {'tools_execute'}:
                return text(self._discover(name, args))
            if not self.full:
                if name != 'tools_execute':
                    raise ValueError('Use tools_execute')
                name, args = args['id'], args['arguments']
            outcome = 'rejected'
            try:
                t = self._lookup(name)
                if not self.full and name not in self.inspected:
                    raise ValueError('Inspect the current schema with tools_inspect first')
                payload = compact(args)
                if failure := _validate(self.validators[name], args):
                    return failure
                if t.approval and not await self.approve(t, payload):
                    return types.CallToolResult(isError=True, _meta={'denied': True}, content=[
                        types.TextContent(type='text', text='User approval required; request refused')])
                outcome = 'failed'
                paths = map(Path, artifact_paths(t, args))
                before = {path: artifact_stamp(self.root, path) for path in paths}
                result = await t.run(args)
                if not isinstance(result, types.CallToolResult):
                    result = types.CallToolResult(content=result)
                # Only the router can attest to artifacts and user decisions.
                meta = dict(result.meta or {})
                meta.pop('denied', None)
                meta.pop('missing_required', None)
                artifacts = []
                if not result.isError:
                    for path, previous in before.items():
                        if artifact_stamp(self.root, path) in (None, previous):
                            raise ValueError(f'Expected a new or updated nonempty workspace artifact: {path}')
                        artifacts.append(path.as_posix())
                    outcome = 'ok'
                meta['artifacts'] = artifacts
                result.meta = meta
                return result
            finally:
                print(compact({'tool': name, 'outcome': outcome}), file=sys.stderr, flush=True)


def build_server(root, tools, *, full=False):
    server = Server('htr')

    async def approve(tool, payload):
        ctx = server.request_context
        capabilities = ctx.session.client_params.capabilities
        if not capabilities or capabilities.elicitation is None:
            return False
        result = await ctx.session.elicit_form(
            f'Allow {tool.id}? Scope: {tool.scope}. Workspace: {root}. Arguments: {payload}',
            {'type': 'object', 'properties': {'approve': {'type': 'boolean'}}, 'required': ['approve']},
            related_request_id=ctx.request_id)
        return result.action == 'accept' and (result.content or {}).get('approve') is True

    router = Router(root, tools, approve, full=full)

    @server.list_tools()
    async def list_tools():
        return router.definitions

    # Validate controls and tools in the router so full and routed calls report the same missing keys.
    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        return await router.call(name, arguments)

    return server


async def serve(options):
    from svg_tools import tools as svg_tools
    root = options.root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Choose a private working directory')
    async with AsyncExitStack() as stack:
        tools = svg_tools(root) + await sculta(stack, root)
        if options.config:
            with options.config.open('rb') as file:
                for entry in tomllib.load(file)['backend']:
                    tools.extend(await connect(stack, root, **entry))
        server = build_server(root, tools, full=options.full)
        async with stdio_server() as streams:
            await server.run(*streams, server.create_initialization_options())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='Dedicated working directory, not the project root')
    parser.add_argument('--config', type=Path, help='Trusted TOML registrations for additional stdio backends')
    parser.add_argument('--full', action='store_true', help='Benchmark with all schemas visible instead of routing')
    asyncio.run(serve(parser.parse_args()))
