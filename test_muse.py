"""Replay Muse's SSE protocol against a real in-memory HTR session."""
import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import httpx
from mcp import ClientSession, types
from mcp.shared.memory import create_client_server_memory_streams

import muse
from backends import Tool
from server import build_server


def stream(*deltas, finish='stop', tokens=100, cached=0):
    events = [{'choices': [{'delta': delta}]} for delta in deltas]
    events.append({'choices': [{'delta': {}, 'finish_reason': finish}]})
    usage = {'prompt_tokens': tokens}
    if cached is not None:
        usage['prompt_tokens_details'] = {'cached_tokens': cached}
    events.append({'choices': [], 'usage': usage})
    return ''.join(f'data: {json.dumps(event)}\n\n' for event in events) + 'data: [DONE]\n\n'


def call(name, **args):
    if name == 'tools_execute':
        args.setdefault('intent', 'inspect' if args.get('id') == 'inspect' else 'create')
    function = {'name': name, 'arguments': json.dumps(args)}
    return stream({'tool_calls': [{'index': 0, 'id': name, 'function': function}]}, finish='tool_calls')


class Muse(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / 'source.txt').write_text('original')
        self.requests = []

        async def backup(args):
            source = (self.root / args['file']).read_bytes()
            for name in args['paths']:
                target = self.root / name
                if not target.exists():
                    target.write_bytes(source)
            return [types.TextContent(type='text', text='Existing files preserved')]

        schema = {'type': 'object', 'required': ['file', 'paths'], 'properties': {
            'file': {'type': 'string'}, 'paths': {'type': 'array', 'items': {'type': 'string'}}}}
        self.tools = [Tool(name, 'files/copy', 'Back up missing files', schema, backup,
                           approval=protected, artifact_fields=('paths',))
                      for name, protected in [('backup', False), ('protected', True)]]

    async def replay(self, responses, *, prompts=('Back up',), full=False, expect=()):
        events = iter(responses)

        def respond(request):
            self.requests.append(json.loads(request.content)['messages'])
            return httpx.Response(200, text=next(events))

        args = SimpleNamespace(prompts=prompts, root=self.root, full=full, vision=False, expect=expect)
        server = build_server(self.root, self.tools, full=full)
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(io.StringIO()):
            async with create_client_server_memory_streams() as (incoming, outgoing), asyncio.TaskGroup() as group:
                task = group.create_task(server.run(*outgoing, server.create_initialization_options()))
                async with (ClientSession(*incoming) as session,
                            httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client):
                    code = await muse.run(args, session, client)
                task.cancel()
        return code, [json.loads(row) for row in log.getvalue().splitlines()]

    async def test_interleaved_fragments_and_cache_totals(self):
        (self.root / 'drawing.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        events = stream(
            {'reasoning_content': 'Check ', 'tool_calls': [
                {'index': 1, 'id': 'b', 'function': {'name': 'tools_', 'arguments': '{"id":'}},
                {'index': 0, 'id': 'a', 'function': {'name': 'workspace_list', 'arguments': '{'}}]},
            {'reasoning_content': 'files', 'tool_calls': [
                {'index': 0, 'function': {'arguments': '}'}},
                {'index': 1, 'id': None, 'function': {'name': 'inspect', 'arguments': '"backup"}'}}]},
            finish='tool_calls', cached=12)
        code, [row] = await self.replay([events, stream({'content': 'Re'}, {'content': 'ady'}, tokens=220, cached=95)])
        self.assertEqual((code, row['answer']), (0, 'Ready'))
        self.assertEqual((row['initial_prompt_tokens'], row['prompt_tokens'], row['cached_tokens'], row['new_tokens']),
                         (100, 320, 107, 213))
        assistant, first, second = self.requests[1][-3:]
        self.assertEqual(assistant['reasoning_content'], 'Check files')
        self.assertEqual((first['tool_call_id'], second['tool_call_id']), ('a', 'b'))
        self.assertEqual(json.loads(first['content']), ['drawing.svg'])
        self.assertIn('schema', json.loads(second['content']))

    async def test_compaction_resets_context_but_keeps_output_checks(self):
        prompts = ['Save a copy', 'Save another', ':compact', ':compact', 'Save third copy']
        replies = []
        for name in ('a.txt', 'b.txt', 'c.txt'):
            if name != 'b.txt':
                replies.append(call('tools_inspect', id='backup'))
            replies.extend([call('tools_execute', id='backup', arguments={'file': 'source.txt', 'paths': [name]}),
                            stream({'content': 'Saved ' + name})])
        code, rows = await self.replay(replies, prompts=prompts, expect=['a.txt', 'b.txt', 'c.txt'])
        self.assertEqual(code, 0)
        self.assertEqual([r['discovery_calls'] for r in rows], [1, 0, 0, 0, 1])
        self.assertEqual(self.requests[5], [self.requests[0][0], {'role': 'user', 'content': prompts[-1]}])
        self.assertIn('schema', json.loads(self.requests[6][-1]['content']))
        self.assertEqual((self.root / 'c.txt').read_text(), 'original')

    async def test_model_cannot_trigger_host_compaction(self):
        code, [row] = await self.replay([call('session_compact')])
        self.assertEqual(code, 1)
        self.assertIn('Only the host', row['error'])
        self.assertFalse(row['calls'])

    async def test_denial_is_not_fixed_by_another_tool_or_a_normal_answer(self):
        code, [row] = await self.replay([
            call('tools_inspect', id='protected'), call('tools_inspect', id='backup'),
            call('tools_execute', id='protected', arguments={'file': 'source.txt', 'paths': ['denied.txt']}),
            call('tools_execute', id='backup', arguments={'file': 'source.txt', 'paths': ['other.txt']}),
            stream({'content': 'All done'})])
        self.assertIn('approval', self.requests[3][-1]['content'].lower())
        self.assertTrue(row['calls'][2]['denied'])
        self.assertFalse((self.root / 'denied.txt').exists())
        self.assertTrue((self.root / 'other.txt').exists())
        self.assertEqual((code, row['status'], row['unresolved_failures']), (1, 'failed', 1))

    async def test_missing_routing_arguments_recover_after_success(self):
        args = {'file': 'source.txt', 'paths': ['copy.txt']}
        code, [row] = await self.replay([
            call('tools_search'), call('tools_search', query='backup'),
            call('tools_inspect'), call('tools_inspect', id='backup'),
            call('tools_execute', arguments=args), call('tools_execute', id='backup', arguments=args),
            call('tools_execute', id='backup'),
            call('tools_execute', id='backup', arguments=dict(args, paths=['second.txt'])),
            stream({'content': 'Saved'})], expect=['copy.txt', 'second.txt'])
        self.assertEqual((code, row['status'], row['recovered_failures'], row['unresolved_failures']),
                         (0, 'ok', 4, 0))
        self.assertEqual([c['missing_required'] for c in row['calls'] if c.get('recovered')],
                         [['query'], ['id'], ['id'], ['arguments']])
        self.assertNotIn('_inputs', json.dumps(row))

    async def test_routing_recovery_requires_same_inputs_and_target(self):
        args = {'file': 'source.txt', 'paths': ['other.txt']}
        code, [row] = await self.replay([
            call('tools_search', extra=True), call('tools_search', query='backup'),
            call('tools_inspect', id='protected'), call('tools_inspect', id='backup'),
            call('tools_execute', id='protected'),
            call('tools_execute', id='protected', arguments={'file': 'source.txt'}),
            call('tools_execute', arguments=dict(args, paths=['first.txt'])),
            call('tools_execute', id='backup', arguments=args),
            stream({'content': 'Done'})])
        self.assertFalse(row['calls'][-1]['error'])
        self.assertEqual((code, row['recovered_failures'], row['unresolved_failures']), (1, 0, 4))

    async def test_corrected_arguments_recover_but_missing_cache_usage_stays_unknown(self):
        code, [row] = await self.replay([
            call('tools_inspect', id='backup'),
            call('tools_execute', id='backup', arguments={'file': 'source.txt'}),
            call('tools_execute', id='backup', arguments={'file': 'source.txt', 'paths': ['new.txt']}),
            stream({'content': 'Done'}, cached=None)], expect=['new.txt'])
        self.assertEqual((code, row['status'], row['recovered_failures'], row['unresolved_failures']), (0, 'ok', 1, 0))
        self.assertEqual(row['calls'][-1]['output'], 'new.txt')
        self.assertIsNone(row['cached_tokens'])
        self.assertIsNone(row['new_tokens'])

    async def test_explicit_retry_chain_recovers_conditional_requirements(self):
        schema = {'type': 'object', 'required': ['file'], 'dependentRequired': {'file': ['paths']},
                  'properties': {'file': {}, 'paths': {}}, 'additionalProperties': False}
        self.tools.append(Tool('copy', 'files/copy', 'Copy files', schema, self.tools[0].run))
        code, [row] = await self.replay([
            call('tools_inspect', id='copy'),
            call('tools_execute', id='copy', intent='fix', arguments={}),
            call('tools_execute', id='copy', intent='fix', retry_of=2, arguments={'file': 'source.txt'}),
            call('tools_execute', id='copy', intent='fix', retry_of=3,
                 arguments={'file': 'source.txt', 'paths': ['fixed.txt']}),
            stream({'content': 'Done'})])
        self.assertEqual((code, row['recovered_failures'], row['unresolved_failures']), (0, 2, 0))
        self.assertEqual([(c['call_id'], c['intent'], c.get('retry_of')) for c in row['calls'][1:]],
                         [(2, 'fix', None), (3, 'fix', 2), (4, 'fix', 3)])
        self.assertIn('retry_of=2', self.requests[2][-1]['content'])
        self.assertIn('retry_of=3', self.requests[3][-1]['content'])
        self.assertEqual((self.root / 'fixed.txt').read_text(), 'original')

    async def test_unlinked_success_cannot_clear_an_explicit_retry_parent(self):
        schema = {'type': 'object', 'required': ['format'],
                  'if': {'required': ['format'], 'properties': {'format': {'const': 'png'}}},
                  'then': {'required': ['filename']}}
        args = {'file': 'source.txt', 'paths': ['copy.jpg']}
        self.tools.append(Tool('copy', 'files/copy', 'Copy files', schema, self.tools[0].run))
        code, [row] = await self.replay([
            call('tools_inspect', id='copy'),
            call('tools_execute', id='copy', arguments=args),
            call('tools_execute', id='copy', retry_of=2, arguments=dict(args, format='png')),
            call('tools_execute', id='copy', arguments=dict(args, format='jpeg')),
            stream({'content': 'JPEG saved'})])
        self.assertEqual(row['calls'][2]['missing_required'], ['filename'])
        self.assertFalse(row['calls'][3]['error'])
        self.assertEqual((code, row['recovered_failures'], row['unresolved_failures']), (1, 0, 2))

    async def test_invalid_links_and_intents_do_not_execute(self):
        args = {'file': 'source.txt', 'paths': ['bad.txt']}
        code, [row] = await self.replay([
            call('tools_inspect', id='backup'),
            call('tools_execute', id='backup', arguments={'file': 'source.txt'}),
            call('tools_execute', id='backup', retry_of=2, intent='modify', arguments=args),
            call('tools_execute', id='backup', retry_of=2, arguments=dict(args, extra=True)),
            call('tools_execute', id='backup', retry_of=1, arguments=args),
            call('tools_execute', id='backup', retry_of=99, arguments=args),
            call('tools_execute', id='backup', retry_of=True, arguments=args),
            call('tools_execute', id='backup', intent='approve', arguments=args),
            call('tools_execute', id='backup', retry_of=2, arguments=dict(args, paths=['good.txt'])),
            call('tools_execute', id='backup', retry_of=2, arguments=args),
            stream({'content': 'Done'})])
        self.assertEqual((code, row['recovered_failures'], row['unresolved_failures']), (1, 1, 7))
        self.assertFalse((self.root / 'bad.txt').exists())
        self.assertTrue((self.root / 'good.txt').exists())

    async def test_retry_rejects_malformed_arguments_and_closed_calls(self):
        args = {'file': 'source.txt', 'paths': ['bad.txt']}
        code, [row] = await self.replay([
            call('tools_inspect', id='backup'),
            call('tools_execute', id='backup', arguments={'file': 'source.txt'}),
            call('tools_execute', id='backup', retry_of=2),
            call('tools_execute', id='backup', retry_of=2, arguments=[]),
            call('tools_execute', id='backup', arguments=dict(args, paths=['good.txt'])),
            call('tools_execute', id='backup', retry_of=2, arguments=args),
            stream({'content': 'Done'})])
        self.assertEqual((code, row['recovered_failures'], row['unresolved_failures']), (1, 1, 3))
        self.assertFalse((self.root / 'bad.txt').exists())

    async def test_retry_cannot_override_denial(self):
        code, [row] = await self.replay([
            call('tools_inspect', id='protected'),
            call('tools_execute', id='protected', arguments={'file': 'source.txt'}),
            call('tools_execute', id='protected', retry_of=2,
                 arguments={'file': 'source.txt', 'paths': ['blocked.txt']}),
            call('tools_execute', id='protected', retry_of=3,
                 arguments={'file': 'source.txt', 'paths': ['blocked.txt']}),
            stream({'content': 'Done'})])
        self.assertTrue(row['calls'][2]['denied'])
        self.assertNotIn('denied', row['calls'][3])
        self.assertEqual((code, row['recovered_failures'], row['unresolved_failures']), (1, 0, 3))
        self.assertFalse((self.root / 'blocked.txt').exists())

    async def test_ref_and_sibling_requirements_recover_together(self):
        schema = {'type': 'object', '$defs': {'source': {'required': ['file']}},
                  '$ref': '#/$defs/source', 'required': ['paths']}
        self.tools.append(Tool('copy', 'files/copy', 'Copy files', schema, self.tools[0].run))
        code, [row] = await self.replay([
            call('tools_inspect', id='copy'),
            call('tools_execute', id='copy', arguments={}),
            call('tools_execute', id='copy', arguments={'file': 'source.txt', 'paths': ['saved.txt']}),
            stream({'content': 'Done'})])
        self.assertCountEqual(row['calls'][1]['missing_required'], ['file', 'paths'])
        self.assertEqual((code, row['recovered_failures'], row['unresolved_failures']), (0, 1, 0))
        self.assertEqual((self.root / 'saved.txt').read_text(), 'original')

    async def test_composed_requirements_recover_only_the_active_branch(self):
        schema = {'type': 'object', 'allOf': [
            {'required': ['file']},
            {'if': {'properties': {'mode': {'const': 'save'}}},
             'then': {'required': ['paths', 'file']}, 'else': {'required': ['label']}},
            {'dependentRequired': {'signed': ['owner'], 'unused': ['other']}}]}
        self.tools.append(Tool('copy', 'files/copy', 'Copy files', schema, self.tools[0].run))
        code, [row] = await self.replay([
            call('tools_inspect', id='copy'),
            call('tools_execute', id='copy', arguments={'mode': 'save', 'signed': True}),
            call('tools_execute', id='copy', arguments={'mode': 'save', 'signed': True, 'owner': 'me',
                                                       'file': 'source.txt', 'paths': ['saved.txt']}),
            call('tools_execute', id='copy', arguments={'mode': 'label', 'file': 'source.txt', 'paths': []}),
            call('tools_execute', id='copy', arguments={'mode': 'label', 'file': 'source.txt', 'paths': [], 'label': 'A'}),
            stream({'content': 'Done'})])
        self.assertEqual((code, row['recovered_failures']), (0, 2))
        self.assertCountEqual(row['calls'][1]['missing_required'], ['file', 'paths', 'owner'])
        self.assertEqual(row['calls'][3]['missing_required'], ['label'])
        self.assertEqual((self.root / 'saved.txt').read_text(), 'original')

    async def test_ambiguous_and_nested_requirements_are_not_recovered(self):
        for rule in ('anyOf', 'oneOf'):
            schema = {'type': 'object', rule: [{'required': ['paths']}, {'required': ['label']}]}
            self.tools.append(Tool(rule, 'files/copy', 'Copy files', schema, self.tools[0].run))
        nested = {'type': 'object', 'properties': {'options': {'required': ['label']}}}
        self.tools.append(Tool('nested', 'files/copy', 'Copy files', nested, self.tools[0].run))
        code, [row] = await self.replay([
            call('anyOf', file='source.txt'), call('anyOf', file='source.txt', paths=[]),
            call('oneOf', file='source.txt'), call('oneOf', file='source.txt', paths=[]),
            call('nested', file='source.txt', paths=[], options={}),
            call('nested', file='source.txt', paths=[], options={'label': 'A'}),
            stream({'content': 'Done'})], full=True)
        self.assertEqual((code, row['unresolved_failures'], row['recovered_failures']), (1, 3, 0))
        self.assertTrue(all('missing_required' not in c for c in row['calls']))

    async def test_narrower_inspection_cannot_recover_a_failed_full_inspection(self):
        async def inspect(args):
            if 'section' not in args:
                return types.CallToolResult(isError=True, content=[], _meta={'missing_required': ['section']})
            return [types.TextContent(type='text', text='Wing checked')]

        self.tools.append(Tool('inspect', 'design/2d', 'Check drawing', {'type': 'object'}, inspect))
        code, [row] = await self.replay([
            call('tools_inspect', id='inspect'),
            call('tools_execute', id='inspect', arguments={'file': 'pelican.svg'}),
            call('tools_execute', id='inspect', arguments={'file': 'pelican.svg', 'section': 'wing'}),
            stream({'content': 'Done'})])
        self.assertFalse(row['calls'][-1]['error'])
        self.assertEqual((code, row['unresolved_failures'], row['recovered_failures']), (1, 1, 0))

    async def test_full_retry_only_adds_required_keys_and_preserves_json_types(self):
        for extra, value, expected in [({}, True, 0), ({'section': 'wing'}, True, 1), ({}, 1, 1)]:
            with self.subTest(extra=extra, value=value):
                code, [row] = await self.replay([
                    call('backup', options={'enabled': True, 'mode': 'copy'}),
                    call('backup', file='source.txt', paths=['out.txt'], options={'mode': 'copy', 'enabled': value}, **extra),
                    stream({'content': 'Done'})], full=True)
                self.assertFalse(row['calls'][-1]['error'])
                self.assertEqual((code, row['unresolved_failures']), (expected, expected))
                (self.root / 'out.txt').unlink()

    async def test_same_tool_different_output_is_not_recovery(self):
        code, [row] = await self.replay([
            call('backup', file='source.txt', paths=['../outside.txt']),
            call('backup', file='source.txt', paths=['different.txt']),
            stream({'content': 'Done'})], full=True)
        self.assertEqual((code, row['unresolved_failures']), (1, 1))
        self.assertTrue((self.root / 'different.txt').exists())

    async def test_structured_results_reach_muse_once(self):
        async def stats(args):
            data = {'count': 3}
            blocks = [types.TextContent(type='text', text=json.dumps(data))] if args['echo'] else []
            return types.CallToolResult(content=blocks, structuredContent=data, isError=args['error'])

        self.tools.append(Tool('stats', 'files/info', 'File count', {'type': 'object'}, stats))
        code, [row] = await self.replay([
            call('stats', echo=False, error=False), call('stats', echo=True, error=False),
            call('stats', echo=False, error=True), stream({'content': 'Done'})], full=True)
        for messages in self.requests[1:3]:
            self.assertEqual(json.loads(messages[-1]['content']), {'count': 3})
        self.assertIn('Tool error: {"count":3}', self.requests[3][-1]['content'])
        self.assertEqual((code, row['unresolved_failures']), (1, 1))

    async def test_json_echo_ignores_key_order_but_not_booleans(self):
        async def stats(args):
            block = json.dumps({'values': args['values'], 'count': 2})
            return types.CallToolResult(content=[types.TextContent(type='text', text=block)],
                                        structuredContent={'count': 2, 'values': [True, False]})

        self.tools.append(Tool('stats', 'files/info', 'Details', {'type': 'object'}, stats))
        code, _ = await self.replay([
            call('stats', values=[True, False]), call('stats', values=[1, False]),
            call('stats', values=[True, 0]), stream({'content': 'Done'})], full=True)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.requests[1][-1]['content'].splitlines()), 1)
        for messages, original in zip(self.requests[2:], ['[1, false]', '[true, 0]']):
            raw, structured = messages[-1]['content'].splitlines()
            self.assertIn(original, raw)
            self.assertEqual(structured, '{"count":2,"values":[true,false]}')

    async def test_stale_output_fails_without_expect(self):
        (self.root / 'old.txt').write_text('old')
        code, [row] = await self.replay([
            call('tools_inspect', id='backup'),
            call('tools_execute', id='backup', arguments={'file': 'source.txt', 'paths': ['new.txt', 'old.txt']}),
            stream({'content': 'Done'})])
        self.assertEqual((code, row['unresolved_failures']), (1, 1))
        self.assertIn('old.txt', self.requests[-1][-1]['content'])
        self.assertNotIn('artifacts', row['calls'][-1])

    async def test_stale_and_unreported_files_do_not_satisfy_expect(self):
        (self.root / 'stale.txt').write_text('unrelated')
        code, [row] = await self.replay([
            call('backup', file='source.txt', paths=['fresh.txt']),
            call('backup', file='source.txt', paths=['stale.txt']), stream({'content': 'Done'})],
            full=True, expect=['fresh.txt', 'stale.txt', 'source.txt'])
        self.assertEqual(code, 1)
        self.assertEqual(row['missing_artifacts'], ['stale.txt', 'source.txt'])

    async def test_invalid_expect_fails_before_muse_request(self):
        code, [row] = await self.replay([], expect=['../outside.txt'])
        self.assertEqual(code, 1)
        self.assertIn('workspace-relative', row['error'])

    async def test_truncated_call_is_not_executed(self):
        code, [row] = await self.replay([stream({'tool_calls': [{'index': 0, 'id': 'a', 'function': {
            'name': 'backup', 'arguments': '{"file":"source.txt","paths":["bad.txt"]}'}}]}, finish='length')],
            full=True)
        self.assertEqual(code, 1)
        self.assertIn('Incomplete', row['error'])
        self.assertFalse((self.root / 'bad.txt').exists())
