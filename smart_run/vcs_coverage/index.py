import argparse
import csv
import hashlib
import json
import lzma
import math
import os
import re
import struct
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

from vdb import METRICS, Vdb, toggle_points, toggle_ranges


VERSION = 1
HEADER = struct.Struct('>8s32sQ')
MAGIC = b'C910HIT\x01'


def json_bytes(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode()


def write_compressed(path, *parts):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            with lzma.open(temporary, 'wb', preset=3) as stream:
                for part in parts:
                    stream.write(part)
            temporary.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def executable_digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def build_index(args):
    vdb = Vdb(args.vdb)
    layout_id = vdb.fingerprint()
    executable = executable_digest(args.simv) if args.simv else None
    build_id = hashlib.sha256(json_bytes([VERSION, layout_id, executable])).hexdigest()
    if args.points.exists():
        previous = load_index(args.points)
        if previous['build_id'] != build_id:
            raise ValueError(f'{args.points}: already contains a different build')
        print(f'{previous["bit_count"]:,} points in {args.points}')
        return

    shapes = []
    shape_ids = {}
    widths = []
    groups = []
    for metric, instance, module, checksum, points in vdb.layout():
        shape_key = metric, module, checksum
        if metric == 'fsm':
            shape_key = metric, module, hashlib.sha256(json_bytes(points)).digest()
        if shape_key not in shape_ids:
            shape_ids[shape_key] = len(shapes)
            shapes.append(points)
            widths.append(sum(2 * math.prod(map(len, toggle_ranges(bounds))) for _, _, bounds in points)
                          if metric == 'toggle' else len(points))
        shape_id = shape_ids[shape_key]
        groups.append([metric, module, instance, shape_id, checksum, widths[shape_id]])
    groups.sort(key=lambda group: (group[0], group[2]))
    offset = 0
    for group in groups:
        group.append(offset)
        offset += group[5]
    index = {'version': VERSION, 'build_id': build_id, 'layout_id': layout_id, 'bit_count': offset, 'groups': groups}
    write_compressed(args.points, json_bytes(index), b'\n', json_bytes({'source': vdb.source_files(), 'shapes': shapes}))
    print(f'{offset:,} points in {len(shapes):,} shapes and {len(groups):,} metric/instance groups')


def load_index(path, *, descriptors=False):
    with lzma.open(path, 'rt', encoding='utf-8') as stream:
        index = json.loads(stream.readline())
        if index.get('version') != VERSION:
            raise ValueError(f'{path}: unsupported point table version')
        if descriptors:
            index.update(json.load(stream))
    return index


def load_bitmap(path, index):
    with lzma.open(path, 'rb') as stream:
        header = stream.read(HEADER.size)
        if len(header) != HEADER.size:
            raise ValueError(f'{path}: truncated bitmap header')
        magic, build_id, size = HEADER.unpack(header)
        if magic != MAGIC or build_id.hex() != index['build_id'] or size != index['bit_count']:
            raise ValueError(f'{path}: bitmap format, build ID or point count does not match point table')
        width = (size + 7) // 8
        payload = stream.read(width + 1)
    value = int.from_bytes(payload, 'big')
    if len(payload) != width or value.bit_length() > size:
        raise ValueError(f'{path}: invalid bitmap payload')
    return value


def write_bitmap(path, index, value):
    size = index['bit_count']
    header = HEADER.pack(MAGIC, bytes.fromhex(index['build_id']), size)
    write_compressed(path, header, value.to_bytes((size + 7) // 8, 'big'))


def bitmap_string(value, index):
    return format(value, f'0{index["bit_count"]}b') if index['bit_count'] else ''


def capture_identity(points, vdb):
    files = [(str(path.relative_to(vdb.root)), executable_digest(path)) for path in vdb.static_files]
    return hashlib.sha256(json_bytes(['capture-v1', executable_digest(points), files])).hexdigest()


def capture_index(points, vdb, cache):
    if cache is None:
        return load_index(points), vdb.fingerprint()

    identity = capture_identity(points, vdb)
    try:
        saved = json.loads(cache.read_bytes())
    except (FileNotFoundError, ValueError):
        saved = None
    if isinstance(saved, dict) and saved.get('identity') == identity and isinstance(saved.get('index'), dict):
        index = saved['index']
        if index.get('version') == VERSION and 'layout_id' in index:
            return index, index['layout_id']

    index = load_index(points)
    fingerprint = vdb.fingerprint()
    if fingerprint != index['layout_id']:
        raise ValueError(f'{vdb.root}: VDB layout does not match the point table')
    if identity != capture_identity(points, Vdb(vdb.root)):
        raise ValueError(f'{vdb.root}: coverage inputs changed during validation')

    with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(json_bytes({'identity': identity, 'index': index}))
            temporary.close()
            os.replace(pending, cache)
        finally:
            pending.unlink(missing_ok=True)
    return index, fingerprint


def native_vectors(vdb, test, index, *, merged=False, layout_id=None):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', test) or test in ('.', '..'):
        raise ValueError(f'Invalid VCS test name {test!r}')
    if (vdb.fingerprint() if layout_id is None else layout_id) != index['layout_id']:
        raise ValueError(f'{vdb.root}: VDB layout does not match the point table')
    per_metric = {metric: vdb.hits(test, metric) for metric in METRICS}
    for metric, module, instance, shape, checksum, width, offset in index['groups']:
        row = per_metric[metric].pop(instance, None)
        if row is None:
            raise ValueError(f'{test}: missing {metric} vector for {instance}')
        bits, actual_checksum = row
        checksum_differs = checksum is not None and actual_checksum is not None and actual_checksum != checksum
        if len(bits) != width or (not merged and checksum_differs):
            raise ValueError(f'{test}: incompatible {metric} vector for {instance} ({module}), '
                             f'expected {width} bits and checksum {checksum}, got {len(bits)} and {actual_checksum}')
        yield metric, module, instance, shape, offset, bits
    for metric, extra in per_metric.items():
        if extra:
            raise ValueError(f'{test}: unexpected {metric} vector for {next(iter(extra))}')


def capture(args):
    vdb = Vdb(args.vdb)
    index, layout_id = capture_index(args.points, vdb, getattr(args, 'cache', None))
    bits = ''.join(row[-1] for row in native_vectors(vdb, args.test, index, layout_id=layout_id))
    write_bitmap(args.output, index, int(bits or '0', 2))
    print(f'{len(bits):,} points, {bits.count("1"):,} hits in {args.output}')


def merge(args):
    index = load_index(args.points)
    union = 0
    for path in args.inputs:
        union |= load_bitmap(path, index)
    write_bitmap(args.output, index, union)
    print(f'Merged {len(args.inputs)} bitmaps, {bin(union).count("1"):,} hits in {args.output}')


def verify(args):
    index = load_index(args.points)
    bitmap = bitmap_string(load_bitmap(args.hits, index), index)
    counts = {metric: [0, 0] for metric in METRICS}
    first_difference = None
    for metric, _, instance, _, offset, expected in native_vectors(Vdb(args.vdb), args.test, index, merged=args.urg):
        actual = bitmap[offset:offset + len(expected)]
        counts[metric][0] += len(expected)
        if actual != expected:
            for native_index, (saved, reference) in enumerate(zip(actual, expected)):
                if saved != reference:
                    counts[metric][1] += 1
                    if first_difference is None:
                        first_difference = f'{metric} {instance}[{native_index}]: {saved} != {reference}'
    for metric, (points, differences) in counts.items():
        print(f'{metric:<9} {points:>10,} points   {differences:>10,} differences')
    if first_difference:
        raise ValueError(f'First mismatch: {first_difference}')


def selected_groups(index, args, *, include_descendants=False):
    subtree_prefix = args.instance + '.' if include_descendants else None
    for group in index['groups']:
        metric, module, instance, *_ = group
        if ((not args.metric or metric in args.metric) and (not args.module or module == args.module)
                and (not args.instance or instance == args.instance
                     or (subtree_prefix and instance.startswith(subtree_prefix)))):
            yield group


def module_unions(groups, bitmap):
    unions = {}
    for metric, module, _, shape, _, width, offset in groups:
        key = metric, module, shape, width
        bits = int(bitmap[offset:offset + width] or '0', 2)
        unions[key] = unions.get(key, 0) | bits
    return unions


def vectors(args):
    index = load_index(args.points)
    bitmap = bitmap_string(load_bitmap(args.hits, index), index)
    writer = csv.writer(sys.stdout)
    if not args.module_union:
        writer.writerow(('metric', 'module', 'instance', 'shape', 'offset', 'hits'))
        for metric, module, instance, shape, _, width, offset in selected_groups(index, args):
            writer.writerow((metric, module, instance, shape, offset, bitmap[offset:offset + width]))
        return

    unions = module_unions(selected_groups(index, args), bitmap)
    writer.writerow(('metric', 'module', 'shape', 'hits'))
    for (metric, module, shape, width), hits in sorted(unions.items()):
        writer.writerow((metric, module, shape, format(hits, f'0{width}b') if width else ''))


def summary(args):
    index = load_index(args.points)
    bitmap = bitmap_string(load_bitmap(args.hits, index), index)
    counts = {}
    if args.scope in ('module', 'both'):
        unions = module_unions(selected_groups(index, args), bitmap)
        for (metric, module, _, width), bits in unions.items():
            totals = counts.setdefault(('module', module, ''), {})
            hits, points = totals.get(metric, (0, 0))
            totals[metric] = hits + bin(bits).count('1'), points + width
    if args.scope in ('instance', 'both'):
        for metric, module, instance, _, _, width, offset in selected_groups(index, args):
            totals = counts.setdefault(('instance', module, instance), {})
            totals[metric] = bitmap.count('1', offset, offset + width), width

    metrics = [metric for metric in METRICS if not args.metric or metric in args.metric]
    fields = [f'{metric}_{suffix}' for metric in metrics for suffix in ('hits', 'points', 'pct')]
    writer = csv.writer(sys.stdout)
    writer.writerow(('scope', 'module', 'instance', *fields))
    for key, totals in sorted(counts.items(), key=lambda item: (item[0][1], item[0][2])):
        row = list(key)
        for metric in metrics:
            hits, points = totals.get(metric, (0, 0))
            row.extend((hits, points, f'{100 * hits / points:.2f}' if points else ''))
        writer.writerow(row)


def resolve_locations(point, source):
    def resolved(file_id, line):
        name = source['paths'].get(file_id)
        return [str(Path(source['base']) / name) if name else '', line]

    result = {**point, 'locations': [resolved(*location) for location in point['locations']]}
    if 'statements' in point:
        result['statements'] = [resolved(*location) for location in point['statements']]
    if 'decisions' in point:
        result['decisions'] = [{**decision, 'location': resolved(*decision['location']),
                                'items': [{**item, 'location': resolved(*item['location'])}
                                          for item in decision['items']]} for decision in point['decisions']]
    return result


def query(args):
    index = load_index(args.points, descriptors=True)
    bitmap = bitmap_string(load_bitmap(args.hits, index), index)
    writer = csv.writer(sys.stdout)
    writer.writerow(('metric', 'module', 'instance', 'native_index', 'point_id', 'hit', 'file', 'line', 'point'))
    for metric, module, instance, shape, _, _, offset in selected_groups(
            index, args, include_descendants=args.include_descendants):
        points = index['shapes'][shape]
        if metric == 'toggle':
            points = toggle_points(points)
        for native_index, point in enumerate(points):
            point_id = offset + native_index
            point = resolve_locations(point, index['source'])
            file, line = next(iter(point['locations']), ('', 0))
            writer.writerow((metric, module, instance, native_index, point_id, bitmap[point_id], file, line,
                             json_bytes(point).decode()))


def main():
    parser = argparse.ArgumentParser(description='Index and merge native OpenC910 VCS binary code coverage')
    commands = parser.add_subparsers(required=True)
    build = commands.add_parser('index', help='create the shared point table for a VCS build')
    build.add_argument('vdb', type=Path)
    build.add_argument('points', type=Path)
    build.add_argument('--simv', type=Path)
    build.set_defaults(action=build_index)
    export = commands.add_parser('capture', help='save one VDB test as a compressed bitmap')
    export.add_argument('points', type=Path)
    export.add_argument('vdb', type=Path)
    export.add_argument('test')
    export.add_argument('output', type=Path)
    export.add_argument('--cache', type=Path, help='reuse validated point-table data for unchanged inputs')
    export.set_defaults(action=capture)
    union = commands.add_parser('merge', help='take the bitwise union of compatible bitmaps')
    union.add_argument('points', type=Path)
    union.add_argument('output', type=Path)
    union.add_argument('inputs', type=Path, nargs='+')
    union.set_defaults(action=merge)
    compare = commands.add_parser('verify', help='compare each bit with a VDB test')
    compare.add_argument('points', type=Path)
    compare.add_argument('hits', type=Path)
    compare.add_argument('vdb', type=Path)
    compare.add_argument('test')
    compare.add_argument('--urg', action='store_true', help='compare against a test merged by URG')
    compare.set_defaults(action=verify)
    for name, action in (('vectors', vectors), ('query', query), ('summary', summary)):
        reader = commands.add_parser(name, help=f'export {name} as CSV')
        reader.add_argument('points', type=Path)
        reader.add_argument('hits', type=Path)
        reader.add_argument('--metric', choices=METRICS, action='append')
        reader.add_argument('--module')
        reader.add_argument('--instance')
        if action is vectors:
            reader.add_argument('--module-union', action='store_true')
        if action is query:
            reader.add_argument('--include-descendants', action='store_true',
                                help='export all points in the subtree rooted at --instance')
        if action is summary:
            reader.add_argument('--scope', choices=('both', 'module', 'instance'), default='both')
        reader.set_defaults(action=action)
    args = parser.parse_args()
    if args.action is query and args.include_descendants and (not args.instance or args.module):
        parser.error('--include-descendants requires --instance and cannot be combined with --module')
    try:
        args.action(args)
    except (ValueError, KeyError, OSError, EOFError, lzma.LZMAError) as error:
        parser.exit(1, f'{parser.prog}: {error}\n')


if __name__ == '__main__':
    main()
