"""Sandboxed Jinja2 expression evaluator for workflow data mapping.

Uses jinja2.sandbox.SandboxedEnvironment to safely evaluate user-provided
template expressions. Supports step output references and trigger payload
access within execution context. NEVER uses default jinja2.Environment.
"""

from functools import lru_cache
from typing import Any

from jinja2 import StrictUndefined, Template, TemplateSyntaxError, UndefinedError
from jinja2.sandbox import SandboxedEnvironment, SecurityError

from src.lib.logger import get_logger
from src.lib.utils import AppError

logger = get_logger(__name__)

_env = SandboxedEnvironment(undefined=StrictUndefined)


@lru_cache(maxsize=512)
def _compile_template(template: str) -> Template:
    """Compile and cache a sandboxed Jinja2 template string."""
    return _env.from_string(template)


def evaluate_expression(template: str, context: dict[str, Any]) -> str:
    """Evaluate a Jinja2 template string against the given context.

    Uses a sandboxed environment to prevent SSTI attacks. Supports
    ``{{ steps.step_id.output.field }}`` and ``{{ trigger.payload.field }}``
    syntax for accessing workflow execution data.

    Args:
        template: Jinja2 template string to evaluate.
        context: Dictionary of variables available in the template.

    Returns:
        The rendered string result.

    Raises:
        AppError: EXPRESSION_ERROR on syntax errors, undefined variables,
                  or sandbox security violations.
    """
    if not template:
        return ""

    # Strip internal runtime keys (e.g. _session, _depth, _tenant_id) so user
    # templates can never read SQLAlchemy sessions or internal control metadata.
    safe_context = {k: v for k, v in context.items() if not k.startswith("_")}

    try:
        compiled = _compile_template(template)
        return compiled.render(**safe_context)
    except TemplateSyntaxError as exc:
        logger.warning(
            "expression_syntax_error",
            template=template,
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
            template=template,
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
            template=template,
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
            template=template,
            error=str(exc),
            exc_info=True,
        )
        raise AppError(
            code="EXPRESSION_ERROR",
            message=f"Expression evaluation failed: {exc}",
            status_code=400,
        ) from exc
