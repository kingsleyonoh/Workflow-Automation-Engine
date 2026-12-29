"""Sandboxed Jinja2 expression evaluator for workflow data mapping.

Uses a hardened jinja2.sandbox.SandboxedEnvironment subclass to safely
evaluate user-provided template expressions with resource bounds (template
size, range length, sequence repetition, and rendered output size).
Supports step output references and trigger payload access within execution
context. NEVER uses default jinja2.Environment.
"""

from functools import lru_cache
from typing import Any

from jinja2 import StrictUndefined, Template, TemplateSyntaxError, UndefinedError
from jinja2.sandbox import SandboxedEnvironment, SecurityError

from src.lib.logger import get_logger
from src.lib.utils import AppError

logger = get_logger(__name__)

MAX_TEMPLATE_LENGTH = 10_000
MAX_RENDERED_LENGTH = 1_048_576
MAX_RANGE_LENGTH = 1_000
MAX_SEQUENCE_REPEAT = 10_000


def _bounded_range(*args: int) -> range:
    """Bounded range() global preventing CPU/memory DoS in Jinja2 loops."""
    r = range(*args)
    if len(r) > MAX_RANGE_LENGTH:
        raise SecurityError(
            f"range() length {len(r)} exceeds maximum of {MAX_RANGE_LENGTH}."
        )
    return r


class _HardenedSandboxedEnvironment(SandboxedEnvironment):
    """SandboxedEnvironment with bounded sequence repetition and range()."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.globals["range"] = _bounded_range

    def call_binop(
        self,
        context: Any,
        operator: str,
        left: Any,
        right: Any,
    ) -> Any:
        """Guard '*' sequence/string repetition against memory exhaustion."""
        if operator == "*":
            seq, factor = None, None
            if isinstance(left, (str, bytes, list, tuple)) and isinstance(right, int):
                seq, factor = left, right
            elif isinstance(right, (str, bytes, list, tuple)) and isinstance(left, int):
                seq, factor = right, left

            if seq is not None and factor is not None:
                if factor > MAX_SEQUENCE_REPEAT or (
                    factor > 0 and len(seq) * factor > MAX_RENDERED_LENGTH
                ):
                    raise SecurityError(
                        "Sequence repetition exceeds maximum allowed size."
                    )
        return super().call_binop(context, operator, left, right)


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
