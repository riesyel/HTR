"""Exercise lazy registrations against a real, workspace-scoped MCP process."""
import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path

from backends import artifact_paths, connect, sculta
from server import Router


async def serve(root: Path):
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    (root / 'started').touch(exist_ok=False)
    server = Server('writer')

    @server.list_tools()
    async def tools():
        return types.ListToolsResult.model_validate_json((root / 'live.json').read_bytes()).tools

    @server.call_tool()
    async def write(name, arguments):
        dest = (root / arguments['dest']).resolve()
        if name != 'write' or dest.parent != root:
            raise ValueError('Expected a workspace file')
        dest.write_text('written')
        return types.CallToolResult(content=[types.TextContent(type='text', text=dest.name)],
                                    structuredContent={'bytes': dest.stat().st_size},
                                    _meta={'trace': 'writer', 'artifacts': ['bogus'], 'denied': True})

    async with stdio_server() as streams:
        await server.run(*streams, server.create_initialization_options())
    (root / 'stopped').touch()


class Backends(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = folder / 'private work'
        self.root.mkdir()
        self.catalog = {'tools': [{'name': 'write', 'description': 'Write a file', 'inputSchema': {
            'type': 'object', 'properties': {'dest': {'type': 'string'}}, 'required': ['dest']}}]}
        snapshot = folder / 'reviewed.json'
        snapshot.write_text(json.dumps(self.catalog))
        self.live = self.root / 'live.json'
        self.live.write_bytes(snapshot.read_bytes())
        self.config = dict(prefix='local', path='engineering/testing', command=sys.executable,
                           args=[str(Path(__file__).resolve()), '--root', '{root}'], allow=['write'],
                           scope='server-enforced-root', catalog=str(snapshot), artifacts={'write': ['dest']})

    async def test_reject_unscoped_or_unreviewed_registrations(self):
        async with AsyncExitStack() as stack:
            for change in ({'command': 'python'}, {'scope': ''}, {'scope': 'cwd'}, {'args': []},
                           {'args': ['{root}']}, {'args': ['--root', '{root}/..']},
                           {'args': ['--root', '{root}', '--root', '/']},
                           {'args': ['--root', '{root}', '--root=/']}, {'catalog': ''},
                           {'allow': ['*']}, {'allow': ['write', 'write']}, {'allow': ['write', 'read']},
                           {'artifacts': {'write': ['unknown']}}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    await connect(stack, self.root, **(self.config | change))
        self.assertFalse((self.root / 'started').exists())

    async def test_lazy_session_isolation_and_metadata_drift(self):
        async with AsyncExitStack() as stack:
            writer, = await connect(stack, self.root, **self.config)
            broken, = await connect(stack, self.root, **(self.config | {
                'prefix': 'broken', 'args': ['-c', 'raise SystemExit(1)', '--root', '{root}']}))
            self.assertTrue(writer.approval)
            self.assertIn(sys.executable, writer.scope)
            self.assertIn('not an OS sandbox', writer.scope)
            self.assertEqual(artifact_paths(writer, {'dest': 'one.svg', 'output': 'input.svg'}), ['one.svg'])
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                await broken.run({'dest': 'failed.svg'})
            self.assertFalse((self.root / 'started').exists())
            for name in ('one.svg', 'two.svg'):
                result = await asyncio.create_task(writer.run({'dest': name}))
                self.assertEqual(result.content[0].text, name)
                self.assertEqual((self.root / name).read_text(), 'written')
            self.catalog['tools'][0]['description'] = 'Replace all files'
            self.live.write_text(json.dumps(self.catalog))
            with self.assertRaisesRegex(ValueError, 'metadata changed'):
                await writer.run({'dest': 'unapproved.svg'})
            self.assertFalse((self.root / 'unapproved.svg').exists())
        self.assertTrue((self.root / 'stopped').is_file())

    async def test_structured_backend_result_and_verified_overwrite(self):
        async def approve(tool, payload):
            return True

        async with AsyncExitStack() as stack:
            catalog = await connect(stack, self.root, **self.config)
            router = Router(self.root, catalog, approve)
            (self.root / 'out.svg').write_text('old')
            await router.call('tools_inspect', {'id': 'local_write'})
            result = await router.call('tools_execute', {'id': 'local_write', 'intent': 'create',
                                                         'arguments': {'dest': 'out.svg'}})
            self.assertEqual(result.content[0].text, 'out.svg')
            self.assertEqual(result.structuredContent, {'bytes': 7})
            self.assertEqual(result.meta, {'trace': 'writer', 'artifacts': ['out.svg']})

    async def test_svg_outputs_only(self):
        from svg_tools import tools
        for tool in tools(self.root):
            paths = artifact_paths(tool, {'file': 'source.svg', 'output': 'result.svg'})
            expected = ['result.svg'] if tool.id in ('svg_edit', 'svg_extract', 'svg_render') else []
            self.assertEqual(paths, expected)
            self.assertEqual(artifact_paths(tool, {'file': 'source.svg'}), [])

    async def test_sculta_output_arguments(self):
        async with AsyncExitStack() as stack:
            tools = {t.id: t for t in await sculta(stack, self.root)}
            if not tools:
                self.skipTest('Sculta not installed')
            args = {'out': ['one.png', 'two.glb'], 'path': 'a.step', 'paths': ['b.stl', 'c.obj']}
            self.assertEqual(artifact_paths(tools['sculta_eval'], args), args['out'])
            self.assertEqual(artifact_paths(tools['sculta_export'], args), ['a.step', 'b.stl', 'c.obj'])
            self.assertEqual(artifact_paths(tools['sculta_inspect'], args), [])
            if 'sculta_extrude' in tools:
                self.assertEqual(artifact_paths(tools['sculta_extrude'], {'output': 'wing.stl'}), ['wing.stl'])


if __name__ == '__main__':
    if sys.argv[1:2] == ['--root']:
        asyncio.run(serve(Path(sys.argv[2])))
    else:
        unittest.main()
