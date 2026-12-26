"""Workspace-only SVG tools for simple illustrations in SVG user units."""
import base64
import json
import re
import stat
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import resvg_py
from defusedxml.ElementTree import DefusedXMLParser
from mcp import types
from shapely import MultiLineString, Polygon
from shapely.affinity import affine_transform
from shapely.ops import nearest_points
from svgpathtools import CONVERSIONS, Line, parse_path
from svgpathtools.parser import parse_transform

from backends import Tool


_SVG = 'http://www.w3.org/2000/svg'
_MAX_BYTES = 512_000
_GEOMETRY = {
    'path': {'d'}, 'rect': {'x', 'y', 'width', 'height', 'rx', 'ry'},
    'circle': {'cx', 'cy', 'r'}, 'ellipse': {'cx', 'cy', 'rx', 'ry'},
    'line': {'x1', 'y1', 'x2', 'y2'}, 'polygon': {'points'}, 'polyline': {'points'},
}
_STYLE = {'fill', 'stroke', 'stroke-width', 'stroke-linecap', 'stroke-linejoin', 'opacity'}
_PAINT = r'(?:#[a-fA-F0-9]{3,8}|[a-zA-Z]+|url\(#[a-zA-Z_][a-zA-Z0-9_.-]*\))'
_NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
_LIMITS = ('Static, unclipped SVG user units. Curves sampled at 64 chords per segment; '
           'bbox=[minX,minY,maxX,maxY] excludes stroke. Ignores opacity, occlusion and wheel rotation.')


def filename(ext: str) -> dict:
    return {'type': 'string', 'pattern': rf'^[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,120}}\.{ext}$'}


def _local(root: Path, name: str, ext: str) -> Path:
    if (not re.fullmatch(filename(ext)['pattern'], name)
            or re.match(r'(?i)(?:con|prn|aux|nul|com[0-9]|lpt[0-9])\.', name)):
        raise ValueError(f'Expected a flat workspace .{ext} filename')
    return root / name


def new_file(root: Path, name: str, ext: str) -> Path:
    path = _local(root, name, ext)
    if path.is_symlink() or path.is_junction() or path.exists():
        raise ValueError(f'Output already exists: {name}')
    return path


class _Builder(ET.TreeBuilder):
    def pi(self, target, text=None):
        raise ValueError('SVG processing instructions are forbidden')


def _number(value):
    if not re.fullmatch(_NUMBER, value) or abs(float(value)) > 1_000_000:
        raise ValueError('Expected a finite, unitless SVG number within ±1000000')
    return float(value)


def _numbers(value):
    return [_number(v) for v in value.replace(',', ' ').split()]


def _rotation(node):
    # The benchmark's only SMIL feature is a declarative spoke rotation.
    attrs = dict(node.attrib)
    start, end = _numbers(attrs.pop('from', '')), _numbers(attrs.pop('to', ''))
    dur = attrs.pop('dur', '')
    if (attrs != {'attributeName': 'transform', 'type': 'rotate', 'repeatCount': 'indefinite'}
            or len(start) != 3 or start[0] != 0 or end != [360, *start[1:]]
            or not dur.endswith('s') or _number(dur[:-1]) <= 0):
        raise ValueError('Only a numeric 0–360 degree wheel rotation is supported')


def _attributes(tag, attrs):
    if tag in _GEOMETRY or tag == 'g':
        allowed = _GEOMETRY.get(tag, set()) | _STYLE | {'transform'}
    else:
        allowed = {'svg': {'width', 'height', 'viewBox'} | _STYLE, 'defs': set(),
                   'linearGradient': {'x1', 'y1', 'x2', 'y2'},
                   'stop': {'offset', 'stop-color'}}[tag]
    for key, value in attrs.items():
        if key == 'id' and re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_.-]{0,119}', value):
            continue
        if key not in allowed:
            raise ValueError(f'Unsupported attribute {key} on {tag}')
        if key in ('fill', 'stroke', 'stop-color'):
            if not re.fullmatch(_PAINT, value) or (key == 'stop-color' and value.startswith('url(')):
                raise ValueError('Use a color, none or a local url(#gradient)')
        elif key == 'transform':
            matrix = parse_transform(value, strict=True)
            if len(value) > 512 or not (abs(matrix) <= 1_000_000).all():
                raise ValueError('Excessive transform')
        elif key == 'd':
            if (len(value) > 16_384 or not re.fullmatch(r'\s*[Mm][\s,0-9.+eEMmZzLlHhVvCcSsQqTtAa-]+', value)
                    or any(abs(float(n)) > 1_000_000 for n in re.findall(_NUMBER, value))):
                raise ValueError('Invalid or excessive path data')
        elif key == 'points':
            points = _numbers(value)
            if not 4 <= len(points) <= 2048 or len(points) % 2:
                raise ValueError('Expected coordinate pairs')
        elif key == 'viewBox':
            box = _numbers(value)
            if len(box) != 4 or min(box[2:]) <= 0:
                raise ValueError('Expected a positive viewBox')
        elif key in ('stroke-linecap', 'stroke-linejoin'):
            options = ('round', 'butt', 'square') if key.endswith('cap') else ('round', 'miter', 'bevel')
            if value not in options:
                raise ValueError(f'Unsupported {key}')
        elif _number(value) < 0 and key in ('width', 'height', 'rx', 'ry', 'r', 'stroke-width'):
            raise ValueError(f'Negative {key}')


def load_svg(root: Path, name: str) -> ET.Element:
    path = _local(root, name, 'svg')
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
            or getattr(meta, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Expected a regular workspace file, not a link')
    if meta.st_size > _MAX_BYTES:
        raise ValueError('SVG exceeds 512 KB')
    parser = DefusedXMLParser(target=_Builder(insert_comments=True), forbid_dtd=True)
    try:
        svg = ET.fromstring(path.read_bytes(), parser=parser)
    except ET.ParseError as exc:
        raise ValueError(f'Invalid SVG XML: {exc}') from exc
    ids = set()
    children = {'': {'svg'}, 'svg': {*_GEOMETRY, 'g', 'defs'}, 'g': {*_GEOMETRY, 'g', 'animateTransform'},
                'defs': {'linearGradient'}, 'linearGradient': {'stop'}}

    def validate(node, parent, depth):
        if node.tag is ET.Comment:
            return
        tag = node.tag = node.tag.removeprefix('{' + _SVG + '}')
        if depth > 32 or tag not in children.get(parent, ()):
            raise ValueError(f'Unsupported SVG element or nesting: {tag}')
        if tag == 'animateTransform':
            _rotation(node)
        else:
            _attributes(tag, node.attrib)
        if 'id' in node.attrib:
            if node.get('id') in ids:
                raise ValueError('Duplicate SVG id')
            ids.add(node.get('id'))
        for child in node:
            validate(child, tag, depth + 1)

    validate(svg, '', 0)
    svg.set('xmlns', _SVG)
    return svg


def _curve(node):
    tag = node.tag
    if tag == 'rect' and ('rx' in node.attrib or 'ry' in node.attrib):
        # SVG clamps rounded corners; the library's converter does not.
        rect = dict(node.attrib)
        for key, other, size in [('rx', 'ry', 'width'), ('ry', 'rx', 'height')]:
            rect[key] = min(float(node.get(key, node.get(other))), float(node.get(size, 0)) / 2)
        if not rect['rx'] or not rect['ry']:
            del rect['rx'], rect['ry']
        node = rect
    if tag in ('polygon', 'polyline'):
        d = 'M' + node.get('points', '') + ('Z' if tag == 'polygon' else '')
    else:
        d = CONVERSIONS[tag](node)
    try:
        curve = parse_path(d)
    except (ArithmeticError, AssertionError, IndexError, ValueError) as exc:
        raise ValueError(f'Invalid {tag} geometry') from exc
    if not curve or len(curve) > 1024:
        raise ValueError(f'Expected 1–1024 segments for {tag}')
    return curve


def _points(subpath):
    yield subpath.start.real, subpath.start.imag
    for segment in subpath:
        if not isinstance(segment, Line):
            for i in range(1, 64):
                p = segment.point(i / 64)
                yield p.real, p.imag
        yield segment.end.real, segment.end.imag


def _bbox(geometry):
    return None if geometry.is_empty else [round(n, 4) for n in geometry.bounds]


@dataclass
class _Shape:
    selector: str
    section: str
    node: ET.Element
    style: dict
    transforms: str

    def geometry(self, *, paint=False):
        curve = _curve(self.node)
        lines = MultiLineString([list(_points(sub)) for sub in curve.continuous_subpaths()])
        if self.transforms:
            (a, b, x), (c, d, y), _ = parse_transform(self.transforms, strict=True)
            matrix = (a, b, c, d, x, y)
        else:
            matrix = None

        def world(geometry):
            return affine_transform(geometry, matrix) if matrix else geometry

        outline = world(lines)
        data = {'selector': self.selector, 'bbox': _bbox(outline),
                'closed': all(line.is_closed for line in lines.geoms)}
        if not paint:
            return data, outline
        style = self.style
        fill = Polygon()
        if style.get('fill', 'black') != 'none':
            for line in lines.geoms:
                if len(line.coords) < 3 or line.convex_hull.area == 0:
                    continue
                polygon = Polygon(line)
                if not polygon.is_valid or not fill.is_empty:
                    raise ValueError('Paint checks require a simple, single filled contour')
                fill = polygon
        painted = fill
        width = float(style.get('stroke-width', '1'))
        if style.get('stroke', 'none') != 'none' and width:
            cap = style.get('stroke-linecap', 'butt')
            join = style.get('stroke-linejoin', 'miter')
            stroke = lines.buffer(width / 2, cap_style='flat' if cap == 'butt' else cap,
                                  join_style='mitre' if join == 'miter' else join, mitre_limit=4)
            painted = painted.union(stroke)
        painted = world(painted)
        fill = world(fill)
        data.update(length=round(outline.length if matrix else float(curve.length()), 4),
                    fill_area=round(fill.area, 4), painted_bbox=_bbox(painted), subpaths=len(lines.geoms))
        return data, painted, fill


def _shapes(svg):
    counts = Counter()

    def visit(node, section, style, transforms):
        style = style | {k: v for k, v in node.items() if k in _STYLE}
        transforms = (transforms + ' ' + node.get('transform', '')).strip()
        if node.tag in _GEOMETRY:
            counts[node.tag] += 1
            yield _Shape(f'{node.tag}:{counts[node.tag]}', section, node, style, transforms)
        else:
            for child in node:
                if child.tag is ET.Comment:
                    section = child.text.strip()[:160]
                elif child.tag == 'g' or child.tag in _GEOMETRY:
                    yield from visit(child, section, style, transforms)

    return list(visit(svg, '', {}, ''))


def _select(shapes, selector):
    for shape in shapes:
        if shape.selector == selector or ('id' in shape.node.attrib and '#' + shape.node.get('id') == selector):
            return shape
    raise ValueError(f'Unknown selector {selector}; use svg_inspect')


def _contact(a, b):
    if a.is_empty or b.is_empty:
        return None
    intersection = a.intersection(b)
    return {'intersects': not intersection.is_empty, 'distance': round(a.distance(b), 4),
            'nearest': [[round(p.x, 4), round(p.y, 4)] for p in nearest_points(a, b)],
            'overlap_area': round(intersection.area, 4), 'intersection_bbox': _bbox(intersection)}


def _save(path, data):
    with path.open('xb') as dest:
        dest.write(data)


def _save_svg(path, svg):
    data = ET.tostring(svg, encoding='utf-8')
    if len(data) > _MAX_BYTES:
        raise ValueError('Result exceeds 512 KB')
    _save(path, data)


def _result(args, **data):
    text = json.dumps({'file': args['file'], **data}, separators=(',', ':'), allow_nan=False)
    return [types.TextContent(type='text', text=text)]


def _schema(properties, *required):
    return {'type': 'object', 'properties': {'file': filename('svg'), **properties},
            'required': ['file', *required], 'additionalProperties': False}


def tools(root: Path) -> list[Tool]:
    async def render(args):
        output = new_file(root, args['output'], 'png') if 'output' in args else None
        svg = load_svg(root, args['file'])
        _, _, width, height = _numbers(svg.get('viewBox', '0 0 300 150'))
        width, height = float(svg.get('width', width)), float(svg.get('height', height))
        if min(width, height) < 1 or max(width, height) > 4096:
            raise ValueError('Preview dimensions must be 1–4096 per side')
        svg.set('width', str(width))
        svg.set('height', str(height))
        png = resvg_py.svg_to_bytes(svg_string=ET.tostring(svg, encoding='unicode'), skip_system_fonts=True)
        if output:
            _save(output, png)
        return [*_result(args, output=args.get('output'), mode='Static PNG; animation ignored'),
                types.ImageContent(type='image', mimeType='image/png', data=base64.b64encode(png).decode('ascii'))]

    async def inspect(args):
        svg = load_svg(root, args['file'])
        shapes = _shapes(svg)
        sections = list(dict.fromkeys(s.section for s in shapes if s.section))
        if 'selectors' in args:
            shapes = [_select(shapes, key) for key in args['selectors']]
        section = args.get('section', '').casefold()
        elements = []
        for shape in shapes:
            if section not in shape.section.casefold():
                continue
            data, _ = shape.geometry()
            data.update(section=shape.section, attributes=shape.node.attrib)
            if shape.transforms != shape.node.get('transform', ''):
                data['transforms'] = shape.transforms
            if section or 'selectors' in args:
                data['style'] = shape.style
            elements.append(data)
        return _result(args, viewBox=svg.get('viewBox'), sections=sections, elements=elements, limits=_LIMITS)

    async def measure(args):
        shape = _select(_shapes(load_svg(root, args['file'])), args['selector'])
        data, _, _ = shape.geometry(paint=True)
        return _result(args, **data, limits=_LIMITS)

    async def contact(args):
        shapes = _shapes(load_svg(root, args['file']))
        a, b = (_select(shapes, args[key]) for key in ('a', 'b'))
        _, paint_a, fill_a = a.geometry(paint=True)
        _, paint_b, fill_b = b.geometry(paint=True)
        painted = _contact(paint_a, paint_b)
        if painted is None:
            raise ValueError('Both elements need a fill area or stroke')
        return _result(args, a=a.selector, b=b.selector, **painted, fill_only=_contact(fill_a, fill_b), limits=_LIMITS)

    async def edit(args):
        output = new_file(root, args['output'], 'svg')
        svg = load_svg(root, args['file'])
        shapes = _shapes(svg)
        changed = []
        for change in args['changes']:
            shape = _select(shapes, change['selector'])
            attrs = change['attributes']
            if 'id' in attrs or shape.selector in changed:
                raise ValueError('Use each selector once; id changes are not allowed')
            _attributes(shape.node.tag, attrs)
            shape.node.attrib.update(attrs)
            _curve(shape.node)
            changed.append(shape.selector)
        _save_svg(output, svg)
        return _result(args, output=output.name, changed=changed)

    async def extract(args):
        output = new_file(root, args['output'], 'svg')
        shape = _select(_shapes(load_svg(root, args['file'])), args['selector'])
        data, outline = shape.geometry()
        if len(outline.geoms) != 1 or not outline.geoms[0].is_ring:
            raise ValueError('Extrusion requires one simple, closed contour')
        x, y, right, bottom = outline.bounds
        view = ' '.join(map(str, (x, y, right - x, bottom - y)))
        svg = ET.Element('svg', xmlns=_SVG, viewBox=view)
        if shape.node.tag == 'path' and not shape.transforms:
            d = shape.node.get('d').strip()
            if not d.endswith(('z', 'Z')):
                d += ' Z'
        else:
            d = 'M' + ' '.join(f'{x:.6f},{y:.6f}' for x, y in outline.geoms[0].coords[:-1]) + 'Z'
        _attributes('path', {'d': d})
        ET.SubElement(svg, 'path', d=d, fill='#000000')
        _save_svg(output, svg)
        return _result(args, output=output.name, **data, limits='Solid silhouette; transforms and primitives flattened to lines.')

    selector = {'type': 'string', 'minLength': 1, 'maxLength': 121}
    change = {'type': 'object', 'required': ['selector', 'attributes'], 'additionalProperties': False,
              'properties': {'selector': selector, 'attributes': {'type': 'object', 'minProperties': 1,
                  'propertyNames': {'enum': sorted(_STYLE.union({'transform'}, *_GEOMETRY.values()))},
                  'additionalProperties': {'type': 'string', 'minLength': 1, 'maxLength': 16384}}}}
    return [
        Tool('svg_render', 'design/2d', 'Render static SVG preview as a PNG image, optionally save a new PNG.',
             _schema({'output': filename('png')}), render, artifact_fields=('output',)),
        Tool('svg_inspect', 'design/2d', 'Inspect SVG geometry and attributes. Filter by comment section substring or selectors.\n'
             'Selectors are tag:N (1-based document order per tag) or #id. Use section e.g. FEET, SADDLE, FRAME or WING.',
             _schema({'section': {'type': 'string', 'maxLength': 160},
                      'selectors': {'type': 'array', 'items': selector, 'maxItems': 64}}), inspect),
        Tool('svg_measure', 'design/2d', 'Measure SVG path length, bounds, closure, fill area and painted bounds in user units.',
             _schema({'selector': selector}, 'selector'), measure),
        Tool('svg_contact', 'design/2d', 'Check SVG contact, distance, intersection and overlap area of two shapes, with and without strokes.',
             _schema({'a': selector, 'b': selector}, 'a', 'b'), contact),
        Tool('svg_edit', 'design/2d', 'Set shape attributes by selector in a new SVG, preserving order and selectors.\n'
             'Values are SVG strings; transform replaces the old transform. No scripts, stylesheets or external references.',
             _schema({'output': filename('svg'), 'changes': {'type': 'array', 'items': change,
                      'minItems': 1, 'maxItems': 64}}, 'output', 'changes'), edit, approval=True, artifact_fields=('output',)),
        Tool('svg_extract', 'design/2d', 'Extract one simple closed SVG contour as a new solid path for 3D extrusion.',
             _schema({'output': filename('svg'), 'selector': selector}, 'output', 'selector'), extract,
             approval=True, artifact_fields=('output',)),
    ]
