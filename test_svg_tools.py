import base64
import json
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from svg_tools import tools


class SvgToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tools = {t.id: t for t in tools(self.root)}

    def svg(self, body):
        (self.root / 'in.svg').write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 50 40">{body}</svg>', encoding='utf-8')

    async def call(self, name, **args):
        result = await self.tools['svg_' + name].run({'file': 'in.svg', **args})
        return json.loads(result[0].text)

    async def test_seed_pedal_contact_distinguishes_buried_and_resting_feet(self):
        for suffix, section in [('', 'frame'), ('-vision', 'horizontal pedals')]:
            name = f'pelican-bicycle-muse-v32-high-t070-seed150{suffix}.svg'
            source = Path(__file__).resolve().parent / 'fixtures' / name
            shutil.copyfile(source, self.root / 'in.svg')
            frame = await self.call('inspect', section=section)
            pedals = [e for e in frame['elements'] if e['selector'].startswith('rect:')]
            feet = (await self.call('inspect', section='webbed feet'))['elements']
            for i in range(2):
                result = await self.call('contact', a=pedals[i]['selector'], b=feet[i]['selector'])
                self.assertTrue(result['intersects'])
                self.assertGreater(result['overlap_area'], 0)
                self.assertTrue(result['fill_only']['intersects'])
                if suffix:
                    self.assertEqual(result['fill_only']['overlap_area'], 0)
                else:
                    self.assertGreater(result['fill_only']['overlap_area'], 0)

    async def test_nested_transforms_and_inherited_stroke(self):
        self.svg('<g transform="translate(10 20)" stroke="#aaa" stroke-width="2">'
                 '<rect id="grip" transform="rotate(90)" width="4" height="2"/></g>')
        result = await self.call('measure', selector='#grip')
        self.assertEqual(result['bbox'], [8, 20, 10, 24])
        self.assertEqual(result['painted_bbox'], [7, 19, 11, 25])
        self.assertEqual(result['length'], 12)
        self.assertEqual(result['fill_area'], 8)

    async def test_no_phantom_bridge_between_subpaths(self):
        self.svg('<path d="M0 0 L4 0 M10 0 L14 0" fill="none" stroke="red" stroke-width="2" stroke-linecap="round"/>'
                 '<rect x="6" y="-1" width="2" height="2"/>')
        result = await self.call('contact', a='path:1', b='rect:1')
        self.assertFalse(result['intersects'])
        self.assertEqual(result['distance'], 1)
        self.assertIsNone(result['fill_only'])

    async def test_targeted_edit_preserves_other_shapes_sections_and_selectors(self):
        self.svg('<!-- legs --><path d="M0 0L1 1"/><g><path d="M2 2L3 3"/></g>')
        await self.call('edit', output='next.svg', changes=[{'selector': 'path:2', 'attributes': {'d': 'M4 4L5 5'}}])
        before = (await self.call('inspect'))['elements']
        after = (await self.call('inspect', file='next.svg', section='legs'))['elements']
        self.assertEqual(before[0], {k: after[0][k] for k in before[0]})
        self.assertEqual(before[1]['bbox'], [2, 2, 3, 3])
        self.assertEqual(after[1]['selector'], 'path:2')
        self.assertEqual(after[1]['bbox'], [4, 4, 5, 5])

    async def test_extract_keeps_one_closed_outline_without_paint_dependencies(self):
        self.svg('<g transform="translate(2 3)"><rect width="6" height="4"/></g><path d="M0 0L2 2"/>')
        with self.assertRaises(ValueError):
            await self.call('extract', selector='path:1', output='part.svg')
        await self.call('extract', selector='rect:1', output='part.svg')
        svg = ET.parse(self.root / 'part.svg').getroot()
        self.assertEqual([child.tag for child in svg], ['{http://www.w3.org/2000/svg}path'])
        self.assertTrue(svg[0].get('d').endswith('Z'))
        result = await self.call('measure', file='part.svg', selector='path:1')
        self.assertEqual(result['bbox'], [2, 3, 8, 7])
        self.assertEqual(result['fill_area'], 24)

    async def test_preview_returns_the_exported_png_and_never_replaces_it(self):
        self.svg('<circle cx="20" cy="20" r="10" fill="red"/>')
        result = await self.tools['svg_render'].run({'file': 'in.svg', 'output': 'out.png'})
        data = base64.b64decode(result[1].data)
        self.assertEqual(data[:8], b'\x89PNG\r\n\x1a\n')
        self.assertEqual(data[16:24], b'\0\0\0\x32\0\0\0\x28')
        self.svg('<rect width="1" height="1"/>')
        with self.assertRaises(ValueError):
            await self.call('render', output='out.png')
        self.assertEqual((self.root / 'out.png').read_bytes(), data)

    async def test_no_active_or_external_features_reach_renderer(self):
        for markup in ('<script/>', '<image href="file:///x"/>', '<g onload="x"/>',
                       '<g fill="url(&#104;ttps://example.com)"/>', '<g stroke="u\\72l(x)"/>',
                       '<g style="fill: red"/>', '<g><animateTransform attributeName="href"/></g>',
                       '<?xml-stylesheet href="x"?>'):
            with self.subTest(markup=markup), self.assertRaises(ValueError):
                self.svg(markup)
                await self.call('render')
        (self.root / 'in.svg').write_text('<!DOCTYPE svg SYSTEM "file:///x"><svg/>', encoding='utf-8')
        with self.assertRaises(ValueError):
            await self.call('inspect')

    async def test_bad_second_edit_cannot_leave_a_partial_output(self):
        self.svg('<path d="M0 0L2 2"/><circle r="2"/>')
        for attrs in ({'fill': 'url(../x)'}, {'onclick': 'x'}, {'d': 'M0 0L2 3'}, {'r': '-1'}):
            with self.subTest(attrs=attrs), self.assertRaises(ValueError):
                await self.call('edit', output='next.svg', changes=[
                    {'selector': 'path:1', 'attributes': {'stroke': 'blue'}},
                    {'selector': 'circle:1', 'attributes': attrs}])
            self.assertFalse((self.root / 'next.svg').exists())

    async def test_rejects_aliases_devices_traversal_and_overwrites(self):
        self.svg('<circle r="2"/>')
        for name in ('../in.svg', 'C:in.svg', 'in:stream.svg', 'AUX.svg', 'com1.a.svg', r'a\b.svg', 'in.svg\n'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                await self.call('inspect', file=name)
        for output in ('in.svg', '../next.svg', 'next.png'):
            with self.subTest(output=output), self.assertRaises(ValueError):
                await self.call('extract', selector='circle:1', output=output)
        (self.root / 'alias.svg').hardlink_to(self.root / 'in.svg')
        with self.assertRaises(ValueError):
            await self.call('inspect', file='alias.svg')
