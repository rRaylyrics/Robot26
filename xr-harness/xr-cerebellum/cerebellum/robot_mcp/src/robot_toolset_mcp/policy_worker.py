"""Small Python policy language. Only JSON values, computation and named RAP calls."""
import ast
import builtins
import json
from pathlib import Path
import runpy
import sys

BUILTINS = ('abs', 'all', 'any', 'bool', 'dict', 'enumerate', 'float', 'int', 'len',
            'list', 'max', 'min', 'range', 'round', 'sorted', 'str', 'sum', 'tuple', 'zip')
METHODS = {'get', 'items', 'keys', 'values', 'append', 'extend', 'copy', 'pop'}
NODES = (ast.Module, ast.Expr, ast.Assign, ast.AugAssign, ast.If, ast.For, ast.While,
         ast.Break, ast.Continue, ast.Pass, ast.FunctionDef, ast.arguments, ast.arg,
         ast.Return, ast.Assert, ast.Name, ast.Load, ast.Store, ast.Constant,
         ast.List, ast.Tuple, ast.Dict, ast.Subscript, ast.Slice, ast.BinOp,
         ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call, ast.keyword,
         ast.Attribute, ast.ListComp, ast.DictComp, ast.GeneratorExp, ast.comprehension,
         ast.operator, ast.unaryop, ast.boolop, ast.cmpop)


def validate(code, tools):
    tree = ast.parse(code)
    functions = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    for node in ast.walk(tree):
        if not isinstance(node, NODES):
            raise ValueError(f'Unsupported policy syntax: {type(node).__name__}')
        if isinstance(node, (ast.Name, ast.arg, ast.FunctionDef)):
            name = getattr(node, 'id', getattr(node, 'arg', getattr(node, 'name', '')))
            if name.startswith('_'):
                raise ValueError('Private names are not available')
        if isinstance(node, ast.Attribute):
            if not (isinstance(node.value, ast.Name) and node.value.id == 'rap' and node.attr in tools) and node.attr not in METHODS:
                raise ValueError('Only advertised rap.<tool> calls and simple container methods are available')
        if isinstance(node, ast.Call) and not isinstance(node.func, ast.Attribute):
            if not isinstance(node.func, ast.Name) or node.func.id not in {*BUILTINS, 'print', 'triangulate', *functions}:
                raise ValueError('Only policy functions, numeric builtins and RAP calls are available')
        if isinstance(node, ast.FunctionDef) and node.decorator_list:
            raise ValueError('Decorators are not available')
    return tree


def send(message):
    sys.stdout.write(json.dumps(message, allow_nan=False) + '\n')
    sys.stdout.flush()


class Rap:
    def __getattr__(self, name):
        def call(**arguments):
            send({'tool': name, 'arguments': arguments})
            response = json.loads(sys.stdin.readline())
            if 'error' in response:
                raise RuntimeError(response['error'])
            return response['value']
        return call


def main():
    request = json.loads(sys.stdin.readline())
    # The child inherits no model credentials. OS limits complement the small language;
    # this is not a general-purpose Python shell or a multi-tenant security sandbox.
    if sys.platform == 'linux':
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (request['cpu_seconds'], request['cpu_seconds']))
    try:
        tree = validate(request['code'], request['tools'])
        scope = {'__builtins__': {k: getattr(builtins, k) for k in BUILTINS},
                 'rap': Rap(), 'inputs': request['inputs'], 'result': None,
                 'triangulate': runpy.run_path(str(Path(__file__).with_name('policy_geometry.py')))['triangulate'],
                 'print': lambda *args: send({'stdout': ' '.join(map(str, args))[:4096]})}
        exec(compile(tree, '<rap-policy>', 'exec'), scope)
        send({'result': scope['result']})
    except Exception as exc:
        send({'error': f'{type(exc).__name__}: {exc}'})


if __name__ == '__main__':
    main()
