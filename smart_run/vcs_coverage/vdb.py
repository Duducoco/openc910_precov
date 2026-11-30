import gzip
import hashlib
import xml.etree.ElementTree as ET
from itertools import product


METRICS = {
    'line': ('line', 'linedef', 'lineinst'),
    'branch': ('branch', 'branch_def', 'branch_inst'),
    'condition': ('cond', 'conddef', 'condinst'),
    'toggle': ('tgl', 'tgldef', 'tglinst'),
    'fsm': ('fsm', 'fsmdef', 'fsminst'),
}


def content(path):
    data = path.read_bytes()
    return gzip.decompress(data) if data.startswith(b'\x1f\x8b') else data


def xml(path):
    return ET.fromstring(content(path))


def location(node, line_key, file_key='file_id'):
    return [node.get(file_key), int(node.get(line_key, '0'))]


def line_points(shape):
    blocks = sorted(shape.iter('linebb'), key=lambda node: int(node.get('index')))
    for index, block in enumerate(blocks):
        if int(block.get('index')) != index:
            raise ValueError('VCS Line block indices are not contiguous')
        yield {'locations': [location(block, 'line_num')],
               'statements': [location(stmt, 'line_num') for stmt in block.iter('linestmt')
                              if stmt.get('line_ignore') == '0'],
               'signature': block.get('bbsig'), 'generate': block.get('generate_info'),
               'ignored': block.get('line_ignore') != '0'}


def branch_points(shape):
    for spec in shape.iter('branch_spec'):
        paths = sorted(spec.findall('branch_vector'), key=lambda node: int(node.get('id')), reverse=True)
        if [int(path.get('id')) for path in reversed(paths)] != list(range(int(spec.get('totalbranches')))):
            raise ValueError('VCS Branch path indices are not contiguous')
        decisions = [{'index': int(node.get('index')), 'expression': node.get('exprstr'),
                      'location': location(node, 'id'), 'false_line': node.get('false_clause_line'),
                      'items': [{'index': int(item.get('index')), 'name': item.get('name'),
                                 'location': location(item, 'line_num')} for item in node.findall('branch_citem')]}
                     for node in spec if node.tag in ('branch_expr', 'branch_cexpr')]
        for path in paths:
            yield {'locations': [decision['location'] for decision in decisions],
                   'spec': spec.get('id'), 'path': int(path.get('id')), 'mask': path.get('vector'),
                   'generate': spec.get('generate_info'), 'decisions': decisions}


def condition_points(shape):
    expressions = sorted(((int(node.get('condregid')), spec, node)
                          for spec in shape.iter('condspec') for node in spec.iter('expr_monitored')),
                         key=lambda entry: entry[0])
    for expected, (identifier, spec, node) in enumerate(expressions, 1):
        table = node.find('truth_table')
        rows, columns = int(table.get('nrows')), int(table.get('ncols'))
        values = table.get('vecs')
        if expected != identifier or columns < 1 or len(values) != rows * columns:
            raise ValueError(f'VCS Condition expression {identifier} has an inconsistent truth table')
        operands = [child.get('exprstr') for child in node if child.tag.startswith('expr_')]
        for row in reversed(range(rows)):
            yield {'locations': [location(spec, 'lines', 'file')], 'expression_id': identifier,
                   'expression': node.get('exprstr'), 'operands': operands, 'row': row,
                   'values': values[row * columns:(row + 1) * columns], 'generate': spec.get('generate_info')}


def toggle_runs(shape):
    for node in shape.find('tglshape'):
        if node.get('excluded') != '0':
            continue
        name = node.get('name')
        if node.tag == 'node':
            bounds = ()
        elif node.tag == 'vectornode':
            bounds = (int(node.get('left')), int(node.get('right')))
        elif node.tag == 'arrays':
            bounds = tuple(map(int, (node.get('unpackedrange') + ' ' + node.get('packedrange')).split()))
        else:
            raise ValueError(f'Unsupported VCS Toggle shape {node.tag}')
        yield [location(node, 'line_num', 'file'), name, bounds]


def toggle_ranges(bounds):
    return [range(min(left, right), max(left, right) + 1) for left, right in zip(bounds[::2], bounds[1::2])]


def toggle_points(runs):
    for source, name, bounds in runs:
        ranges = toggle_ranges(bounds)
        for indices in product(*ranges):
            signal = name + ''.join(f'[{index}]' for index in indices)
            for direction in ('0->1', '1->0'):
                yield {'locations': [source], 'signal': signal, 'direction': direction}


def fsm_points(shape, instance, parameters):
    for machine in shape.iter('fsmfsm'):
        register = machine.get('name')
        states = {}
        aliases = {}
        for state in machine.findall('state'):
            name, value = state.get('name'), state.get('value')
            if value == 'parameterized':
                key = f'{instance}.{name}'
                if key not in parameters:
                    raise ValueError(f'Missing VCS FSM parameter {key}')
                value = parameters[key]
            encoding = int(value, 16)
            aliases[state.get('id')] = encoding
            if encoding in states:
                continue
            states[encoding] = name
            yield {'locations': [[shape.get('file'), int(state.get('line'))]], 'register': register,
                   'kind': 'state', 'target': name, 'encoding': encoding}
        transitions = set()
        for arc in machine.findall('transition'):
            source, target = aliases[arc.get('fromid')], aliases[arc.get('toid')]
            if source == target or (source, target) in transitions:
                continue
            transitions.add((source, target))
            yield {'locations': [[shape.get('file'), int(arc.get('line'))]], 'register': register,
                   'kind': 'transition', 'source': states[source], 'target': states[target]}


POINTS = {'line': line_points, 'branch': branch_points, 'condition': condition_points, 'toggle': toggle_runs}


class Vdb:
    def __init__(self, root):
        self.root = root
        self.database = root / 'snps/coverage/db'
        self.static_files = sorted([
            *self.database.glob('shape/*.xml'),
            *(self.database / name for name in ('design/verilog.design.xml', 'auxiliary/verilog.sourceinfo.xml',
                                                'auxiliary/verilog.instance_parameters.txt')),
            root / '.cmoptions', root / '.vdb_version',
        ])

    def fingerprint(self):
        digest = hashlib.sha256()
        for path in self.static_files:
            data = content(path)
            digest.update(str(path.relative_to(self.root)).encode() + b'\0' + hashlib.sha256(data).digest())
        return digest.hexdigest()

    def shapes(self, native, suffix):
        return xml(self.database / f'shape/{native}.verilog.{suffix}.xml')

    def instances(self):
        definitions = list(xml(self.database / 'design/verilog.design.xml').iter('srcdef'))
        modules = {definition.get('id'): definition.get('name') for definition in definitions}
        nodes = {inst.get('id'): (inst.get('name'), inst.get('pid'), definition.get('name'))
                 for definition in definitions for inst in definition.findall('srcinst')}
        paths = {}

        def full_name(identifier):
            if identifier not in paths:
                name, parent, _ = nodes[identifier]
                paths[identifier] = f'{full_name(parent)}.{name}' if parent in nodes else name
            return paths[identifier]

        return modules, {identifier: (full_name(identifier), node[2]) for identifier, node in nodes.items()}

    def layout(self):
        modules, instances = self.instances()
        instance_modules = dict(instances.values())
        for metric, (native, shape_tag, binding_tag) in METRICS.items():
            shapes = self.shapes(native, 'shape')
            if metric == 'fsm':
                parameters = dict(line.split('\x01', 1) for line in
                                  (self.database / 'auxiliary/verilog.instance_parameters.txt').read_text().splitlines())
                for shape in shapes.iter(shape_tag):
                    for binding in shape.findall(binding_tag):
                        instance = binding.get('name')
                        yield metric, instance, shape.get('name'), None, list(fsm_points(shape, instance, parameters))
                continue

            bindings = {node.get('name'): node.get('chksum') for node in
                        self.shapes(native, 'info').iter('instance_data')}
            by_checksum = {}
            module_checksums = {}
            for shape in shapes.iter(shape_tag):
                module = (shape.get('name').partition(' ( parameter ')[0] if metric == 'toggle'
                          else modules[shape.get('id')])
                checksum = shape.get('chksum')
                key = module, checksum
                if key in by_checksum:
                    raise ValueError(f'Duplicate VCS {metric} shape for {module} ({checksum})')
                by_checksum[key] = list(POINTS[metric](shape))
                module_checksums.setdefault(module, []).append(checksum)
                if metric in ('branch', 'condition'):
                    for binding in shape.findall(binding_tag):
                        instance, bound_module = instances[binding.get('id')]
                        if module != bound_module:
                            raise ValueError(f'Inconsistent VCS {metric} shape binding for {instance}')
                        bindings[instance] = checksum
            if metric == 'branch':
                for instance, module in instance_modules.items():
                    checksums = module_checksums.get(module, ())
                    if len(checksums) == 1:
                        bindings.setdefault(instance, checksums[0])
            for instance, checksum in bindings.items():
                module = instance_modules[instance]
                yield metric, instance, module, checksum, by_checksum[module, checksum]

    def source_files(self):
        source = xml(self.database / 'auxiliary/verilog.sourceinfo.xml')
        return {'base': source.get('name'), 'paths': {node.get('id'): node.get('name') for node in source.iter('fileinfo')}}

    def hits(self, test, metric):
        native = METRICS[metric][0]
        data = xml(self.database / f'testdata/{test}/{native}.verilog.data.xml')
        if data.get('count') != '0':
            raise ValueError(f'{test}: expected binary VCS {metric} coverage (count=0)')
        rows = {}
        for row in data.iter('instance_data'):
            instance, bits = row.get('name'), row.get('value', '')
            if not instance or instance in rows or set(bits) - {'0', '1'}:
                raise ValueError(f'{test}: invalid or duplicate VCS {metric} vector for {instance}')
            rows[instance] = bits, row.get('chksum')
        return rows
