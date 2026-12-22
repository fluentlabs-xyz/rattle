# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Wrap official WAST scenarios so the operation runs through a Rattle -> Wasm intrinsic call."""

import json


def parse(text):
    tokens = []
    i = 0
    while i < len(text):
        if text[i].isspace():
            i += 1
        elif text.startswith(";;", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end + 1
        elif text.startswith("(;", i):
            depth = 1
            i += 2
            while depth and i < len(text):
                if text.startswith("(;", i):
                    depth += 1
                    i += 2
                elif text.startswith(";)", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
        elif text[i] == '"' or text.startswith('$"', i):
            start = i
            i += 2 if text[i] == "$" else 1
            while i < len(text):
                if text[i] == "\\":
                    i += 2
                elif text[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            tokens.append(text[start:i])
        elif text[i] in "()":
            tokens.append(text[i])
            i += 1
        else:
            start = i
            while i < len(text) and not text[i].isspace() and text[i] not in '()"' and not text.startswith(";;", i):
                i += 1
            tokens.append(text[start:i])
    stack = [[]]
    for token in tokens:
        if token == "(":
            stack.append([])
        elif token == ")":
            if len(stack) < 2:
                raise ValueError("unbalanced WAST")
            value = stack.pop()
            stack[-1].append(value)
        else:
            stack[-1].append(token)
    if len(stack) != 1:
        raise ValueError("unbalanced WAST")
    return stack[0]


def render(node):
    if isinstance(node, list):
        return "(" + " ".join(map(render, node)) + ")"
    # Preserve the UTF-8 bytes while accepting upstream bidi/control-name tests in
    # parsers whose default lexer rejects raw confusing Unicode characters.
    if node.startswith(('"', '$"')):
        return "".join("".join("\\{:02x}".format(b) for b in c.encode("utf-8")) if ord(c) >= 127 else c for c in node)
    return node


def fields(node, name):
    return [child for child in node if isinstance(child, list) and child and child[0] == name]


def flat(node):
    if isinstance(node, list):
        for item in node:
            yield from flat(item)
    else:
        yield node


def module_info(module):
    typedefs, named_types = [], {}
    functions, named_functions, exports = [], {}, {}

    def add_type(node):
        name = node[1] if isinstance(node[1], str) else None
        shape = node[2] if name else node[1]
        if name:
            named_types[name] = len(typedefs)
        typedefs.append(shape)

    for field in module[1:]:
        if isinstance(field, list) and field:
            if field[0] == "type":
                add_type(field)
            elif field[0] == "rec":
                for ty in field[1:]:
                    add_type(ty)

    def signature(node):
        results = [ty for result in fields(node, "result") for ty in result[1:]]
        use = fields(node, "type")
        if not results and use:
            index = use[0][1]
            shape = typedefs[named_types[index] if index.startswith("$") else int(index)]
            while isinstance(shape, list) and shape and shape[0] in ("sub", "final"):
                shape = shape[-1]
            if isinstance(shape, list) and shape[0] == "func":
                results = [ty for result in fields(shape, "result") for ty in result[1:]]
        return results

    for field in module[1:]:
        if not isinstance(field, list) or not field:
            continue
        if field[0] == "import":
            raise ValueError("standalone fixture cannot import another instance")
        if field[0] == "func":
            index = len(functions)
            if len(field) > 1 and isinstance(field[1], str) and field[1].startswith("$"):
                named_functions[field[1]] = index
            functions.append(signature(field))
            for export in fields(field, "export"):
                exports[export[1]] = index
        elif field[0] == "export" and field[2][0] == "func":
            exports[field[1]] = field[2][1]
    for name, index in list(exports.items()):
        if isinstance(index, str):
            exports[name] = named_functions[index] if index.startswith("$") else int(index)
    return functions, exports


def nullable(ty):
    if isinstance(ty, list):
        if ty[0] != "ref":
            raise ValueError("unsupported fixture result type " + render(ty))
        return ["ref", "null", ty[-1]], ["ref.null", ty[-1]]
    if ty in ("i32", "i64", "f32", "f64"):
        return ty, [ty + ".const", "0"]
    if ty == "v128":
        return ty, ["v128.const", "i32x4", "0", "0", "0", "0"]
    if ty.endswith("ref"):
        heap = {"funcref": "func", "externref": "extern", "nullref": "none",
                "nullfuncref": "nofunc", "nullexternref": "noextern", "nullexnref": "noexn"}.get(ty, ty[:-3])
        return ty, ["ref.null", heap]
    raise ValueError("unsupported fixture result type " + str(ty))


def wrap(module, assertions):
    functions, exports = module_info(module)
    declarations = [render(field) for field in module[1:] if isinstance(field, list)]
    dispatch = []
    rewritten = []
    for index, assertion in enumerate(assertions):
        action = assertion[1]
        if action[0] != "invoke" or not action[1].startswith('"'):
            raise ValueError("fixture must invoke its current instance")
        if any(arg[0] not in ("i32.const", "i64.const", "f32.const", "f64.const", "v128.const", "ref.null") for arg in action[2:]):
            raise ValueError("fixture uses a host reference as an argument")
        function_id = exports[action[1]]
        results = [nullable(ty) for ty in functions[function_id]]
        for slot, (ty, initial) in enumerate(results):
            declarations.append("(global $__result_{}_{} (mut {}) {})".format(index, slot, render(ty), render(initial)))
            declarations.append('(export "__result_{}_{}" (global $__result_{}_{}))'.format(index, slot, index, slot))
            if ty == "v128":
                for lane in (0, 1):
                    declarations.append('(func (export "__bits_{}_{}_{}") (result i64) (i64x2.extract_lane {} (global.get $__result_{}_{})))'.format(index, slot, lane, lane, index, slot))
        invoke = "(call {} {})".format(function_id, " ".join(map(render, action[2:])))
        stores = " ".join("(global.set $__result_{}_{})".format(index, slot) for slot in reversed(range(len(results))))
        dispatch.append("(if (i32.eq (local.get $a0) (i32.const {})) (then {} {} (return (i32.const 0))))".format(index, invoke, stores))
        return_types = "" if not results else "(result {})".format(" ".join(render(ty) for ty, _ in results))
        reads = " ".join("(global.get $__result_{}_{})".format(index, slot) for slot in range(len(results)))
        declarations.append('(func (export "__case_{}") {} (drop (call $export___rattle_probe (i32.const {}))) {})'.format(index, return_types, index, reads))
        rewritten.append([assertion[0], ["invoke", '"__case_{}"'.format(index)], *assertion[2:]])
    manifest = {
        "version": 1, "builtins": False,
        "declarations": declarations,
        "functions": [{"name": "dispatch", "params": ["u32"], "result": "u32", "body": "\n".join(dispatch) + "\nunreachable"}],
    }
    source = "pub fn __rattle_probe(case: u32) -> u32 { core::wasm::dispatch(case) }\n"
    return manifest, source, rewritten


def candidates(path):
    current = None
    index = 0
    for command in parse(path.read_text()):
        if not isinstance(command, list) or not command:
            continue
        if command[0] == "module":
            if current and current["assertions"]:
                yield current
            current = None
            index += 1
            # Quoted and binary modules are parser/validator cases, not backend operations.
            if len(command) > 1 and isinstance(command[1], str) and not command[1].startswith("$"):
                continue
            current = {"name": "{}:{}".format(path.name, index), "module": command, "assertions": []}
        elif current and command[0] in ("assert_return", "assert_trap", "assert_exhaustion"):
            if isinstance(command[1], list) and command[1][0] == "invoke":
                current["assertions"].append(command)
        elif command[0] == "invoke":
            # Stateful setup without an assertion is preserved as an assertion of no result.
            if current:
                current["assertions"].append(["assert_return", command])
    if current and current["assertions"]:
        yield current
