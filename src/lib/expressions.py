"""Sandboxed Jinja2 expression evaluator for workflow data mapping.

Uses a hardened jinja2.sandbox.SandboxedEnvironment subclass to safely
evaluate user-provided template expressions with resource bounds (template
size, range length, binary operator amplification, filter amplification,
and rendered output size). Supports step output references and trigger
payload access within execution context. NEVER uses default
jinja2.Environment.
"""

import re
import types
from collections import deque
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Mapping,
    MappingView,
    Sequence,
    Sized,
)
from functools import lru_cache, update_wrapper
from typing import Any

from jinja2 import (
    StrictUndefined,
    Template,
    TemplateSyntaxError,
    Undefined,
    UndefinedError,
    nodes,
    pass_environment,
    pass_eval_context,
)
from jinja2.compiler import CodeGenerator, Frame
from jinja2.filters import make_attrgetter
from jinja2.sandbox import SandboxedEnvironment, SandboxedFormatter, SecurityError
from jinja2.utils import Namespace
from markupsafe import EscapeFormatter, Markup, soft_str

from src.lib.logger import get_logger
from src.lib.utils import AppError

logger = get_logger(__name__)

MAX_TEMPLATE_LENGTH = 10_000
MAX_RENDERED_LENGTH = 1_048_576
MAX_RANGE_LENGTH = 1_000
MAX_SEQUENCE_REPEAT = 10_000
MAX_CONTAINER_LENGTH = 100_000
MAX_EXPONENT = 1_000
MAX_POW_BITS = 100_000

_SEQUENCE_TYPES = (str, bytes, bytearray, list, tuple)
_CONTAINER_SEQUENCE_TYPES = (list, tuple)
_FRAME_VALUE = 0
_FRAME_LEAVE = 1
_FRAME_ITER = 2
_FRAME_MAP_ITER = 3
_ITER_SENTINEL = object()
_STR_FORMAT_SPEC_NUM_RE = re.compile(r"\d+")
_HTML_ESCAPE_TABLE = str.maketrans(
    {
        "&": "&amp;",
        ">": "&gt;",
        "<": "&lt;",
        "'": "&#39;",
        '"': "&#34;",
    }
)


def _escape_markup_str(value: Any) -> str:
    """HTML-escape a value to plain str without an intermediate Markup copy."""
    if type(value) is str:
        return value.translate(_HTML_ESCAPE_TABLE)
    if hasattr(value, "__html__"):
        return str(value.__html__())
    return str(value).translate(_HTML_ESCAPE_TABLE)


def _check_bounded_value(
    value: Any,
    budget: int,
    *,
    escape_factor: int = 1,
    raw_bytes: bool = False,
    markup_escape: bool = False,
) -> None:
    """Iteratively bound the formatted/repr size of a value pre-allocation.

    Uses an explicit stack of lazy iterator frames with an active-ancestor set
    so stack memory stays O(nesting depth), cyclic containers never loop
    infinitely, shared non-cyclic sub-containers are counted each time they
    appear in repr(), and deep nesting never hits Python's recursion limit.
    """
    if budget < 0:
        raise SecurityError(
            "Formatted output exceeds maximum allowed length."
        )

    running = 0
    active_ancestors: set[int] = set()
    # Stack entries: (frame_kind, payload, current_escape_factor)
    stack: list[tuple[int, Any, int]] = [(_FRAME_VALUE, value, escape_factor)]

    while stack:
        frame_kind, item, cur_factor = stack.pop()
        if frame_kind == _FRAME_LEAVE:
            active_ancestors.discard(item)
            continue
        if frame_kind == _FRAME_ITER:
            elem = next(item, _ITER_SENTINEL)
            if elem is not _ITER_SENTINEL:
                stack.append((_FRAME_ITER, item, cur_factor))
                stack.append((_FRAME_VALUE, elem, cur_factor))
            continue
        if frame_kind == _FRAME_MAP_ITER:
            pair = next(item, _ITER_SENTINEL)
            if pair is not _ITER_SENTINEL:
                k, v = pair
                stack.append((_FRAME_MAP_ITER, item, cur_factor))
                stack.append((_FRAME_VALUE, v, cur_factor))
                stack.append((_FRAME_VALUE, k, cur_factor))
            continue

        if item is None or isinstance(item, bool):
            running += 5
        elif isinstance(item, Undefined):
            # Allow Jinja2's normal formatting to raise UndefinedError/SecurityError.
            continue
        elif isinstance(item, str):
            if cur_factor > 1:
                if markup_escape:
                    # repr()/ascii() plus HTML escaping expands quotes/ampersands
                    # up to 6x for ASCII (\' -> \&#39;) and non-ASCII escapes plus
                    # Markup allocation overhead up to 12x.
                    eff_factor = 6 if item.isascii() else 12
                    running += len(item) * eff_factor + 10
                else:
                    eff_factor = 4 if item.isascii() else 10
                    running += len(item) * eff_factor + 2
            elif markup_escape and not isinstance(item, Markup):
                html_extra = 4 * (
                    item.count("<")
                    + item.count(">")
                    + item.count("&")
                    + item.count('"')
                    + item.count("'")
                )
                running += len(item) + html_extra
            else:
                running += len(item)
        elif isinstance(item, (bytes, bytearray)):
            if cur_factor == 1 and raw_bytes:
                running += len(item)
            else:
                byte_factor = max(cur_factor, 6 if markup_escape else 4)
                running += len(item) * byte_factor + (11 if markup_escape else 3)
        elif isinstance(item, int):
            running += item.bit_length() // 3 + 2
        elif isinstance(item, float):
            running += 24
        elif isinstance(item, complex):
            running += 50
        elif isinstance(item, range):
            running += (
                item.start.bit_length() // 3
                + item.stop.bit_length() // 3
                + item.step.bit_length() // 3
                + 24
            )
        elif isinstance(item, slice):
            running += 12
            if running > budget:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed length."
                )
            child_factor = max(cur_factor, 4)
            stack.append((_FRAME_VALUE, item.step, child_factor))
            stack.append((_FRAME_VALUE, item.stop, child_factor))
            stack.append((_FRAME_VALUE, item.start, child_factor))
            continue
        elif isinstance(item, (list, tuple, set, frozenset, deque)):
            obj_id = id(item)
            if obj_id in active_ancestors:
                running += 5
            else:
                count = len(item)
                if count * 3 > budget - running:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                running += 2 + max(0, count - 1) * 2
                if running > budget:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                active_ancestors.add(obj_id)
                stack.append((_FRAME_LEAVE, obj_id, 0))
                stack.append((_FRAME_ITER, iter(item), max(cur_factor, 4)))
                continue
        elif isinstance(item, Mapping):
            obj_id = id(item)
            if obj_id in active_ancestors:
                running += 5
            else:
                count = len(item)
                if count * 6 > budget - running:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                running += 2 + max(0, count - 1) * 2 + count * 2
                if running > budget:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                active_ancestors.add(obj_id)
                stack.append((_FRAME_LEAVE, obj_id, 0))
                stack.append(
                    (_FRAME_MAP_ITER, iter(item.items()), max(cur_factor, 4))
                )
                continue
        elif isinstance(item, MappingView):
            obj_id = id(item)
            if obj_id in active_ancestors:
                running += 12
            else:
                count = len(item)
                if count * 3 > budget - running:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                running += 14 + max(0, count - 1) * 2
                if running > budget:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                active_ancestors.add(obj_id)
                stack.append((_FRAME_LEAVE, obj_id, 0))
                child_factor = max(cur_factor, 4)
                # Non-builtin MappingView subclasses (e.g. KeysView/ValuesView/
                # ItemsView) expose _mapping and render the entire underlying
                # mapping in repr(). Builtin dict views iterate their entries.
                underlying = getattr(item, "_mapping", None)
                if underlying is not None:
                    stack.append((_FRAME_VALUE, underlying, child_factor))
                else:
                    stack.append((_FRAME_ITER, iter(item), child_factor))
                continue
        elif isinstance(item, Collection):
            obj_id = id(item)
            if obj_id in active_ancestors:
                running += 12
            else:
                count = len(item)
                if count * 3 > budget - running:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                running += 12 + max(0, count - 1) * 2
                if running > budget:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                active_ancestors.add(obj_id)
                stack.append((_FRAME_LEAVE, obj_id, 0))
                stack.append((_FRAME_ITER, iter(item), max(cur_factor, 4)))
                continue
        elif isinstance(item, Namespace):
            obj_id = id(item)
            if obj_id in active_ancestors:
                running += 16
            else:
                running += 12
                if running > budget:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                attrs = object.__getattribute__(item, "_Namespace__attrs")
                active_ancestors.add(obj_id)
                stack.append((_FRAME_LEAVE, obj_id, 0))
                stack.append((_FRAME_VALUE, attrs, max(cur_factor, 4)))
                continue
        elif isinstance(item, BaseException):
            obj_id = id(item)
            if obj_id in active_ancestors:
                running += 16
            else:
                running += 16
                if running > budget:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                exc_vars = getattr(item, "__dict__", None)
                if item.args or exc_vars:
                    active_ancestors.add(obj_id)
                    stack.append((_FRAME_LEAVE, obj_id, 0))
                    child_factor = max(cur_factor, 4)
                    if exc_vars:
                        stack.append((_FRAME_VALUE, exc_vars, child_factor))
                    if item.args:
                        stack.append(
                            (_FRAME_ITER, iter(item.args), child_factor)
                        )
                    continue
        elif not isinstance(
            item,
            (
                type,
                types.ModuleType,
                types.FunctionType,
                types.MethodType,
                types.BuiltinFunctionType,
                types.BuiltinMethodType,
            ),
        ):
            obj_id = id(item)
            if obj_id in active_ancestors:
                running += 16
            else:
                obj_vars: dict[str, Any] | None
                try:
                    obj_vars = vars(item)
                except TypeError:
                    obj_vars = None

                slot_vals: list[Any] = []
                for cls in type(item).__mro__:
                    raw_slots = cls.__dict__.get("__slots__")
                    if not raw_slots:
                        continue
                    slot_names = (
                        (raw_slots,) if isinstance(raw_slots, str) else raw_slots
                    )
                    for slot in slot_names:
                        if not isinstance(slot, str) or slot in (
                            "__dict__",
                            "__weakref__",
                        ):
                            continue
                        if slot.startswith("__") and not slot.endswith("__"):
                            cls_name = cls.__name__.lstrip("_")
                            attr_name = f"_{cls_name}{slot}" if cls_name else slot
                        else:
                            attr_name = slot
                        try:
                            val_attr = getattr(item, attr_name)
                        except AttributeError:
                            continue
                        slot_vals.append(val_attr)

                running += 16
                if running > budget:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                if obj_vars is not None or slot_vals:
                    active_ancestors.add(obj_id)
                    stack.append((_FRAME_LEAVE, obj_id, 0))
                    child_factor = max(cur_factor, 4)
                    if obj_vars is not None:
                        stack.append((_FRAME_VALUE, obj_vars, child_factor))
                    if slot_vals:
                        stack.append(
                            (_FRAME_ITER, iter(slot_vals), child_factor)
                        )
                    continue
        else:
            running += 16

        if running > budget:
            raise SecurityError(
                "Formatted output exceeds maximum allowed length."
            )


def _bounded_range(*args: int) -> range:
    """Bounded range() global preventing CPU/memory DoS in Jinja2 loops."""
    r = range(*args)
    if len(r) > MAX_RANGE_LENGTH:
        raise SecurityError(
            f"range() length {len(r)} exceeds maximum of {MAX_RANGE_LENGTH}."
        )
    return r


def _bounded_printf_format(
    fmt: str | bytes | bytearray,
    args: Any,
) -> str | bytes | bytearray:
    """Incrementally format printf-style strings with strict running length bounds."""
    fmt_bytes: bytes | bytearray | None = (
        fmt if isinstance(fmt, (bytes, bytearray)) else None
    )
    is_bytes = fmt_bytes is not None
    markup_cls: type[Markup] | None = type(fmt) if isinstance(fmt, Markup) else None
    is_markup = markup_cls is not None
    fmt_str = fmt_bytes.decode("latin-1") if fmt_bytes is not None else str(fmt)

    pos_args: tuple[Any, ...] = args if isinstance(args, tuple) else (args,)
    mapping: Mapping[Any, Any] | None = args if isinstance(args, Mapping) else None

    used_mapping = False
    arg_idx = 0
    total_len = 0
    parts: list[Any] = []
    i = 0
    n = len(fmt_str)

    while i < n:
        pct = fmt_str.find("%", i)
        if pct == -1:
            chunk: Any = bytes(fmt_bytes[i:]) if fmt_bytes is not None else fmt_str[i:]
            total_len += n - i
            if total_len > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed length."
                )
            parts.append(chunk)
            break

        if pct > i:
            chunk = (
                bytes(fmt_bytes[i:pct]) if fmt_bytes is not None else fmt_str[i:pct]
            )
            total_len += pct - i
            if total_len > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed length."
                )
            parts.append(chunk)

        i = pct + 1
        if i >= n:
            raise ValueError("incomplete format")

        # Escaped literal "%%" consumes no arguments.
        if fmt_str[i] == "%":
            total_len += 1
            if total_len > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed length."
                )
            parts.append(b"%" if is_bytes else "%")
            i += 1
            continue

        mapping_key: str | None = None
        if fmt_str[i] == "(":
            key_start = i + 1
            depth = 1
            i += 1
            while i < n and depth > 0:
                if fmt_str[i] == "(":
                    depth += 1
                elif fmt_str[i] == ")":
                    depth -= 1
                i += 1
            if depth != 0:
                raise ValueError("incomplete format key")
            mapping_key = fmt_str[key_start : i - 1]
            used_mapping = True

        flags_start = i
        while i < n and fmt_str[i] in "#0- +":
            i += 1
        flags = fmt_str[flags_start:i]

        width_token: str | None = None
        if i < n and fmt_str[i] == "*":
            width_token = "*"
            i += 1
        else:
            w_start = i
            while i < n and fmt_str[i].isdigit():
                i += 1
            if i > w_start:
                width_token = fmt_str[w_start:i]

        prec_token: str | None = None
        if i < n and fmt_str[i] == ".":
            i += 1
            if i < n and fmt_str[i] == "*":
                prec_token = "*"
                i += 1
            else:
                p_start = i
                while i < n and fmt_str[i].isdigit():
                    i += 1
                prec_token = fmt_str[p_start:i]

        len_mod = ""
        if i < n and fmt_str[i] in "hlL":
            len_mod = fmt_str[i]
            i += 1

        if i >= n:
            raise ValueError("incomplete format")
        conv = fmt_str[i]
        i += 1

        single_spec_args: list[Any] = []
        if width_token == "*":
            if mapping_key is not None or arg_idx >= len(pos_args):
                raise SecurityError(
                    "Format string width specifier is malformed."
                )
            raw_w = pos_args[arg_idx]
            arg_idx += 1
            if isinstance(raw_w, bool) or not isinstance(raw_w, int):
                raise SecurityError(
                    "Format string width must be an integer."
                )
            w_val = abs(int(raw_w))
            if w_val > MAX_RENDERED_LENGTH or total_len + w_val > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )
            single_spec_args.append(raw_w)
        elif width_token is not None:
            w_val = int(width_token)
            if w_val > MAX_RENDERED_LENGTH or total_len + w_val > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )

        if prec_token == "*":
            if mapping_key is not None or arg_idx >= len(pos_args):
                raise SecurityError(
                    "Format string precision specifier is malformed."
                )
            raw_p = pos_args[arg_idx]
            arg_idx += 1
            if isinstance(raw_p, bool) or not isinstance(raw_p, int):
                raise SecurityError(
                    "Format string precision must be an integer."
                )
            p_val = abs(int(raw_p))
            if p_val > MAX_RENDERED_LENGTH or (
                conv not in ("s", "r", "a", "b")
                and total_len + p_val > MAX_RENDERED_LENGTH
            ):
                raise SecurityError(
                    "Format string precision exceeds maximum allowed size."
                )
            single_spec_args.append(raw_p)
        elif prec_token is not None:
            p_val = int(prec_token) if prec_token else 0
            if p_val > MAX_RENDERED_LENGTH or (
                conv not in ("s", "r", "a", "b")
                and total_len + p_val > MAX_RENDERED_LENGTH
            ):
                raise SecurityError(
                    "Format string precision exceeds maximum allowed size."
                )

        if mapping_key is not None:
            if mapping is None:
                raise TypeError("format requires a mapping")
            lookup_key: Any = (
                mapping_key.encode("latin-1") if is_bytes else mapping_key
            )
            val = mapping[lookup_key]
        else:
            if used_mapping or arg_idx >= len(pos_args):
                raise TypeError("not enough arguments for format string")
            val = pos_args[arg_idx]
            arg_idx += 1

        remaining = MAX_RENDERED_LENGTH - total_len + 64
        esc_factor = 4 if conv in ("r", "a") else 1
        _check_bounded_value(
            val,
            remaining,
            escape_factor=esc_factor,
            raw_bytes=is_bytes and conv in ("s", "b"),
            markup_escape=is_markup,
        )

        single_spec = (
            "%"
            + flags
            + (width_token or "")
            + (f".{prec_token}" if prec_token is not None else "")
            + len_mod
            + conv
        )
        single_spec_args.append(val)
        spec_tuple = tuple(single_spec_args)

        if is_bytes:
            piece: Any = single_spec.encode("latin-1") % spec_tuple
        elif markup_cls is Markup and single_spec == "%s":
            piece = _escape_markup_str(val)
        elif markup_cls is Markup and single_spec == "%r":
            raw_piece = repr(val)
            piece = _escape_markup_str(raw_piece)
            del raw_piece
        elif markup_cls is Markup and single_spec == "%a":
            raw_piece = ascii(val)
            piece = _escape_markup_str(raw_piece)
            del raw_piece
        elif markup_cls is not None:
            piece = str(markup_cls(single_spec) % spec_tuple)
        else:
            piece = single_spec % spec_tuple

        total_len += len(piece)
        if total_len > MAX_RENDERED_LENGTH:
            raise SecurityError(
                "Formatted output exceeds maximum allowed length."
            )
        parts.append(piece)

    if not used_mapping and mapping is None and arg_idx < len(pos_args):
        raise TypeError("not all arguments converted during string formatting")

    if fmt_bytes is not None:
        joined_bytes = parts[0] if len(parts) == 1 else b"".join(parts)
        return (
            bytearray(joined_bytes)
            if isinstance(fmt_bytes, bytearray)
            else joined_bytes
        )

    joined_str = parts[0] if len(parts) == 1 else "".join(parts)
    return markup_cls(joined_str) if markup_cls is not None else joined_str


class _BoundedSandboxedFormatter(SandboxedFormatter):
    """Incremental SandboxedFormatter enforcing MAX_RENDERED_LENGTH per field."""

    def _vformat(
        self,
        format_string: str,
        args: Sequence[Any],
        kwargs: Mapping[str, Any],
        used_args: set[int | str],
        recursion_depth: int,
        auto_arg_index: int = 0,
    ) -> tuple[str, int]:
        if recursion_depth < 0:
            raise ValueError("Max string recursion exceeded")

        parts: list[str] = []
        total_len = 0
        is_escape_formatter = isinstance(self, EscapeFormatter)
        auto_index: int | bool = auto_arg_index

        for literal_text, field_name, format_spec, conversion in self.parse(
            format_string
        ):
            if literal_text:
                total_len += len(literal_text)
                if total_len > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed length."
                    )
                parts.append(literal_text)

            if field_name is None:
                continue

            if format_spec:
                if "{" in format_spec or "}" in format_spec:
                    raise SecurityError(
                        "Dynamic format specifiers are not allowed"
                    )
                max_spec_width = 0
                for num_str in _STR_FORMAT_SPEC_NUM_RE.findall(format_spec):
                    num_val = int(num_str)
                    if num_val > MAX_RENDERED_LENGTH:
                        raise SecurityError(
                            "Format string width exceeds maximum allowed size."
                        )
                    if num_val > max_spec_width:
                        max_spec_width = num_val
                if is_escape_formatter and any(
                    ch in format_spec for ch in "<>&\"'"
                ):
                    max_spec_width *= 5
                if total_len + max_spec_width > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        "Format string width exceeds maximum allowed size."
                    )

            if field_name == "":
                if auto_index is False:
                    raise ValueError(
                        "cannot switch from manual field specification "
                        "to automatic field numbering"
                    )
                field_name = str(auto_index)
                auto_index += 1
            elif field_name.isdigit():
                if auto_index:
                    raise ValueError(
                        "cannot switch from manual field specification "
                        "to automatic field numbering"
                    )
                auto_index = False

            obj, arg_used = self.get_field(field_name, args, kwargs)
            used_args.add(arg_used)

            remaining = MAX_RENDERED_LENGTH - total_len + 64
            esc_factor = 4 if conversion in ("r", "a") else 1
            _check_bounded_value(
                obj,
                remaining,
                escape_factor=esc_factor,
                markup_escape=is_escape_formatter,
            )

            if (
                isinstance(obj, int)
                and not isinstance(obj, bool)
                and format_spec
                and format_spec.endswith("b")
                and total_len + obj.bit_length() + 3 > MAX_RENDERED_LENGTH
            ):
                raise SecurityError(
                    "Formatted output exceeds maximum allowed length."
                )

            obj = self.convert_field(obj, conversion)
            piece = self.format_field(obj, format_spec or "")
            total_len += len(piece)
            if total_len > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed length."
                )
            parts.append(piece)

        joined = parts[0] if len(parts) == 1 else "".join(parts)
        return joined, int(auto_index) if isinstance(auto_index, int) else 0


class _BoundedSandboxedEscapeFormatter(_BoundedSandboxedFormatter, EscapeFormatter):
    """Incremental EscapeFormatter preserving Markup escaping semantics."""

    def format_field(self, value: Any, format_spec: str) -> str:
        if hasattr(value, "__html_format__"):
            rv: Any = value.__html_format__(format_spec)
        elif hasattr(value, "__html__"):
            if format_spec:
                raise ValueError(
                    f"Format specifier {format_spec} given, but {type(value)} "
                    "does not define __html_format__. A class that defines "
                    "__html__ must define __html_format__ to work with format "
                    "specifiers."
                )
            rv = value.__html__()
        else:
            rv = super(EscapeFormatter, self).format_field(value, str(format_spec))
        if self.escape == Markup.escape:
            return _escape_markup_str(rv)
        return str(self.escape(rv))


def _check_replace_size(
    s_str: str,
    old_str: str,
    new_str: str,
    count: int | None,
) -> None:
    """Pre-check string replace output length before allocating."""
    if count == 0:
        return
    if old_str == "":
        occurrences = len(s_str) + 1
        if count is not None and count >= 0:
            occurrences = min(occurrences, count)
        est_len = len(s_str) + occurrences * len(new_str)
    else:
        occurrences = s_str.count(old_str)
        if count is not None and count >= 0:
            occurrences = min(occurrences, count)
        est_len = len(s_str) + occurrences * (len(new_str) - len(old_str))

    if est_len > MAX_RENDERED_LENGTH:
        raise SecurityError(
            "String replace output exceeds maximum allowed size."
        )


class _NoFoldCodeGenerator(CodeGenerator):
    """CodeGenerator that disables compile-time folding of non-literal nodes.

    Prevents Jinja2's Output constant-folder from evaluating literal binary
    expressions (e.g. ``('a' * 10000) * 10000``, ``'%10000000s' % 'a'``,
    ``9 ** 999999``) at compile time before ``call_binop`` executes. Also
    routes ``~`` string concatenation through ``_bounded_concat``.
    """

    def _output_child_to_const(
        self,
        node: nodes.Expr,
        frame: Frame,
        finalize: Any,
    ) -> str:
        if not isinstance(node, (nodes.TemplateData, nodes.Const)):
            raise nodes.Impossible()
        return super()._output_child_to_const(node, frame, finalize)

    def visit_Concat(self, node: nodes.Concat, frame: Frame) -> None:  # noqa: N802
        self.write("environment._bounded_concat(context.eval_ctx, (")
        for arg in node.nodes:
            self.visit(arg, frame)
            self.write(", ")
        self.write("))")


class _HardenedSandboxedEnvironment(SandboxedEnvironment):
    """SandboxedEnvironment with bounded binops, filters, concat, and range()."""

    intercepted_binops = frozenset({"*", "**", "%", "+"})
    code_generator_class = _NoFoldCodeGenerator

    def __init__(self, **kwargs: Any) -> None:
        # Disable AST optimizer constant folding so all binops and filters
        # execute through runtime sandbox guards.
        kwargs["optimized"] = False
        super().__init__(**kwargs)
        self.globals["range"] = _bounded_range
        self._wrap_amplification_filters()

    def _wrap_amplification_filters(self) -> None:
        """Wrap built-in filters capable of large output amplification."""
        orig_format = self.filters["format"]
        orig_replace = self.filters["replace"]
        orig_join = self.filters["join"]
        orig_center = self.filters["center"]
        orig_indent = self.filters["indent"]
        orig_wordwrap = self.filters["wordwrap"]

        def _safe_format(value: Any, *args: Any, **kwargs: Any) -> str:
            if args and kwargs:
                return orig_format(value, *args, **kwargs)
            fmt = soft_str(value)
            result = _bounded_printf_format(fmt, kwargs or args)
            return result if isinstance(result, str) else str(result)

        @pass_eval_context
        def _safe_replace(
            eval_ctx: Any,
            s: Any,
            old: Any,
            new: Any,
            count: int | None = None,
        ) -> Any:
            _check_replace_size(str(s), str(old), str(new), count)
            result = orig_replace(eval_ctx, s, old, new, count)
            if len(result) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "String replace output exceeds maximum allowed size."
                )
            return result

        @pass_eval_context
        def _safe_join(
            eval_ctx: Any,
            value: Iterable[Any],
            d: str = "",
            attribute: str | int | None = None,
        ) -> Any:
            sep_len = len(str(d))
            getter = (
                make_attrgetter(eval_ctx.environment, attribute)
                if attribute is not None
                else None
            )
            items: list[Any] = []
            total_len = 0
            for item in value:
                elem = getter(item) if getter is not None else item
                if items:
                    total_len += sep_len
                total_len += len(str(elem))
                if total_len > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        "Joined output exceeds maximum allowed size."
                    )
                items.append(item)
            result = orig_join(eval_ctx, items, d=d, attribute=attribute)
            if len(result) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Joined output exceeds maximum allowed size."
                )
            return result

        def _safe_center(value: Any, width: int = 80) -> str:
            if isinstance(width, int) and width > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Center width exceeds maximum allowed size."
                )
            result = orig_center(value, width)
            if len(result) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Centered output exceeds maximum allowed size."
                )
            return result

        def _safe_indent(
            s: Any,
            width: int | str = 4,
            first: bool = False,
            blank: bool = False,
        ) -> Any:
            if isinstance(width, str):
                indent_len = len(width)
            elif isinstance(width, int):
                if width > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        "Indent width exceeds maximum allowed size."
                    )
                indent_len = max(0, width)
            else:
                indent_len = 0

            s_str = str(s)
            line_count = s_str.count("\n") + 1
            if (
                indent_len > MAX_RENDERED_LENGTH
                or line_count * indent_len > MAX_RENDERED_LENGTH
                or len(s_str) + line_count * indent_len > MAX_RENDERED_LENGTH
            ):
                raise SecurityError(
                    "Indent output exceeds maximum allowed size."
                )
            result = orig_indent(s, width=width, first=first, blank=blank)
            if len(result) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Indent output exceeds maximum allowed size."
                )
            return result

        @pass_environment
        def _safe_wordwrap(
            environment: Any,
            s: Any,
            width: int = 79,
            break_long_words: bool = True,
            wrapstring: str | None = None,
            break_on_hyphens: bool = True,
        ) -> str:
            s_str = str(s)
            effective_wrap = (
                environment.newline_sequence
                if wrapstring is None
                else str(wrapstring)
            )
            if len(effective_wrap) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Wordwrap output exceeds maximum allowed size."
                )
            if isinstance(width, int) and width > 0:
                est_lines = max(
                    len(s_str) // width + s_str.count("\n") + 1,
                    1,
                )
                if (
                    len(s_str) + max(0, est_lines - 1) * len(effective_wrap)
                    > MAX_RENDERED_LENGTH
                ):
                    raise SecurityError(
                        "Wordwrap output exceeds maximum allowed size."
                    )
            result = orig_wordwrap(
                environment,
                s,
                width=width,
                break_long_words=break_long_words,
                wrapstring=wrapstring,
                break_on_hyphens=break_on_hyphens,
            )
            if len(result) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Wordwrap output exceeds maximum allowed size."
                )
            return result

        self.filters["format"] = _safe_format
        self.filters["replace"] = _safe_replace
        self.filters["join"] = _safe_join
        self.filters["center"] = _safe_center
        self.filters["indent"] = _safe_indent
        self.filters["wordwrap"] = _safe_wordwrap

    def _bounded_concat(self, eval_ctx: Any, parts: Iterable[Any]) -> str:
        """Bounded implementation of Jinja2 ``~`` string concatenation."""
        use_markup = bool(eval_ctx.autoescape)
        collected: list[Any] = []
        total_len = 0
        for part in parts:
            text = str(part)
            total_len += len(text)
            if total_len > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Sequence concatenation exceeds maximum allowed size."
                )
            collected.append(part if use_markup else text)
        if use_markup:
            return Markup("").join(collected)
        return "".join(collected)

    def call_binop(
        self,
        context: Any,
        operator: str,
        left: Any,
        right: Any,
    ) -> Any:
        """Guard '*', '+', '%', and '**' against memory/CPU exhaustion."""
        if operator == "*":
            seq, factor = None, None
            if isinstance(left, _SEQUENCE_TYPES) and isinstance(right, int):
                seq, factor = left, right
            elif isinstance(right, _SEQUENCE_TYPES) and isinstance(left, int):
                seq, factor = right, left

            if seq is not None and factor is not None:
                max_len = (
                    MAX_CONTAINER_LENGTH
                    if isinstance(seq, _CONTAINER_SEQUENCE_TYPES)
                    else MAX_RENDERED_LENGTH
                )
                if factor > MAX_SEQUENCE_REPEAT or (
                    factor > 0 and len(seq) * factor > max_len
                ):
                    raise SecurityError(
                        "Sequence repetition exceeds maximum allowed size."
                    )
        elif operator == "+":
            if isinstance(left, _SEQUENCE_TYPES) and isinstance(
                right, _SEQUENCE_TYPES
            ):
                max_len = (
                    MAX_CONTAINER_LENGTH
                    if isinstance(left, _CONTAINER_SEQUENCE_TYPES)
                    and isinstance(right, _CONTAINER_SEQUENCE_TYPES)
                    else MAX_RENDERED_LENGTH
                )
                if len(left) + len(right) > max_len:
                    raise SecurityError(
                        "Sequence concatenation exceeds maximum allowed size."
                    )
        elif operator == "%":
            if isinstance(left, (str, bytes, bytearray)):
                return _bounded_printf_format(left, right)
        elif operator == "**":
            if isinstance(left, (int, float, complex)) and isinstance(
                right, (int, float, complex)
            ):
                if isinstance(right, complex) or abs(right) > MAX_EXPONENT:
                    raise SecurityError(
                        "Exponent exceeds maximum allowed value."
                    )
                if (
                    isinstance(left, int)
                    and isinstance(right, int)
                    and right > 0
                    and abs(left) > 1
                    and left.bit_length() * right > MAX_POW_BITS
                ):
                    raise SecurityError(
                        "Exponentiation result exceeds maximum allowed size."
                    )

        return super().call_binop(context, operator, left, right)

    def wrap_str_format(self, value: Any) -> Callable[..., str] | None:
        """Wrap str.format() and str.format_map() with incremental bounded formatter."""
        if not isinstance(
            value, (types.MethodType, types.BuiltinMethodType)
        ) or value.__name__ not in ("format", "format_map"):
            return None

        f_self: Any = value.__self__
        if not isinstance(f_self, str):
            return None

        str_type: type[str] = type(f_self)
        is_format_map = value.__name__ == "format_map"
        formatter: SandboxedFormatter
        if isinstance(f_self, Markup):
            formatter = _BoundedSandboxedEscapeFormatter(self, escape=f_self.escape)
        else:
            formatter = _BoundedSandboxedFormatter(self)

        vformat = formatter.vformat

        def _bounded_format_wrapper(*args: Any, **kwargs: Any) -> str:
            if is_format_map:
                if kwargs:
                    raise TypeError("format_map() takes no keyword arguments")
                if len(args) != 1:
                    raise TypeError(
                        f"format_map() takes exactly one argument ({len(args)} given)"
                    )
                kwargs = args[0]
                args = ()

            return str_type(vformat(f_self, args, kwargs))

        return update_wrapper(_bounded_format_wrapper, value)

    def call(
        __self,  # noqa: N805
        __context: Any,
        __obj: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Guard string/bytes amplification methods called directly on values."""
        owner = getattr(__obj, "__self__", None)
        method_name = getattr(__obj, "__name__", None)
        if isinstance(owner, (str, bytes, bytearray)) and isinstance(method_name, str):
            if method_name in ("center", "ljust", "rjust", "zfill"):
                width = args[0] if args else kwargs.get("width")
                if isinstance(width, int) and width > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        f"String {method_name}() width exceeds maximum allowed size."
                    )
            elif method_name == "expandtabs":
                tabsize = args[0] if args else kwargs.get("tabsize", 8)
                if isinstance(tabsize, int) and tabsize > 0:
                    tab_char: Any = (
                        b"\t" if isinstance(owner, (bytes, bytearray)) else "\t"
                    )
                    if (
                        tabsize > MAX_RENDERED_LENGTH
                        or len(owner) + owner.count(tab_char) * tabsize
                        > MAX_RENDERED_LENGTH
                    ):
                        raise SecurityError(
                            "String expandtabs() output exceeds maximum allowed size."
                        )
            elif method_name == "replace" and isinstance(owner, str) and len(args) >= 2:
                count_arg = args[2] if len(args) >= 3 else kwargs.get("count")
                _check_replace_size(owner, str(args[0]), str(args[1]), count_arg)
            elif method_name == "join" and isinstance(owner, str) and args:
                sep_len = len(owner)
                total_len = 0
                items: list[str] = []
                for item in args[0]:
                    s_item = str(item)
                    if items:
                        total_len += sep_len
                    total_len += len(s_item)
                    if total_len > MAX_RENDERED_LENGTH:
                        raise SecurityError(
                            "Joined output exceeds maximum allowed size."
                        )
                    items.append(s_item)
                args = (items, *args[1:])
            elif method_name in ("format", "format_map") and isinstance(owner, str):
                if not __self.is_safe_callable(__obj):
                    raise SecurityError(f"{__obj!r} is not safely callable")
                wrapped_fmt = __self.wrap_str_format(__obj)
                if wrapped_fmt is not None:
                    return wrapped_fmt(*args, **kwargs)
        elif isinstance(owner, list) and isinstance(method_name, str):
            if method_name in ("append", "insert"):
                if len(owner) >= MAX_CONTAINER_LENGTH:
                    raise SecurityError(
                        "List length exceeds maximum allowed size."
                    )
            elif method_name == "extend" and args:
                other = args[0]
                if isinstance(other, Sized):
                    if len(owner) + len(other) > MAX_CONTAINER_LENGTH:
                        raise SecurityError(
                            "List length exceeds maximum allowed size."
                        )
                elif isinstance(other, Iterable):
                    remaining = MAX_CONTAINER_LENGTH - len(owner)
                    buf: list[Any] = []
                    for elem in other:
                        if len(buf) >= remaining:
                            raise SecurityError(
                                "List length exceeds maximum allowed size."
                            )
                        buf.append(elem)
                    args = (buf, *args[1:])

        result = super().call(__context, __obj, *args, **kwargs)
        if (
            isinstance(owner, (str, bytes, bytearray))
            and isinstance(result, (str, bytes, bytearray))
            and len(result) > MAX_RENDERED_LENGTH
        ):
            raise SecurityError(
                "String operation output exceeds maximum allowed size."
            )
        return result


_env = _HardenedSandboxedEnvironment(undefined=StrictUndefined)


@lru_cache(maxsize=512)
def _compile_template(template: str) -> Template:
    """Compile and cache a sandboxed Jinja2 template string."""
    return _env.from_string(template)


def evaluate_expression(template: str, context: dict[str, Any]) -> str:
    """Evaluate a Jinja2 template string against the given context.

    Uses a sandboxed environment to prevent SSTI and template DoS attacks.
    Supports ``{{ steps.step_id.output.field }}`` and
    ``{{ trigger.payload.field }}`` syntax for accessing workflow execution
    data.

    Args:
        template: Jinja2 template string to evaluate.
        context: Dictionary of variables available in the template.

    Returns:
        The rendered string result.

    Raises:
        AppError: EXPRESSION_ERROR on syntax errors, undefined variables,
                  resource limit violations, or sandbox security violations.
    """
    if not template:
        return ""

    if len(template) > MAX_TEMPLATE_LENGTH:
        raise AppError(
            code="EXPRESSION_ERROR",
            message=(
                f"Template length {len(template)} exceeds maximum of "
                f"{MAX_TEMPLATE_LENGTH} characters."
            ),
            status_code=400,
        )

    # Strip internal runtime keys (e.g. _session, _depth, _tenant_id) so user
    # templates can never read SQLAlchemy sessions or internal control metadata.
    safe_context = {k: v for k, v in context.items() if not k.startswith("_")}

    try:
        compiled = _compile_template(template)
        rendered = compiled.render(**safe_context)
    except TemplateSyntaxError as exc:
        logger.warning(
            "expression_syntax_error",
            template=template[:200],
            error=str(exc),
        )
        raise AppError(
            code="EXPRESSION_ERROR",
            message=f"Template syntax error: {exc}",
            status_code=400,
        ) from exc
    except UndefinedError as exc:
        logger.warning(
            "expression_undefined_error",
            template=template[:200],
            error=str(exc),
        )
        raise AppError(
            code="EXPRESSION_ERROR",
            message=f"Undefined variable in expression: {exc}",
            status_code=400,
        ) from exc
    except SecurityError as exc:
        logger.warning(
            "expression_security_error",
            template=template[:200],
            error=str(exc),
        )
        raise AppError(
            code="EXPRESSION_ERROR",
            message=f"Unsafe expression blocked: {exc}",
            status_code=400,
        ) from exc
    except Exception as exc:
        logger.error(
            "expression_evaluation_error",
            template=template[:200],
            error=str(exc),
            exc_info=True,
        )
        raise AppError(
            code="EXPRESSION_ERROR",
            message=f"Expression evaluation failed: {exc}",
            status_code=400,
        ) from exc

    if len(rendered) > MAX_RENDERED_LENGTH:
        raise AppError(
            code="EXPRESSION_ERROR",
            message=(
                f"Rendered expression size {len(rendered)} exceeds maximum of "
                f"{MAX_RENDERED_LENGTH} characters."
            ),
            status_code=400,
        )

    return rendered
