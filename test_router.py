"""Exercise the public MCP boundary, including the installed Sculta backend when available."""
import json
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from server import Router
from svg_tools import tools

HERE = Path(__file__).resolve().parent


@asynccontextmanager
async def session(root, approve=None, full=False):
    args = [str(HERE / 'server.py'), '--root', str(root)]
    if full:
        args.append('--full')
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as streams:
        async with ClientSession(*streams, elicitation_callback=approve) as client:
            await client.initialize()
            yield client


class Routing(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'bird.svg'
        self.source.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="80">'
                               '<path d="M5 5 L85 5 L50 65 Z" fill="red"/></svg>')

    async def test_session_isolation_and_policy(self):
        args = {'file': 'bird.svg', 'selector': 'path:1', 'output': 'wing.svg'}
        call = {'id': 'svg_extract', 'intent': 'create', 'arguments': args}
        async with session(self.root) as client:
            async def read(name, params):
                result = await client.call_tool(name, params)
                self.assertFalse(result.isError, result.content)
                return json.loads(result.content[0].text)

            self.assertIn('design', await read('tools_list', {}))
            self.assertIn('design/2d', await read('tools_list', {'path': 'design'}))
            entries = await read('tools_list', {'path': 'design/2d'})
            self.assertTrue(all('schema' not in e and e['path'] == 'design/2d' for e in entries))
            search = await read('tools_search', {'query': 'extract'})
            self.assertIn('svg_extract', [t['id'] for t in search])
            self.assertNotIn('schema', search[0])
            self.assertTrue((await client.call_tool('tools_execute', call)).isError)
            self.assertTrue((await client.call_tool('tools_inspect', {'path': 'missing'})).isError)
            self.assertTrue((await client.call_tool('tools_inspect', {'path': 'design'})).isError)
            request = {'id': 'svg_extract'}
            inspected = await read('tools_inspect', request)
            self.assertIn('schema', inspected)
            self.assertNotIn('schema', await read('tools_inspect', request))
            self.assertTrue((await client.call_tool('svg_extract', args)).isError)
            missing = await client.call_tool('tools_execute', {'id': 'svg_extract', 'arguments': args})
            self.assertEqual(missing.meta['missing_required'], ['intent'])
            denied = await client.call_tool('tools_execute', call)
            self.assertTrue(denied.isError)
            self.assertIn('approval', denied.content[0].text)
            await read('session_compact', {})
            expired = await client.call_tool('tools_execute', call)
            self.assertTrue(expired.isError)
            self.assertIn('tools_inspect', expired.content[0].text)
            self.assertEqual(inspected, await read('tools_inspect', request))
            self.assertIn('approval', (await client.call_tool('tools_execute', call)).content[0].text)
        async with session(self.root, full=True) as client:
            self.assertTrue((await client.call_tool('svg_extract', args)).isError)
            self.assertTrue((await client.call_tool('tools_execute', call)).isError)
            await client.call_tool('session_compact', {})
            measured = await client.call_tool('svg_measure', {'file': 'bird.svg', 'selector': 'path:1'})
            self.assertFalse(measured.isError, measured.content)
        self.assertFalse((self.root / 'wing.svg').exists())

    async def test_exact_id_beats_more_than_ten_keyword_matches(self):
        measure = next(t for t in tools(self.root) if t.id == 'svg_measure')
        catalog = [replace(measure, id=f'other_{i}_svg_measure') for i in range(12)]
        router = Router(self.root, [*catalog, measure], None)
        result = await router.call('tools_search', {'query': 'svg_measure'})
        matches = json.loads(result[0].text)
        self.assertEqual(matches[0]['id'], 'svg_measure')
        self.assertEqual(len(matches), 10)

    async def test_paged_tools_stay_cached_until_session_reset(self):
        measure = next(t for t in tools(self.root) if t.id == 'svg_measure')
        catalog = [replace(measure, id=f'measure_{i:02}') for i in range(13)]
        router = Router(self.root, catalog, None)

        async def read(name, **kwargs):
            return json.loads((await router.call(name, kwargs))[0].text)

        page = await read('tools_list', path='design/2d')
        last = await read('tools_list', path='design/2d', offset=12)
        self.assertEqual([row['id'] for row in page + last], [t.id for t in catalog])
        self.assertEqual([row['id'] for row in last], ['measure_12'])
        self.assertNotIn(last[0], page)
        for t in catalog:
            self.assertIn('schema', await read('tools_inspect', id=t.id))
        other = Router(self.root, catalog, None)
        args = {'id': catalog[0].id, 'intent': 'inspect', 'arguments': {'file': 'bird.svg', 'selector': 'path:1'}}
        with self.assertRaisesRegex(ValueError, 'tools_inspect'):
            await other.call('tools_execute', args)
        await other.call('tools_inspect', {'id': catalog[0].id})
        for _ in range(2):
            await router.call('tools_execute', args)
        self.assertNotIn('schema', await read('tools_inspect', id=catalog[0].id))
        await read('session_compact')
        await read('session_compact')
        for t in catalog:
            with self.assertRaisesRegex(ValueError, 'tools_inspect'):
                await router.call('tools_execute', dict(args, id=t.id))
        await other.call('tools_execute', args)
        self.assertIn('schema', await read('tools_inspect', id=catalog[0].id))
        await router.call('tools_execute', args)
        with self.assertRaisesRegex(ValueError, 'tools_inspect'):
            await router.call('tools_execute', dict(args, id=catalog[1].id))

    async def test_approval_for_each_valid_call(self):
        decisions = []

        async def approve(ctx, params):
            decisions.append(params.message)
            return types.ElicitResult(action='accept', content={'approve': True})

        async with session(self.root, approve) as client:
            async def invoke(name, args):
                intent = 'inspect' if name == 'sculta_inspect' else 'create'
                return await client.call_tool('tools_execute', {'id': name, 'intent': intent, 'arguments': args})

            await client.call_tool('tools_inspect', {'id': 'svg_extract'})
            self.assertTrue((await invoke('svg_extract', {})).isError)
            self.assertFalse(decisions)
            result = await invoke('svg_extract', {'file': 'bird.svg', 'selector': 'path:1', 'output': 'wing.svg'})
            self.assertFalse(result.isError, result.content)
            self.assertIn('wing.svg', decisions[0])
            self.assertEqual(result.meta['artifacts'], ['wing.svg'])
            self.assertTrue((self.root / 'wing.svg').is_file())
            if shutil.which('sculta-mcp'):
                await client.call_tool('tools_inspect', {'id': 'sculta_inspect'})
                result = await invoke('sculta_inspect', {'lint': True})
                self.assertFalse(result.isError, result.content)
                self.assertIn('sculta_inspect', decisions[1])
                self.assertIn('Scope:', decisions[1])
                await client.call_tool('tools_inspect', {'id': 'sculta_extrude'})
                result = await invoke('sculta_extrude', {'file': 'wing.svg', 'output': 'wing.stl', 'depth': 3})
                self.assertFalse(result.isError, result.content)
                self.assertIn('wing.stl', decisions[2])
                self.assertEqual(result.meta['artifacts'], ['wing.stl'])
                self.assertGreater((self.root / 'wing.stl').stat().st_size, 84)
                await client.call_tool('tools_inspect', {'id': 'sculta_eval'})
                result = await invoke('sculta_eval', {'code': 'a=box(2,2,2)', 'out': ['box.stl']})
                self.assertFalse(result.isError, result.content)
                self.assertEqual(result.meta['artifacts'], ['box.stl'])
                # The next export needs the scene created before compaction.
                self.assertFalse((await client.call_tool('session_compact', {})).isError)
                await client.call_tool('tools_inspect', {'id': 'sculta_export'})
                for args, files in [({'path': 'one.stl'}, ['one.stl']),
                                    ({'paths': ['two.stl', 'three.obj']}, ['two.stl', 'three.obj'])]:
                    result = await invoke('sculta_export', args)
                    self.assertFalse(result.isError, result.content)
                    self.assertEqual(result.meta['artifacts'], files)
                result = await invoke('sculta_export', {'path': '../outside.stl'})
                self.assertTrue(result.isError)
                self.assertIn('workspace', result.content[0].text)
