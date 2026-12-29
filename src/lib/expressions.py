"""Sandboxed Jinja2 expression evaluator for workflow data mapping.

Uses a hardened jinja2.sandbox.SandboxedEnvironment subclass to safely
evaluate user-provided template expressions with resource bounds (template
size, range length, binary operator amplification, filter amplification,
and rendered output size). Supports step output references and trigger
payload access within execution context. NEVER uses default
jinja2.Environment.
"""

import re
import string
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache, update_wrapper
from typing import Any

from jinja2 import (
    StrictUndefined,
    Template,
    TemplateSyntaxError,
    UndefinedError,
    nodes,
    pass_environment,
    pass_eval_context,
)
from jinja2.compiler import CodeGenerator, Frame
from jinja2.filters import make_attrgetter
from jinja2.sandbox import SandboxedEnvironment, SecurityError
from markupsafe import Markup

from src.lib.logger import get_logger
from src.lib.utils import AppError

logger = get_logger(__name__)

MAX_TEMPLATE_LENGTH = 10_000
MAX_RENDERED_LENGTH = 1_048_576
MAX_RANGE_LENGTH = 1_000
MAX_SEQUENCE_REPEAT = 10_000
MAX_EXPONENT = 1_000
MAX_POW_BITS = 100_000

_SEQUENCE_TYPES = (str, bytes, bytearray, list, tuple)
_STR_FORMAT_SPEC_NUM_RE = re.compile(r"\d+")
_STR_FORMAT_PREC_RE = re.compile(r"\.(\d+)")


def _estimate_value_length(value: Any) -> int:
    """Return a cheap O(1) lower-bound length estimate without calling str()."""
    if isinstance(value, (str, bytes, bytearray)):
        return len(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value.bit_length() // 3 + 1
    if isinstance(value, (list, tuple, dict, set)):
        return max(2, len(value))
    return 0


def _bounded_range(*args: int) -> range:
    """Bounded range() global preventing CPU/memory DoS in Jinja2 loops."""
    r = range(*args)
    if len(r) > MAX_RANGE_LENGTH:
        raise SecurityError(
            f"range() length {len(r)} exceeds maximum of {MAX_RANGE_LENGTH}."
        )
    return r


def _validate_printf_format(
    fmt: str | bytes | bytearray,
    args: Any,
) -> None:
    """Reject printf-style format strings with excessive widths or output."""
    fmt_str = (
        fmt.decode("latin-1") if isinstance(fmt, (bytes, bytearray)) else str(fmt)
    )
    pos_args: tuple[Any, ...] = args if isinstance(args, tuple) else (args,)
    mapping: Mapping[Any, Any] | None = args if isinstance(args, Mapping) else None

    total_width = 0
    total_output = 0
    arg_idx = 0
    i = 0
    n = len(fmt_str)

    while i < n:
        pct = fmt_str.find("%", i)
        if pct == -1:
            total_output += n - i
            if total_output > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed size."
                )
            break

        total_output += pct - i
        if total_output > MAX_RENDERED_LENGTH:
            raise SecurityError(
                "Formatted output exceeds maximum allowed size."
            )

        i = pct + 1
        if i >= n:
            break

        # Escaped literal "%%" consumes no arguments.
        if fmt_str[i] == "%":
            total_output += 1
            if total_output > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed size."
                )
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
                break
            mapping_key = fmt_str[key_start : i - 1]

        while i < n and fmt_str[i] in "#0- +":
            i += 1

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

        if i < n and fmt_str[i] in "hlL":
            i += 1

        if i >= n:
            break
        conv = fmt_str[i]
        i += 1

        w_val = 0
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
            if w_val > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )
            total_width += w_val
            if total_width > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )
        elif width_token is not None:
            w_val = int(width_token)
            if w_val > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )
            total_width += w_val
            if total_width > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )

        p_val: int | None = None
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
            if p_val > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string precision exceeds maximum allowed size."
                )
            total_width += p_val
            if total_width > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )
        elif prec_token is not None:
            p_val = int(prec_token) if prec_token else 0
            if p_val > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string precision exceeds maximum allowed size."
                )
            total_width += p_val
            if total_width > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Format string width exceeds maximum allowed size."
                )

        val: Any = None
        if mapping_key is not None:
            if mapping is not None and mapping_key in mapping:
                val = mapping[mapping_key]
        elif arg_idx < len(pos_args):
            val = pos_args[arg_idx]
            arg_idx += 1

        val_len = _estimate_value_length(val)
        if (
            p_val is not None
            and conv in ("s", "r", "a", "b")
            and isinstance(val, (str, bytes, bytearray))
        ):
            val_len = min(val_len, p_val)

        total_output += max(w_val, p_val or 0, val_len)
        if total_output > MAX_RENDERED_LENGTH:
            raise SecurityError(
                "Formatted output exceeds maximum allowed size."
            )


def _validate_str_format_call(
    fmt: str,
    args: tuple[Any, ...],
    kwargs: Mapping[Any, Any],
) -> None:
    """Reject dynamic format specs and excessive str.format()/format_map() widths."""
    formatter = string.Formatter()
    total_width = 0
    total_output = 0
    auto_index = 0

    for literal, field_name, format_spec, _conv in formatter.parse(fmt):
        total_output += len(literal)
        if total_output > MAX_RENDERED_LENGTH:
            raise SecurityError(
                "Formatted output exceeds maximum allowed size."
            )
        if field_name is None:
            continue

        field_width = 0
        spec_prec: int | None = None
        if format_spec:
            if "{" in format_spec or "}" in format_spec:
                raise SecurityError(
                    "Dynamic format specifiers are not allowed"
                )
            for num_str in _STR_FORMAT_SPEC_NUM_RE.findall(format_spec):
                val = int(num_str)
                if val > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        "Format string width exceeds maximum allowed size."
                    )
                field_width = max(field_width, val)
                total_width += val
                if total_width > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        "Format string width exceeds maximum allowed size."
                    )
            prec_match = _STR_FORMAT_PREC_RE.search(format_spec)
            if prec_match is not None:
                spec_prec = int(prec_match.group(1))

        field_val: Any = None
        if field_name == "":
            if auto_index < len(args):
                field_val = args[auto_index]
            auto_index += 1
        elif "." not in field_name and "[" not in field_name:
            if field_name.isdigit():
                idx = int(field_name)
                if idx < len(args):
                    field_val = args[idx]
            elif field_name in kwargs:
                field_val = kwargs[field_name]

        val_len = _estimate_value_length(field_val)
        if spec_prec is not None and isinstance(field_val, (str, bytes, bytearray)):
            val_len = min(val_len, spec_prec)

        total_output += max(field_width, val_len)
        if total_output > MAX_RENDERED_LENGTH:
            raise SecurityError(
                "Formatted output exceeds maximum allowed size."
            )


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
            if not (args and kwargs):
                _validate_printf_format(str(value), kwargs or args)
            result = orig_format(value, *args, **kwargs)
            if len(result) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed size."
                )
            return result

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
                if factor > MAX_SEQUENCE_REPEAT or (
                    factor > 0 and len(seq) * factor > MAX_RENDERED_LENGTH
                ):
                    raise SecurityError(
                        "Sequence repetition exceeds maximum allowed size."
                    )
        elif operator == "+":
            if isinstance(left, _SEQUENCE_TYPES) and isinstance(
                right, _SEQUENCE_TYPES
            ):
                if len(left) + len(right) > MAX_RENDERED_LENGTH:
                    raise SecurityError(
                        "Sequence concatenation exceeds maximum allowed size."
                    )
        elif operator == "%":
            if isinstance(left, (str, bytes, bytearray)):
                _validate_printf_format(left, right)
                result = super().call_binop(context, operator, left, right)
                if (
                    isinstance(result, (str, bytes, bytearray))
                    and len(result) > MAX_RENDERED_LENGTH
                ):
                    raise SecurityError(
                        "Formatted output exceeds maximum allowed size."
                    )
                return result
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
        """Guard str.format() and str.format_map() against padding amplification."""
        wrapped = super().wrap_str_format(value)
        if wrapped is None:
            return None

        fmt_str = value.__self__
        is_format_map = value.__name__ == "format_map"

        def _bounded_format_wrapper(*args: Any, **kwargs: Any) -> str:
            if is_format_map:
                mapping: Mapping[Any, Any] = (
                    args[0]
                    if not kwargs and len(args) == 1 and isinstance(args[0], Mapping)
                    else {}
                )
                _validate_str_format_call(fmt_str, (), mapping)
            else:
                _validate_str_format_call(fmt_str, args, kwargs)
            result = wrapped(*args, **kwargs)
            if len(result) > MAX_RENDERED_LENGTH:
                raise SecurityError(
                    "Formatted output exceeds maximum allowed size."
                )
            return result

        return update_wrapper(_bounded_format_wrapper, wrapped)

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
            elif method_name == "format" and isinstance(owner, str):
                _validate_str_format_call(owner, args, kwargs)
            elif method_name == "format_map" and isinstance(owner, str):
                mapping: Mapping[Any, Any] = (
                    args[0]
                    if not kwargs and len(args) == 1 and isinstance(args[0], Mapping)
                    else {}
                )
                _validate_str_format_call(owner, (), mapping)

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
