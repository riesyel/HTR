"""Scale the catalog with executable SVG measurement aliases, not distinct installed tools."""
import argparse
import asyncio
import io
import json
import shutil
import tempfile
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

import muse
import svg_tools
from server import build_server


SOURCE = Path(__file__).resolve().parents[1] / 'Benchmark/pelican-bicycle-muse-v32-high-t070-seed150.svg'
PROMPTS = [
    'Without tools, reply only READY.',
    'Use a geometry tool to check contact between path:54 and rect:5 in bird.svg. Report fill-only overlap area as one number.',
    'Now check path:55 and rect:6 in bird.svg the same way. Return only the fill-only overlap area.',
    ':compact',
    'Use the geometry tool to check path:51 against rect:7 in bird.svg. Return only the painted overlap area.',
]
EXPECTED = ['READY', '426.4136', '431.4468', None, '116.9906']


async def trial(root, catalog, full, client):
    server = build_server(root, catalog, full=full)
    args = argparse.Namespace(full=full, vision=False, prompts=PROMPTS, root=root, expect=[])
    log = io.StringIO()
    async with create_client_server_memory_streams() as (incoming, outgoing), asyncio.TaskGroup() as group:
        task = group.create_task(server.run(*outgoing, server.create_initialization_options()))
        async with ClientSession(*incoming) as session:
            with redirect_stdout(log):
                status = await muse.run(args, session, client)
        task.cancel()
    turns = [json.loads(line) for line in log.getvalue().splitlines()]
    for row, answer in zip(turns, EXPECTED):
        row['catalog_size'] = len(catalog)
        row['correct'] = row.get('answer', '').strip() == (answer or '') and row['status'] == 'ok'
        if answer not in (None, 'READY'):
            row['correct'] &= any((c.get('target') or c['name']) == 'svg_contact' and not c['error']
                                  and c['name'] in ('tools_execute', 'svg_contact') for c in row['calls'])
        print(json.dumps(row), flush=True)
    return not status and len(turns) == len(EXPECTED) and all(t['correct'] for t in turns)


async def main():
    success = True
    async with httpx.AsyncClient(timeout=600, trust_env=False) as client:
        for size in (10, 50, 100, 250, 500):
            for full in (False, True):
                with tempfile.TemporaryDirectory() as folder:
                    root = Path(folder).resolve()
                    shutil.copyfile(SOURCE, root / 'bird.svg')
                    catalog = svg_tools.tools(root)
                    measure = next(t for t in catalog if t.id == 'svg_measure')
                    catalog.extend(replace(measure, id=f'survey_{i:03}', path=f'survey/group-{i // 12}')
                                   for i in range(size - len(catalog)))
                    success &= await trial(root, catalog, full, client)
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
