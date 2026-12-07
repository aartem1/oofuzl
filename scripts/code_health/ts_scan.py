"""Kotlin and Swift reader on tree-sitter: functions with their nesting depth,
declarations, imports and the identifiers each file uses.

Runs as a separate process under the plugin's own tree-sitter environment
(`treesitter.py` installs it), not under the interpreter that runs
`measure.py`: the grammars are compiled wheels the measurer does not need to
import. Standalone on purpose -- it imports nothing from `code_health`.

Input: `ts_scan.py <repo_root>` with one relative path per stdin line.
Output: one JSON object per file on stdout.

Nesting, the rule this file exists for. lizard counts every `when` branch and
every `case` as one more level (references/tools.md); a human reads a
`when`/`switch` as one decision. Here a level is added by:

- Kotlin: `if` (an `else if` continues the same chain), `when`, `for`,
  `while`, `do`-`while`, `try` (`catch`/`finally` are the same level);
- Swift: `if` (`else if` continues the chain, `if let` is an `if`), `guard`,
  `switch`, `for`, `while`, `repeat`-`while`, `do` (`catch` is the same level).

The branches of a `when`/`switch` are not levels. A lambda or closure is not
a level either: `items.forEach { if (it) ... }` is one `if` deep, the same
way Sonar's S134 reads it, and a Compose `Column { Row { ... } }` is layout,
not control flow. A nested function, anonymous function, class or object is
measured on its own, starting back at 0 -- the Python rule (`pyast.py`).

A function whose own subtree holds a parse error gets `nesting: null`: a
number taken from a tree the grammar could not read is not a measurement.
"""

import json
import sys

import tree_sitter
import tree_sitter_kotlin
import tree_sitter_swift

KOTLIN = {
    "functions": {"function_declaration", "secondary_constructor", "anonymous_initializer",
                  "getter", "setter", "anonymous_function"},
    # Bodies that are measured on their own and never counted in the parent.
    "separate": {"function_declaration", "secondary_constructor", "anonymous_initializer",
                 "getter", "setter", "anonymous_function", "class_declaration",
                 "object_declaration", "companion_object", "object_literal"},
    "levels": {"if_expression", "when_expression", "for_statement", "while_statement",
               "do_while_statement", "try_expression"},
    "if": "if_expression",
}
SWIFT = {
    # A `subscript` is not listed: its body is a `computed_property` that
    # starts on the same line, and that is the row lizard's line joins to.
    "functions": {"function_declaration", "init_declaration", "deinit_declaration",
                  "computed_property", "computed_getter",
                  "computed_setter", "computed_modify", "willset_clause", "didset_clause"},
    "separate": {"function_declaration", "init_declaration", "deinit_declaration",
                 "computed_property", "computed_getter",
                 "computed_setter", "computed_modify", "willset_clause", "didset_clause",
                 "class_declaration", "protocol_declaration"},
    "levels": {"if_statement", "guard_statement", "switch_statement", "for_statement",
               "while_statement", "repeat_while_statement", "do_statement"},
    "if": "if_statement",
}


def nesting(node, rules):
    """The deepest chain of levels inside `node`'s own body."""
    best = 0
    # (node, depth, is_else_if): an `if` that is the direct child of an `if`
    # is its `else if`, which stays on the parent's level.
    stack = [(child, 0) for child in node.children]
    while stack:
        current, depth = stack.pop()
        kind = current.type
        if kind in rules["separate"]:
            continue
        if kind in rules["levels"]:
            parent = current.parent
            chained = (kind == rules["if"] and parent is not None
                       and parent.type == rules["if"] and _is_else_branch(current, parent))
            if not chained:
                depth += 1
            best = max(best, depth)
        for child in current.children:
            stack.append((child, depth))
    return best


def _is_else_branch(node, parent):
    """True when `node` comes after the `else` keyword of `parent`."""
    seen_else = False
    for child in parent.children:
        if child.type == "else":
            seen_else = True
        elif child.id == node.id:
            return seen_else
    return False


def _has_error(node):
    return node.has_error


def _name(node, source):
    named = node.child_by_field_name("name")
    if named is not None:
        return named.text.decode("utf-8", "replace")
    for child in node.named_children:
        if child.type in ("identifier", "simple_identifier", "type_identifier"):
            return child.text.decode("utf-8", "replace")
    return None


def _body_line(node):
    """First line of the body: the lines from the node's start to here are
    the signature, where lizard may place the function's start."""
    for child in node.children:
        if child.type in ("function_body", "block", "statements", "class_body"):
            return child.start_point[0] + 1
    return node.start_point[0] + 1


def functions(root, rules, source):
    out = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in rules["functions"]:
            out.append({
                "kind": node.type,
                "name": _name(node, source),
                "start_line": node.start_point[0] + 1,
                "body_line": _body_line(node),
                "end_line": node.end_point[0] + 1,
                "nesting": None if _has_error(node) else nesting(node, rules),
            })
        stack.extend(node.children)
    out.sort(key=lambda row: (row["start_line"], row["end_line"]))
    return out


def parser_for(path):
    if path.endswith(".kt") or path.endswith(".kts"):
        return tree_sitter.Parser(tree_sitter.Language(tree_sitter_kotlin.language())), KOTLIN
    if path.endswith(".swift"):
        return tree_sitter.Parser(tree_sitter.Language(tree_sitter_swift.language())), SWIFT
    return None, None


def scan_file(root_dir, rel, parsers):
    ext = rel.rsplit(".", 1)[-1]
    if ext not in parsers:
        return None
    parser, rules = parsers[ext]
    try:
        with open("%s/%s" % (root_dir, rel), "rb") as fh:
            source = fh.read()
    except OSError as exc:
        return {"file": rel, "error": str(exc)}
    tree = parser.parse(source)
    return {
        "file": rel,
        "parse_error": tree.root_node.has_error,
        "functions": functions(tree.root_node, rules, source),
    }


def main(argv):
    root_dir = argv[1]
    kotlin = tree_sitter.Parser(tree_sitter.Language(tree_sitter_kotlin.language()))
    swift = tree_sitter.Parser(tree_sitter.Language(tree_sitter_swift.language()))
    parsers = {"kt": (kotlin, KOTLIN), "kts": (kotlin, KOTLIN), "swift": (swift, SWIFT)}
    out = sys.stdout
    for line in sys.stdin:
        rel = line.rstrip("\n")
        if not rel:
            continue
        row = scan_file(root_dir, rel, parsers)
        if row is not None:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
