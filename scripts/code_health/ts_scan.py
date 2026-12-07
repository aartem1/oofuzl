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
import re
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


# Decision points of lizard's Kotlin reader (`lizard_languages/kotlin.py`):
# `if`, `for`, `while` (also the one closing a `do`), `catch`, `&&`, `||`,
# the elvis `?:`, and one per `when` branch. Counted here over the whole
# function including its lambdas, which lizard splits off as "(anonymous)".
_KOTLIN_DECISIONS = {"if", "for", "while", "catch", "&&", "||", "?:"}
_COMMENT_TYPES = {"line_comment", "block_comment", "multiline_comment", "comment"}


def own_metrics(node, rules):
    """`{nloc, ccn, token}` of `node` without the functions and types nested
    in it (each is its own row). `nloc` counts lines holding code, not
    comments or blanks, as lizard does."""
    lines, tokens, ccn = {node.start_point[0]}, 0, 1
    stack = list(node.children)
    while stack:
        current = stack.pop()
        if current.type in rules["separate"] or current.type in _COMMENT_TYPES:
            continue
        if current.type == "when_entry":
            ccn += 1
        if current.child_count == 0:
            if current.end_byte == current.start_byte:
                continue
            tokens += 1
            if current.type in _KOTLIN_DECISIONS:
                ccn += 1
            lines.update(range(current.start_point[0], current.end_point[0] + 1))
            continue
        stack.extend(current.children)
    return {"nloc": len(lines), "ccn": ccn, "token": tokens}


def _params(node):
    for child in node.children:
        if child.type == "function_value_parameters":
            return sum(1 for c in child.named_children if c.type == "parameter")
    return 1 if node.type == "setter" else 0


def functions(root, rules, source):
    out = []
    stack = [root]
    while stack:
        node = stack.pop()
        # An abstract or interface `fun cb()` has no body: nothing to measure.
        if node.type in rules["functions"] and not (
                node.type == "function_declaration"
                and not any(c.type == "function_body" for c in node.children)):
            row = {
                "kind": node.type,
                "name": _name(node, source),
                "start_line": node.start_point[0] + 1,
                "body_line": _body_line(node),
                "end_line": node.end_point[0] + 1,
                "nesting": None if _has_error(node) else nesting(node, rules),
                "parse_error": _has_error(node),
            }
            if rules is KOTLIN:
                row.update(own_metrics(node, rules))
                row["param"] = _params(node)
            out.append(row)
        stack.extend(node.children)
    out.sort(key=lambda row: (row["start_line"], row["end_line"]))
    return out


_NAME_LEAVES = {"identifier", "simple_identifier", "type_identifier"}
_COMMENTS = {"line_comment", "block_comment", "multiline_comment", "comment"}
_TYPE_SCOPES = {"class_declaration", "object_declaration", "companion_object",
                "protocol_declaration", "object_literal"}
_FUNCTION_SCOPES = {"function_declaration", "secondary_constructor", "anonymous_initializer",
                    "getter", "setter", "anonymous_function", "lambda_literal",
                    "init_declaration", "deinit_declaration", "computed_property",
                    "subscript_declaration", "function_body"}


def _text(node):
    return node.text.decode("utf-8", "replace")


def _type_name(node):
    """The bare name a `user_type` (or a node holding one) refers to:
    `ru.hh.Base<T>` -> `Base`. Only the type's own identifiers count, not
    those of its type arguments."""
    stack = [node]
    while stack:
        current = stack.pop(0)
        if current.type in ("user_type", "simple_user_type"):
            names = [c for c in current.named_children if c.type in _NAME_LEAVES]
            if not names:
                nested = [c for c in current.named_children if c.type == "simple_user_type"]
                names = [c for n in nested[-1:] for c in n.named_children
                         if c.type in _NAME_LEAVES]
            if names:
                return _text(names[-1])
        if current.type in _NAME_LEAVES:
            return _text(current)
        stack.extend(current.named_children)
    return None


def _modifiers(node):
    """`(words, annotations)` of a declaration: `override`, `private`, ... and
    the bare names of its annotations / attributes (`Composable`, `objc`)."""
    words, annotations = [], []
    for child in node.children:
        if child.type != "modifiers":
            continue
        for item in child.children:
            if item.type in ("annotation", "attribute"):
                name = _type_name(item)
                if name:
                    annotations.append(name)
            else:
                words.extend(_text(item).split())
    return words, annotations


def _leaves(node):
    stack = [node]
    while stack:
        current = stack.pop()
        if current.child_count == 0:
            yield current
        else:
            stack.extend(reversed(current.children))


def _inherits(node):
    """Names of the supertypes / conformances a type or extension lists."""
    names = []
    for child in node.children:
        specs = child.named_children if child.type == "delegation_specifiers" else \
            [child] if child.type == "inheritance_specifier" else []
        for spec in specs:
            name = _type_name(spec)
            if name:
                names.append(name)
    return names


def _keyword(node):
    """`class`, `interface`, `enum`, `struct`, `extension`, `actor`, `object`,
    `protocol` -- the word that says which kind of type `node` declares."""
    kind = node.child_by_field_name("declaration_kind")
    if kind is not None:
        return _text(kind)
    for child in node.children:
        if child.type in ("class", "interface", "object", "protocol", "struct", "enum",
                          "extension", "actor", "fun"):
            return child.type
    if node.type == "object_declaration":
        return "object"
    if node.type == "protocol_declaration":
        return "protocol"
    return "class"


def _decl_name_node(node):
    named = node.child_by_field_name("name")
    if named is not None:
        # Swift `class Foo<T>`: the name field may be a whole user_type.
        if named.type not in _NAME_LEAVES:
            for leaf in _leaves(named):
                if leaf.type in _NAME_LEAVES:
                    return leaf
            return None
        return named
    if node.type == "property_declaration":
        for child in node.named_children:
            if child.type in ("variable_declaration", "pattern"):
                for leaf in _leaves(child):
                    if leaf.type in _NAME_LEAVES:
                        return leaf
            if child.type == "multi_variable_declaration":
                return None
    for child in node.named_children:
        if child.type in _NAME_LEAVES:
            return child
    return None


_DECLARATIONS = {
    "class_declaration": "type", "object_declaration": "type", "protocol_declaration": "type",
    "function_declaration": "function", "property_declaration": "property",
    "type_alias": "typealias", "typealias_declaration": "typealias",
    "protocol_function_declaration": "function", "protocol_property_declaration": "property",
}


def declarations(root):
    """Every named declaration with where it sits.

    `scope`: `top` (file level), `member` (directly in a type body) or `local`
    (inside a function or lambda). `container` is the enclosing type's name.
    The declaration's own name node is returned in `name_ids` so the caller
    can leave it out of the identifiers the file *uses*.
    """
    out, name_ids = [], set()
    stack = [(root, "top", None)]
    while stack:
        node, scope, container = stack.pop()
        kind = _DECLARATIONS.get(node.type)
        child_scope, child_container = scope, container
        if kind is not None:
            name_node = _decl_name_node(node)
            keyword = _keyword(node) if kind == "type" else None
            if name_node is not None and keyword != "extension":
                name_ids.add(name_node.id)
                words, annotations = _modifiers(node)
                row = {"name": _text(name_node), "kind": kind, "line": node.start_point[0] + 1,
                       "scope": scope, "container": container, "modifiers": words,
                       "annotations": annotations}
                if kind == "type":
                    row["keyword"] = keyword
                    row["inherits"] = _inherits(node)
                if kind == "property":
                    row["computed"] = any(c.type in ("computed_property", "getter")
                                          for c in node.named_children)
                out.append(row)
            if kind == "type":
                # `extension Foo` declares nothing, but its members belong to Foo.
                child_container = _text(name_node) if name_node is not None else container
                if keyword == "extension":
                    for leaf in _leaves(node.child_by_field_name("name") or node):
                        if leaf.type in _NAME_LEAVES:
                            child_container = _text(leaf)
                            break
                    out.append({"name": child_container, "kind": "extension",
                                "line": node.start_point[0] + 1, "scope": scope,
                                "container": container, "modifiers": _modifiers(node)[0],
                                "annotations": _modifiers(node)[1],
                                "inherits": _inherits(node), "keyword": "extension"})
                child_scope = "member"
            elif kind in ("function", "property"):
                child_scope = "local"
        elif node.type in ("companion_object", "object_literal"):
            child_scope = "member"
        elif node.type in _FUNCTION_SCOPES:
            child_scope = "local"
        for child in node.children:
            stack.append((child, child_scope, child_container))
    out.sort(key=lambda row: row["line"])
    return out, name_ids


def kotlin_header(root):
    package, imports = None, []
    for child in root.children:
        if child.type == "package_header":
            for sub in child.named_children:
                if sub.type == "qualified_identifier":
                    package = _text(sub)
        elif child.type == "import":
            path = alias = None
            wildcard = False
            for sub in child.children:
                if sub.type == "qualified_identifier":
                    path = _text(sub)
                elif sub.type == "*":
                    wildcard = True
                elif sub.type == "identifier" and path is not None:
                    alias = _text(sub)
            if path:
                imports.append({"path": path, "wildcard": wildcard, "alias": alias})
    return package, imports


def swift_imports(root):
    out = []
    for child in root.children:
        if child.type == "import_declaration":
            names = [_text(leaf) for leaf in _leaves(child) if leaf.type in _NAME_LEAVES]
            if names:
                out.append({"module": names[-1] if len(names) == 1 else names[-1]})
    return out


_STRING_LEAVES = {"string_content", "line_str_text", "multi_line_str_text"}
_WORD = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*")


def identifiers(root, skip_ids, source):
    """Names the file refers to, without the names it declares.

    Two places the grammar does not give as identifier nodes: names inside
    string literals (generators, reflection, Kotlin's `"$NAME"`), and a file
    with a syntax error, which loses whole subtrees into ERROR nodes. A missed reference turns a used symbol into dead code, so a file
    with an error counts every word of its text as used.
    """
    if root.has_error:
        return sorted({w.decode("ascii") for w in _WORD.findall(source)})
    used, strings = set(), set()
    for leaf in _leaves(root):
        if leaf.type in _NAME_LEAVES and leaf.id not in skip_ids:
            used.add(_text(leaf))
        elif leaf.type in _STRING_LEAVES and leaf.parent.id not in strings:
            # Every word of a string literal is a use: code generators and
            # reflection name types in strings (analytics-gen on hh-android:
            # `interfaceName = "FormFieldTouchAnalyticsEvent"`). Kotlin's
            # `"a$NAME"` comes as several leaves (`a`, `$`, `NAME`), so the
            # words are read from the whole literal.
            strings.add(leaf.parent.id)
            used.update(w.decode("ascii") for w in _WORD.findall(
                source[leaf.parent.start_byte:leaf.parent.end_byte]))
    return sorted(used)


def code_lines(node):
    """Lines of `node` holding something other than comments and blanks."""
    lines = set()
    for leaf in _leaves(node):
        if leaf.type in _COMMENTS or leaf.end_byte == leaf.start_byte:
            continue
        lines.update(range(leaf.start_point[0], leaf.end_point[0] + 1))
    return lines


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
    root = tree.root_node
    decls, name_ids = declarations(root)
    row = {
        "file": rel,
        "parse_error": root.has_error,
        "functions": functions(root, rules, source),
        "declarations": decls,
        "identifiers": identifiers(root, name_ids, source),
    }
    if rules is KOTLIN:
        row["package"], row["imports"] = kotlin_header(root)
    else:
        row["imports"] = swift_imports(root)
    return row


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
