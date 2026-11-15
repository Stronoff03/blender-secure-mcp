"""
Restricted execution guard for 'blender_execute_python' (KISITLI / RESTRICTED mode).

Two independent layers (defense in depth):

1. Static AST analysis rejects code before it runs:
   - imports outside an allow-list, star imports, aliasing of bpy/bmesh
   - names such as eval/exec/open/getattr/__import__/globals ...
   - any attribute starting with "_" (blocks __class__/__globals__ escapes)
   - dangerous Blender APIs (bpy.app, bpy.utils, preferences, handlers,
     timers, driver expressions, file paths, save/load/unpack, keymaps ...)
   - bpy.ops categories outside an allow-list and operators whose names hint
     at file/system access (file, open, save, export, import, script, bake ...)
   - catching BaseException / bare except (so timeouts cannot be swallowed)
2. Runtime: code runs with a reduced __builtins__ and read-only module
   proxies that expose no sub-modules (so e.g. re.enum.sys is unreachable),
   a guarded __import__ and a bpy proxy without app/utils/... members.

NOTE: Python has no perfect in-process sandbox. This mode is designed to stop
accidental or AI-generated harmful code (file deletion, network, process
spawning, changing Blender security preferences). It is not a guarantee
against a determined attacker who already controls your user account.
"""

import ast
import builtins
import types

# --------------------------------------------------------------------------
# Policy
# --------------------------------------------------------------------------

ALLOWED_MODULES = {
    "bpy", "bmesh", "mathutils", "math", "cmath", "random", "colorsys", "itertools",
    "functools", "collections", "statistics", "json", "re", "decimal", "fractions",
    "heapq", "bisect", "copy", "datetime",
}
# Allowed dotted sub-modules (exposed as proxies too).
ALLOWED_SUBMODULES = {
    "bmesh": ("ops", "types", "utils", "geometry"),
    "mathutils": ("geometry", "noise", "bvhtree", "kdtree", "interpolate"),
}
BPY_PUBLIC = ("data", "context", "types", "props", "ops")
BPY_FROM_IMPORT_OK = {"data", "context", "types", "props"}
PROTECTED_NAMES = {"bpy", "bmesh"}

BLOCKED_NAMES = {
    "eval", "exec", "compile", "open", "getattr", "setattr", "delattr", "globals", "locals",
    "vars", "breakpoint", "input", "help", "exit", "quit", "memoryview", "license", "credits",
}

BLOCKED_ATTRS = {
    # Python frame / code introspection (sandbox escapes without dunders)
    "gi_frame", "gi_code", "gi_yieldfrom", "gi_suspended", "cr_frame", "cr_code", "cr_await",
    "cr_origin", "ag_frame", "ag_code", "ag_await", "f_back", "f_globals", "f_locals",
    "f_builtins", "f_code", "f_trace", "tb_frame", "tb_next", "func_globals", "func_code",
    # Blender: code execution / persistence / security settings
    "app", "utils", "preferences", "msgbus", "handlers", "timers", "driver_namespace",
    "as_module", "use_module", "execfile", "libraries", "keyconfigs", "keymaps", "keymap_items",
    "window_managers", "addons", "extensions", "path_resolve", "driver_add", "expression",
    "script_directories", "use_scripts_auto_execute", "autoexec_paths", "draw_handler_add",
    "temp_data", "clipboard", "fileselect_add", "event_simulate", "copy_from_context",
    # Blender: file system access
    "load", "reload", "save", "save_render", "save_as_mainfile", "save_mainfile", "unpack",
    "filepath", "filepath_raw", "filepath_from_user", "directory", "cache_directory", "open",
    "temporary_directory", "render_cache_directory",
}

ALLOWED_OPS_CATEGORIES = {
    "object", "mesh", "curve", "curves", "surface", "transform", "material", "node", "uv",
    "view3d", "armature", "pose", "anim", "constraint", "collection", "scene", "world",
    "texture", "particle", "rigidbody", "sculpt", "paint", "gpencil", "grease_pencil",
    "geometry", "lattice", "font", "mball", "ed", "marker", "graph", "action", "nla", "boid",
}
DENIED_OP_SUBSTRINGS = (
    "file", "open", "save", "export", "import", "script", "url", "path", "reload", "bake",
    "image", "load", "external", "quit", "cache", "library", "browse", "recover", "revert",
    "pack", "append", "sound", "movie", "clipboard", "screenshot", "console", "python",
)
DENIED_KEYWORDS = {"filepath", "filename", "directory", "files", "filter_glob", "relative_path"}


class GuardError(Exception):
    """Raised when code violates the restricted-mode policy."""


# --------------------------------------------------------------------------
# Static analysis
# --------------------------------------------------------------------------

class _Checker(ast.NodeVisitor):
    def __init__(self):
        self.errors = []
        self.parents = {}

    def err(self, node, msg):
        line = getattr(node, "lineno", "?")
        self.errors.append("satır %s: %s" % (line, msg))

    # -- helpers --------------------------------------------------------
    def _check_bind(self, node, name):
        if name in PROTECTED_NAMES:
            self.err(node, "'%s' adı yeniden tanımlanamaz" % name)
        if name.startswith("__"):
            self.err(node, "'__' ile başlayan adlar kullanılamaz: %s" % name)

    # -- imports --------------------------------------------------------
    def visit_Import(self, node):
        for alias in node.names:
            root = alias.name.split(".")[0]
            if root not in ALLOWED_MODULES:
                self.err(node, "'%s' modülü kısıtlı modda kullanılamaz" % alias.name)
                continue
            if "." in alias.name:
                sub = alias.name.split(".", 1)[1]
                if sub.split(".")[0] not in ALLOWED_SUBMODULES.get(root, ()) or sub.count(".") > 0:
                    self.err(node, "'%s' alt modülü kullanılamaz" % alias.name)
            if alias.asname:
                if root == "bpy":
                    self.err(node, "bpy takma adla içe aktarılamaz")
                self._check_bind(node, alias.asname)
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        mod = node.module or ""
        root = mod.split(".")[0]
        if node.level:
            self.err(node, "göreli import kullanılamaz")
        elif root not in ALLOWED_MODULES:
            self.err(node, "'%s' modülü kısıtlı modda kullanılamaz" % mod)
        elif "." in mod:
            sub = mod.split(".", 1)[1]
            if sub not in ALLOWED_SUBMODULES.get(root, ()):
                self.err(node, "'%s' alt modülü kullanılamaz" % mod)
        for alias in node.names:
            if alias.name == "*":
                self.err(node, "'import *' kullanılamaz")
                continue
            if alias.name.startswith("_"):
                self.err(node, "'_' ile başlayan adlar içe aktarılamaz")
            if mod == "bpy" and alias.name not in BPY_FROM_IMPORT_OK:
                self.err(node, "'from bpy import %s' kullanılamaz (bpy.%s şeklinde kullanın)" % (alias.name, alias.name))
            self._check_bind(node, alias.asname or alias.name)
        self.generic_visit(node)

    # -- names ----------------------------------------------------------
    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._check_bind(node, node.id)
        else:
            if node.id in BLOCKED_NAMES:
                self.err(node, "'%s' kısıtlı modda kullanılamaz" % node.id)
            elif node.id.startswith("__"):
                self.err(node, "'%s' kullanılamaz" % node.id)
            elif node.id == "bpy":
                parent = self.parents.get(node)
                if not (isinstance(parent, ast.Attribute) and parent.value is node):
                    self.err(node, "bpy modülü doğrudan değişkene/argümana verilemez; bpy.<öğe> şeklinde kullanın")
        self.generic_visit(node)

    def visit_arg(self, node):
        self._check_bind(node, node.arg)
        self.generic_visit(node)

    def visit_Global(self, node):
        for n in node.names:
            self._check_bind(node, n)

    visit_Nonlocal = visit_Global

    def visit_ExceptHandler(self, node):
        if node.type is None:
            self.err(node, "çıplak 'except:' kullanılamaz; 'except Exception:' kullanın")
        else:
            types_ = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
            for t in types_:
                if isinstance(t, ast.Name) and t.id in ("BaseException", "SystemExit", "KeyboardInterrupt", "GeneratorExit"):
                    self.err(node, "'%s' yakalanamaz; 'except Exception:' kullanın" % t.id)
        if node.name:
            self._check_bind(node, node.name)
        self.generic_visit(node)

    def visit_TryStar(self, node):
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        if node.name:
            self._check_bind(node, node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node):
        if node.name:
            self._check_bind(node, node.name)
        self.generic_visit(node)

    def visit_MatchMapping(self, node):
        if node.rest:
            self._check_bind(node, node.rest)
        self.generic_visit(node)

    def visit_MatchClass(self, node):
        for attr in node.kwd_attrs:
            self._check_attr_name(node, attr)
        self.generic_visit(node)

    # -- attributes -----------------------------------------------------
    def _check_attr_name(self, node, attr):
        if attr.startswith("_"):
            self.err(node, "'_' ile başlayan özniteliklere erişilemez: .%s" % attr)
            return False
        if attr in BLOCKED_ATTRS:
            self.err(node, "'.%s' kısıtlı modda engellidir (dosya/sistem/güvenlik erişimi)" % attr)
            return False
        return True

    def visit_Attribute(self, node):
        if self._check_attr_name(node, node.attr) and node.attr == "ops":
            self._check_ops(node)
        self.generic_visit(node)

    def _check_ops(self, node):
        base = node.value
        if isinstance(base, ast.Name) and base.id == "bmesh":
            return
        if not (isinstance(base, ast.Name) and base.id == "bpy"):
            self.err(node, "'.ops' yalnızca bpy.ops.<kategori>.<operatör> veya bmesh.ops biçiminde kullanılabilir")
            return
        cat_node = self.parents.get(node)
        if not (isinstance(cat_node, ast.Attribute) and cat_node.value is node):
            self.err(node, "bpy.ops bir değişkene atanamaz; bpy.ops.<kategori>.<operatör>(...) şeklinde çağırın")
            return
        if cat_node.attr not in ALLOWED_OPS_CATEGORIES:
            self.err(node, "bpy.ops.%s kategorisi kısıtlı modda engelli (izinli: %s)"
                     % (cat_node.attr, ", ".join(sorted(ALLOWED_OPS_CATEGORIES))))
            return
        op_node = self.parents.get(cat_node)
        if not (isinstance(op_node, ast.Attribute) and op_node.value is cat_node):
            self.err(node, "bpy.ops.%s bir değişkene atanamaz" % cat_node.attr)
            return
        low = op_node.attr.lower()
        for bad in DENIED_OP_SUBSTRINGS:
            if bad in low:
                self.err(node, "bpy.ops.%s.%s operatörü kısıtlı modda engelli (dosya/sistem erişimi)" % (cat_node.attr, op_node.attr))
                return

    # -- calls ----------------------------------------------------------
    def visit_Call(self, node):
        for kw in node.keywords:
            if kw.arg in DENIED_KEYWORDS:
                self.err(node, "'%s=' parametresi kısıtlı modda kullanılamaz (dosya erişimi)" % kw.arg)
        self.generic_visit(node)


def check_code(code):
    """Parse and statically check code. Returns compiled code object or raises GuardError."""
    try:
        tree = ast.parse(code, filename="<mcp>", mode="exec")
    except SyntaxError as exc:
        raise GuardError("Sözdizimi hatası (satır %s): %s" % (exc.lineno, exc.msg))
    checker = _Checker()
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            checker.parents[child] = parent
    checker.visit(tree)
    if checker.errors:
        shown = checker.errors[:15]
        more = len(checker.errors) - len(shown)
        msg = "Kısıtlı mod güvenlik denetimi kodu reddetti:\n  - " + "\n  - ".join(shown)
        if more > 0:
            msg += "\n  (+%d hata daha)" % more
        msg += ("\nBu işlem için yapılandırılmış MCP araçlarını kullanın ya da kullanıcı Blender'daki MCP panelinden "
                "'Tam' modu bu oturum için açabilir.")
        raise GuardError(msg)
    return compile(tree, "<mcp>", "exec")


# --------------------------------------------------------------------------
# Runtime environment
# --------------------------------------------------------------------------

class SafeModule:
    """Read-only, module-free view of a module."""

    __slots__ = ("_n", "_a")

    def __init__(self, name, attrs):
        object.__setattr__(self, "_n", name)
        object.__setattr__(self, "_a", dict(attrs))

    def __getattr__(self, item):
        attrs = object.__getattribute__(self, "_a")
        if item.startswith("_") or item not in attrs:
            raise AttributeError("'%s' içinde '%s' yok ya da kısıtlı modda kullanılamaz"
                                 % (object.__getattribute__(self, "_n"), item))
        return attrs[item]

    def __setattr__(self, key, value):
        raise AttributeError("kısıtlı modda modüller salt okunurdur")

    def __delattr__(self, key):
        raise AttributeError("kısıtlı modda modüller salt okunurdur")

    def __dir__(self):
        return sorted(object.__getattribute__(self, "_a"))

    def __repr__(self):
        return "<kısıtlı modül %s>" % object.__getattribute__(self, "_n")


class ContextProxy:
    """bpy.context without preferences/copy (everything else forwarded)."""

    __slots__ = ("_c",)
    _BLOCK = frozenset({"preferences", "copy", "path_resolve", "temp_data"})

    def __init__(self, ctx):
        object.__setattr__(self, "_c", ctx)

    def __getattr__(self, item):
        if item.startswith("_") or item in ContextProxy._BLOCK:
            raise AttributeError("bpy.context.%s kısıtlı modda kullanılamaz" % item)
        return getattr(object.__getattribute__(self, "_c"), item)

    def __setattr__(self, key, value):
        raise AttributeError("bpy.context salt okunurdur")

    def __dir__(self):
        return [n for n in dir(object.__getattribute__(self, "_c"))
                if not n.startswith("_") and n not in ContextProxy._BLOCK]

    def __repr__(self):
        return "<bpy.context (kısıtlı)>"


def _module_view(mod, name):
    attrs = {}
    for key, value in vars(mod).items():
        if key.startswith("_") or isinstance(value, types.ModuleType):
            continue
        attrs[key] = value
    return attrs


def build_module_proxies(modules):
    """modules: dict name -> real module (must include everything in ALLOWED_MODULES
    that is importable). Returns dict of dotted name -> SafeModule."""
    proxies = {}
    for name, mod in modules.items():
        if name == "bpy":
            continue
        attrs = _module_view(mod, name)
        for sub in ALLOWED_SUBMODULES.get(name, ()):
            sub_mod = getattr(mod, sub, None)
            if isinstance(sub_mod, types.ModuleType):
                sub_proxy = SafeModule(name + "." + sub, _module_view(sub_mod, name + "." + sub))
                proxies[name + "." + sub] = sub_proxy
                attrs[sub] = sub_proxy
        proxies[name] = SafeModule(name, attrs)
    if "bpy" in modules:
        bpy = modules["bpy"]
        attrs = {}
        for key in BPY_PUBLIC:
            if key == "context":
                attrs[key] = ContextProxy(bpy.context)
            else:
                attrs[key] = getattr(bpy, key)
        proxies["bpy"] = SafeModule("bpy", attrs)
    return proxies


def _make_import(proxies):
    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level:
            raise ImportError("göreli import kısıtlı modda kullanılamaz")
        root = name.split(".")[0]
        if root not in ALLOWED_MODULES or name not in proxies:
            raise ImportError("'%s' modülü kısıtlı modda kullanılamaz" % name)
        if fromlist:
            for item in fromlist:
                if item == "*" or item.startswith("_"):
                    raise ImportError("bu import biçimi kısıtlı modda kullanılamaz")
                if name == "bpy" and item not in BPY_FROM_IMPORT_OK:
                    raise ImportError("'from bpy import %s' kısıtlı modda kullanılamaz" % item)
            return proxies[name]
        return proxies[root]
    return guarded_import


_SAFE_BUILTIN_NAMES = (
    "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes", "callable", "chr",
    "classmethod", "complex", "dict", "dir", "divmod", "enumerate", "filter", "float",
    "format", "frozenset", "hasattr", "hash", "hex", "id", "int", "isinstance", "issubclass",
    "iter", "len", "list", "map", "max", "min", "next", "object", "oct", "ord", "pow",
    "property", "range", "repr", "reversed", "round", "set", "slice", "sorted", "staticmethod",
    "str", "sum", "super", "tuple", "type", "zip", "aiter", "anext",
    "True", "False", "None", "NotImplemented", "Ellipsis",
    # exceptions (BaseException subclasses needed for raising/catching)
    "ArithmeticError", "AssertionError", "AttributeError", "BaseException", "BufferError",
    "EOFError", "Exception", "FloatingPointError", "IndexError", "KeyError", "LookupError",
    "MemoryError", "NameError", "NotImplementedError", "OverflowError", "RecursionError",
    "ReferenceError", "RuntimeError", "StopIteration", "StopAsyncIteration", "SyntaxError",
    "TypeError", "UnboundLocalError", "UnicodeError", "UnicodeDecodeError",
    "UnicodeEncodeError", "ValueError", "ZeroDivisionError", "Warning", "UserWarning",
    "DeprecationWarning", "RuntimeWarning", "ExceptionGroup", "BaseExceptionGroup",
)


def build_restricted_globals(proxies, print_func):
    safe = {}
    for name in _SAFE_BUILTIN_NAMES:
        if hasattr(builtins, name):
            safe[name] = getattr(builtins, name)
    safe["__build_class__"] = builtins.__build_class__  # needed for 'class' statements
    safe["__import__"] = _make_import(proxies)
    safe["print"] = print_func
    g = {"__builtins__": safe, "__name__": "__mcp__"}
    for name in ("bpy", "bmesh", "mathutils", "math"):
        if name in proxies:
            g[name] = proxies[name]
    return g
