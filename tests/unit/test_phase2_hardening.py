"""Unit regression tests for Backbone Audit Phase 2 hardening.

Covers:
- Jinja2 sandbox DoS bounds (template length, range, repetition, output size)
- HTTP step transport error URL query scrubbing and finite timeout checks
- Sub-workflow internal context stripping and total invocation cap
- Webhook timestamped HMAC replay protection and webhook replay overrides
- Global ASGI body size limit middleware (Content-Length + chunked streaming)
- Bearer + X-API-Key auth compatibility and tenant key rotation endpoint
- Dynamic cron scheduler CRUD wiring, cron_expression validation, and Redis lock
"""

import array
import hashlib
import hmac
import os
import time
import tracemalloc
import uuid
from collections.abc import ItemsView, KeysView, ValuesView
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from markupsafe import Markup
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.db.models import Tenant
from src.lib.utils import AppError


class _SlottedBox:
    __slots__ = ("payload",)

    def __init__(self, payload: object) -> None:
        self.payload = payload

    def __repr__(self) -> str:
        return f"_SlottedBox({self.payload!r})"


class _SingleSlotBox:
    __slots__ = "payload"

    def __init__(self, payload: object) -> None:
        self.payload = payload

    def __repr__(self) -> str:
        return f"_SingleSlotBox({self.payload!r})"


class _CyclicSlotted:
    __slots__ = ("ref",)

    def __init__(self) -> None:
        self.ref: object = None

    def __repr__(self) -> str:
        return "_CyclicSlotted(...)"

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:devpass@localhost:5435/workflows_test",
)


@pytest.fixture
async def test_session_factory(_run_migrations):
    """Create a session factory connected to the test database."""
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    yield factory
    await engine.dispose()


@pytest.fixture
def patched_app(test_session_factory, redis_client):
    """FastAPI app wired to test DB and Redis."""
    with (
        patch(
            "src.api.middleware.auth.async_session_factory",
            test_session_factory,
        ),
        patch(
            "src.api.tenants.async_session_factory",
            test_session_factory,
        ),
        patch(
            "src.api.workflows.async_session_factory",
            test_session_factory,
        ),
        patch(
            "src.api.middleware.rate_limit.get_redis",
            return_value=redis_client,
        ),
    ):
        from src.main import app

        yield app


class TestJinja2DoSHardening:
    """Verify Jinja2 expression evaluator bounds CPU/memory DoS vectors."""

    def test_oversized_template_rejected(self):
        from src.lib.expressions import MAX_TEMPLATE_LENGTH, evaluate_expression

        huge_template = "a" * (MAX_TEMPLATE_LENGTH + 1)
        with pytest.raises(AppError) as exc_info:
            evaluate_expression(huge_template, {})
        assert exc_info.value.code == "EXPRESSION_ERROR"
        assert "Template length" in exc_info.value.message

    def test_excessive_range_loop_blocked(self):
        from src.lib.expressions import evaluate_expression

        tpl = "{% for i in range(100000) %}x{% endfor %}"
        with pytest.raises(AppError) as exc_info:
            evaluate_expression(tpl, {})
        assert exc_info.value.code == "EXPRESSION_ERROR"
        assert "Unsafe expression blocked" in exc_info.value.message
        assert "range() length" in exc_info.value.message

    def test_small_range_loop_still_allowed(self):
        from src.lib.expressions import evaluate_expression

        tpl = "{% for i in range(3) %}{{ i }}{% endfor %}"
        assert evaluate_expression(tpl, {}) == "012"

    def test_excessive_string_repetition_blocked(self):
        from src.lib.expressions import evaluate_expression

        with pytest.raises(AppError) as exc_info:
            evaluate_expression("{{ 'a' * 2000000 }}", {})
        assert exc_info.value.code == "EXPRESSION_ERROR"
        assert "Unsafe expression blocked" in exc_info.value.message
        assert "Sequence repetition" in exc_info.value.message

    def test_call_binop_intercepts_literal_and_runtime_ops(self):
        from src.lib import expressions

        expressions._compile_template.cache_clear()
        calls: list[str] = []
        orig_call_binop = expressions._HardenedSandboxedEnvironment.call_binop

        def _spy_call_binop(self, context, operator, left, right):
            calls.append(operator)
            return orig_call_binop(self, context, operator, left, right)

        with patch.object(
            expressions._HardenedSandboxedEnvironment,
            "call_binop",
            autospec=True,
            side_effect=_spy_call_binop,
        ):
            assert expressions.evaluate_expression("{{ 'a' * 3 }}", {}) == "aaa"
            assert expressions.evaluate_expression("{{ s + 'b' }}", {"s": "a"}) == "ab"
            assert expressions.evaluate_expression("{{ '%s' % 'ok' }}", {}) == "ok"
            assert expressions.evaluate_expression("{{ 2 ** 3 }}", {}) == "8"

        assert "*" in calls
        assert "+" in calls
        assert "%" in calls
        assert "**" in calls

    @pytest.mark.parametrize(
        ("tpl", "ctx", "expected_snippet"),
        [
            (
                "{{ (('a' * 10000) * 10000) | length }}",
                {},
                "Sequence repetition",
            ),
            (
                "{{ ((s * 5000) * 500) | length }}",
                {"s": "a"},
                "Sequence repetition",
            ),
            (
                "{{ (500 * (5000 * s)) | length }}",
                {"s": "a"},
                "Sequence repetition",
            ),
            (
                "{% set s = namespace(v='a') %}"
                "{% for i in range(24) %}{% set s.v = s.v + s.v %}{% endfor %}"
                "{{ s.v | length }}",
                {},
                "Sequence concatenation",
            ),
            (
                "{% set s = namespace(v='a') %}"
                "{% for i in range(24) %}{% set s.v = s.v ~ s.v %}{% endfor %}"
                "{{ s.v | length }}",
                {},
                "Sequence concatenation",
            ),
            (
                "{{ ('%10000000s' % 'a') | length }}",
                {},
                "Format string width",
            ),
            (
                "{{ ('%*s' % (10000000, 'a')) | length }}",
                {},
                "Format string width",
            ),
            (
                "{{ 9 ** 999999 }}",
                {},
                "Exponent",
            ),
            (
                "{{ '%10000000s' | format('a') | length }}",
                {},
                "Format string width",
            ),
            (
                "{{ (('a' * 2000) | replace('a', 'b' * 2500)) | length }}",
                {},
                "String replace",
            ),
            (
                "{{ (range(1000) | list | join('a' * 5000)) | length }}",
                {},
                "Joined output",
            ),
            (
                "{{ ('a' | center(5000000)) | length }}",
                {},
                "Center width",
            ),
            (
                "{{ (('\\n' * 10000) | indent(1000, first=True, blank=True)) "
                "| length }}",
                {},
                "Indent output",
            ),
            (
                "{{ (('a' * 1000) | wordwrap(1, wrapstring='x' * 5000)) | length }}",
                {},
                "Wordwrap output",
            ),
            (
                "{{ '{0:10000000}'.format('a') | length }}",
                {},
                "Format string width",
            ),
        ],
    )
    def test_binop_and_filter_amplification_bypasses_blocked(
        self, tpl, ctx, expected_snippet
    ):
        from src.lib.expressions import evaluate_expression

        with pytest.raises(AppError) as exc_info:
            evaluate_expression(tpl, ctx)
        assert exc_info.value.code == "EXPRESSION_ERROR"
        assert "Unsafe expression blocked" in exc_info.value.message
        assert expected_snippet in exc_info.value.message

    def test_small_string_repetition_and_filters_still_allowed(self):
        from src.lib.expressions import evaluate_expression

        assert evaluate_expression("{{ 'ab' * 3 }}", {}) == "ababab"
        assert evaluate_expression("{{ 'hi %s' | format('there') }}", {}) == "hi there"
        assert evaluate_expression("{{ 'a-b' | replace('-', '_') }}", {}) == "a_b"
        assert evaluate_expression("{{ ['x', 'y'] | join(',') }}", {}) == "x,y"
        assert evaluate_expression("{{ 'a' | center(5) }}", {}) == "  a  "
        assert evaluate_expression("{{ 'a\\nb' | indent(2) }}", {}) == "a\n  b"
        assert evaluate_expression("{{ 'hello world' | wordwrap(5) }}", {}) == (
            "hello\nworld"
        )
        assert evaluate_expression('{{ "{0:.2f}".format(3.14159) }}', {}) == "3.14"
        assert (
            evaluate_expression(
                '{{ "{name}: {val:>5}".format_map({"name": "score", "val": 42}) }}',
                {},
            )
            == "score:    42"
        )
        assert evaluate_expression('{{ "%s=%d" % ("x", 42) }}', {}) == "x=42"
        assert evaluate_expression('{{ "%*s" % (10, "hi") }}', {}) == "        hi"
        assert (
            evaluate_expression('{{ "%*s" | format(10, "hi") }}', {}) == "        hi"
        )
        assert (
            evaluate_expression('{{ "100%% of %s" % "users" }}', {})
            == "100% of users"
        )
        assert evaluate_expression('{{ "{} {}".format("a", "b") }}', {}) == "a b"
        assert (
            evaluate_expression(
                '{{ "{name}: {val:>5}".format_map(m) }}',
                {"m": MappingProxyType({"name": "score", "val": 42})},
            )
            == "score:    42"
        )
        assert (
            evaluate_expression('{{ "100%% ok: %s" % "yes" }}', {})
            == "100% ok: yes"
        )
        assert (
            evaluate_expression('{{ "%(k)s" % {"k": "ok"} }}', {}) == "ok"
        )
        assert (
            evaluate_expression(
                '{{ (fmt % d).decode("ascii") }}',
                {"fmt": b"%(k)s", "d": {b"k": b"ok"}},
            )
            == "ok"
        )
        assert (
            evaluate_expression('{{ "%s=%d" | format("x", 42) }}', {}) == "x=42"
        )
        assert (
            evaluate_expression(
                "{{ tpl.format(val) }}",
                {"tpl": Markup("<b>{}</b>"), "val": "<script>"},
            )
            == "<b>&lt;script&gt;</b>"
        )
        assert (
            evaluate_expression(
                "{{ tpl % val }}",
                {"tpl": Markup("<b>%s</b>"), "val": "<script>"},
            )
            == "<b>&lt;script&gt;</b>"
        )
        assert (
            evaluate_expression(
                "{{ tpl | format(val) }}",
                {"tpl": Markup("<b>%s</b>"), "val": "<script>"},
            )
            == "<b>&lt;script&gt;</b>"
        )
        # Recovery Pass 4: legitimate small views, Markup !r/!a/%r/%a, slice, slots
        assert (
            evaluate_expression(
                '{{ "{0}".format({"a": 1}.keys()) }}',
                {},
            )
            == "dict_keys(['a'])"
        )
        assert (
            evaluate_expression(
                '{{ "{0}".format({"a": 1}.values()) }}',
                {},
            )
            == "dict_values([1])"
        )
        assert (
            evaluate_expression(
                '{{ "{0}".format({"a": 1}.items()) }}',
                {},
            )
            == "dict_items([('a', 1)])"
        )
        small_mp = MappingProxyType({"k": "v"})
        assert (
            evaluate_expression('{{ "{0}".format(m.values()) }}', {"m": small_mp})
            == "dict_values(['v'])"
        )
        assert (
            evaluate_expression('{{ "{0}".format(v) }}', {"v": KeysView(small_mp)})
            == "KeysView(mappingproxy({'k': 'v'}))"
        )
        assert (
            evaluate_expression('{{ "{0}".format(v) }}', {"v": ValuesView(small_mp)})
            == "ValuesView(mappingproxy({'k': 'v'}))"
        )
        assert (
            evaluate_expression('{{ "{0}".format(v) }}', {"v": ItemsView(small_mp)})
            == "ItemsView(mappingproxy({'k': 'v'}))"
        )
        assert (
            evaluate_expression(
                "{{ tpl.format(val) }}",
                {"tpl": Markup("{0!r}"), "val": "<tag>"},
            )
            == "&#39;&lt;tag&gt;&#39;"
        )
        assert (
            evaluate_expression(
                "{{ tpl % val }}",
                {"tpl": Markup("%r"), "val": "<tag>"},
            )
            == "&#39;&lt;tag&gt;&#39;"
        )
        assert (
            evaluate_expression(
                "{{ tpl % val }}",
                {"tpl": Markup("%a"), "val": "caf\u00e9"},
            )
            == "&#39;caf\\xe9&#39;"
        )
        assert (
            evaluate_expression(
                "{{ tpl % val }}",
                {"tpl": Markup("<b>%s</b>"), "val": Markup("<i>ok</i>")},
            )
            == "<b><i>ok</i></b>"
        )
        assert (
            evaluate_expression(
                "{{ tpl.format(val) }}",
                {"tpl": Markup("<b>{0}</b>"), "val": Markup("<i>ok</i>")},
            )
            == "<b><i>ok</i></b>"
        )
        assert (
            evaluate_expression('{{ "{0}".format(s) }}', {"s": slice(1, 10, 2)})
            == "slice(1, 10, 2)"
        )
        assert (
            evaluate_expression('{{ "{0}".format(b) }}', {"b": _SlottedBox("ok")})
            == "_SlottedBox('ok')"
        )
        assert (
            evaluate_expression(
                '{{ "{0}".format(arr) }}', {"arr": array.array("i", [1, 2])}
            )
            == "array('i', [1, 2])"
        )
        assert (
            evaluate_expression(
                '{{ "{0}".format(err) }}', {"err": ValueError("bad input")}
            )
            == "bad input"
        )
        assert (
            evaluate_expression(
                '{{ "{0!r}".format(err) }}', {"err": ValueError("bad input")}
            )
            == "ValueError('bad input')"
        )

    def test_format_sandbox_dunder_and_cyclic_safety(self):
        from src.lib.expressions import _check_bounded_value, evaluate_expression

        # Sandboxed dunder rejection must remain enforced via SandboxedFormatter
        with pytest.raises(AppError) as exc_info:
            evaluate_expression('{{ "{0.__class__}".format("a") }}', {})
        assert exc_info.value.code == "EXPRESSION_ERROR"
        assert "Unsafe expression blocked" in exc_info.value.message

        # Mixing manual and auto fields raises EXPRESSION_ERROR cleanly
        with pytest.raises(AppError) as mix_exc:
            evaluate_expression('{{ "{} {0}".format("a") }}', {})
        assert mix_exc.value.code == "EXPRESSION_ERROR"

        # Extra unconsumed positional args in % raises EXPRESSION_ERROR cleanly
        with pytest.raises(AppError) as extra_exc:
            evaluate_expression('{{ "%s" % ("a", "b") }}', {})
        assert extra_exc.value.code == "EXPRESSION_ERROR"

        # Cyclic containers do not infinite-loop during bounded size check
        cyclic_list: list = []
        cyclic_list.append(cyclic_list)
        assert (
            evaluate_expression('{{ "{0}".format(x) }}', {"x": cyclic_list})
            == "[[...]]"
        )
        assert (
            evaluate_expression('{{ "%s" % (x,) }}', {"x": cyclic_list})
            == "[[...]]"
        )

        cyclic_dict: dict = {}
        cyclic_dict["self"] = cyclic_dict
        assert (
            evaluate_expression('{{ "{0}".format(x) }}', {"x": cyclic_dict})
            == "{'self': {...}}"
        )
        assert (
            evaluate_expression('{{ "%s" % (x,) }}', {"x": cyclic_dict})
            == "{'self': {...}}"
        )

        # Cyclic dict views and cyclic slotted objects never infinite-loop
        assert (
            evaluate_expression(
                '{{ "{0}".format(x.values()) }}', {"x": cyclic_dict}
            )
            == "dict_values([{'self': {...}}])"
        )
        cyclic_view_dict: dict = {}
        cyclic_view = ValuesView(cyclic_view_dict)
        cyclic_view_dict["view"] = cyclic_view
        _check_bounded_value(cyclic_view, 1_048_576)

        cyclic_slot = _CyclicSlotted()
        cyclic_slot.ref = cyclic_slot
        assert (
            evaluate_expression('{{ "{0}".format(s) }}', {"s": cyclic_slot})
            == "_CyclicSlotted(...)"
        )

        # Cyclic BaseException args never infinite-loop
        cyclic_exc = ValueError()
        cyclic_exc.args = (cyclic_exc,)
        _check_bounded_value(cyclic_exc, 1_048_576)

        # Deep nesting never hits Python recursion limit in iterative size check
        deep: object = "ok"
        for _ in range(1500):
            deep = [deep]
        _check_bounded_value(deep, 1_048_576)

    @pytest.mark.parametrize(
        ("case_id", "tpl", "ctx", "expected_snippet"),
        [
            (
                "format_nested_dict_width",
                '{{ "{0:{w[n]}}".format("a", w={"n": 50000000}) | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_map_nested_dict_width",
                '{{ "{a:{w[n]}}".format_map({"a": "x", "w": {"n": 50000000}}) '
                "| length }}",
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_nested_attr_width",
                '{{ "{0:{w.n}}".format("a", w=namespace(n=50000000)) | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_nested_list_width",
                '{{ "{0:{w[0]}}".format("a", w=[50000000]) | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_nested_dict_precision",
                '{{ "{0:.{w[n]}f}".format(1.0, w={"n": 50000000}) | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_string_width_kwarg",
                '{{ "{0:{w}}".format("a", w="50000000") | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_string_precision_kwarg",
                '{{ "{0:{w}}".format(1.0, w=".50000000f") | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_string_align_width_pos",
                '{{ "{0:{1}}".format("a", "<50000000") | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "format_repeated_dynamic_spec",
                '{{ ("{0:{w}}" * 50).format("a", w=1000000) | length }}',
                {},
                "Dynamic format specifiers are not allowed",
            ),
            (
                "printf_cumulative_star_binop",
                "{{ (('%*s' * 50) % args) | length }}",
                {"args": (1_000_000, "a") * 50},
                "Format string width",
            ),
            (
                "printf_cumulative_star_filter",
                "{{ (('%*s' * 50) | format(*args)) | length }}",
                {"args": (1_000_000, "a") * 50},
                "Format string width",
            ),
            (
                "printf_cumulative_neg_star_binop",
                "{{ (('%*s' * 50) % neg_args) | length }}",
                {"neg_args": (-1_000_000, "a") * 50},
                "Format string width",
            ),
            (
                "format_repeated_static_width",
                '{{ ("{0:1000000}" * 50).format("a") | length }}',
                {},
                "Format string width",
            ),
            (
                "printf_repeated_output_binop",
                "{{ (('%s' * 5000) % big_args) | length }}",
                {"big_args": ("a" * 1000,) * 5000},
                "Formatted output exceeds",
            ),
            (
                "printf_repeated_output_filter",
                "{{ (('%s' * 5000) | format(*big_args)) | length }}",
                {"big_args": ("a" * 1000,) * 5000},
                "Formatted output exceeds",
            ),
            (
                "printf_bool_star_rejected",
                "{{ (('%*s' * 50) % bool_args) | length }}",
                {"bool_args": (True, "a") * 50},
                "Format string width must be an integer",
            ),
            (
                "printf_empty_dot_precision_width",
                "{{ ('%10000000.s' % 'a') | length }}",
                {},
                "Format string width",
            ),
            # --- Recovery Pass 3: Container / namespace repr amplification ---
            (
                "format_container_list_50x10k",
                '{{ ("{0}" * 500).format(["a" * 10000] * 50) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "pct_mapping_list_100x10k",
                "{{ (('%(k)s' * 100) % {'k': ['a' * 10000] * 100}) | length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_container_list_10x10k",
                '{{ ("{0}" * 500).format(["a" * 10000] * 10) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "pct_tuple_list_10x10k",
                "{{ (('%s' * 500) % ((['a' * 10000] * 10,) * 500)) | length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "filter_pos_list_10x10k",
                "{{ (('%s' * 500) | format(*([['a' * 10000] * 10] * 500))) "
                "| length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "filter_kw_list_10x10k",
                "{{ (('%(k)s' * 500) | format(k=['a' * 10000] * 10)) | length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_namespace_repr",
                '{{ ("{0}" * 500).format(namespace(a="x" * 10000, b="y" * 10000)) '
                "| length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "pct_namespace_repr",
                "{{ (('%(k)s' * 500) % {'k': namespace(a='x' * 10000, "
                "b='y' * 10000)}) | length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_dict_repr",
                '{{ ("{0}" * 500).format({"a": "x" * 10000}) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_single_huge_list",
                '{{ "{0}".format(["a" * 10000] * 200) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "pct_single_huge_list",
                '{{ ("%s" % (["a" * 10000] * 200,)) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_dag_shared_subcontainer_bomb",
                "{% set a = ['x' * 10000] * 10 %}"
                "{{ '{0}'.format([a] * 100) | length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            # --- Recovery Pass 3: Nested field references ---
            (
                "format_nested_dict_ref",
                '{{ ("{0[a]}" * 1500).format({"a": "x" * 10000}) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_nested_list_ref",
                '{{ ("{0[0]}" * 1500).format(["x" * 10000]) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_nested_ns_attr_ref",
                '{{ ("{w.a}" * 1500).format(w=namespace(a="x" * 10000)) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_map_nested_dict_ref",
                '{{ ("{w[a]}" * 1500).format_map({"w": {"a": "x" * 10000}}) '
                "| length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_map_ctx_dict_ref",
                '{{ ("{w[a]}" * 1000).format_map({"w": {"a": x}}) | length }}',
                {"x": "a" * 50_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_map_ctx_mapping_proxy_ref",
                '{{ ("{w[a]}" * 1000).format_map(m) | length }}',
                {
                    "m": MappingProxyType(
                        {"w": MappingProxyType({"a": "a" * 50_000})}
                    )
                },
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "indirect_bound_format_ref",
                '{% set f = ("{0[a]}" * 1500).format %}'
                '{{ f({"a": "x" * 10000}) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "indirect_bound_format_map_ref",
                '{% set f = ("{w[a]}" * 1500).format_map %}'
                '{{ f({"w": {"a": "x" * 10000}}) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            # --- Recovery Pass 3: Bytes mapping key ---
            (
                "bytes_mapping_key_amplification",
                "{{ ((fmt * 1000) % d) | length }}",
                {"fmt": b"%(k)s", "d": {b"k": b"a" * 10_000}},
                "Formatted output exceeds maximum allowed length",
            ),
            # --- Recovery Pass 3: !r / %r escape amplification ---
            (
                "format_repr_nul_1000",
                '{{ ("{0!r}" * 1000).format("\\x00" * 1000) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "format_repr_nul_500",
                '{{ ("{0!r}" * 1000).format("\\x00" * 500) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "pct_repr_nul_500",
                "{{ (('%(k)r' * 1000) % {'k': '\\x00' * 500}) | length }}",
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            # --- Recovery Pass 4: MappingView / slice / Collection / slots ---
            (
                "dict_values_format_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{{ "{0}".format(d.values()) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_keys_format_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({(i, s): 1}) %}"
                "{% endfor %}"
                '{{ "{0}".format(d.keys()) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_items_format_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{{ "{0}".format(d.items()) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_values_format_map_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{{ "{v}".format_map({"v": d.values()}) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_values_pct_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{{ ("%s" % (d.values(),)) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_values_filter_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{{ ("%s" | format(d.values())) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_values_indirect_ref_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{% set f = "{0}".format %}{{ f(d.values()) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_values_inside_list_empty_ctx",
                '{% set s = "a" * 9999 %}{% set d = {} %}'
                "{% for i in range(1000) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{{ "{0}".format([d.values()]) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_values_shared_list_dag_empty_ctx",
                '{% set s = "a" * 2000 %}{% set d = {} %}'
                "{% for i in range(50) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                '{% set v = d.values() %}{{ "{0}".format([v] * 100) | length }}',
                {},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_dict_values_400x9999_lt",
                '{% set s = "<" * 9999 %}{% set d = {} %}'
                "{% for i in range(400) %}{% set _ = d.update({i: s}) %}{% endfor %}"
                "{{ tpl.format(d.values()) | length }}",
                {"tpl": Markup("{0}")},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "mapping_proxy_values_300x10k",
                '{{ "{0}".format(mp.values()) | length }}',
                {"mp": MappingProxyType({i: "a" * 10_000 for i in range(300)})},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "mapping_view_keysview_underscore_mapping",
                '{{ "{0}".format(kv) | length }}',
                {"kv": KeysView(MappingProxyType({0: "a" * 300_000}))},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_keys_nul_100x5000",
                '{{ "{0}".format(d.keys()) | length }}',
                {"d": {f"{'\x00' * 5000}{i}": 1 for i in range(100)}},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_values_nul_100x5000",
                '{{ "{0}".format(d.values()) | length }}',
                {"d": {i: "\x00" * 5000 for i in range(100)}},
                "Formatted output exceeds maximum allowed length",
            ),
            # --- Recovery Pass 4: Markup HTML escape expansion on !r/!a/%r/%a ---
            (
                "markup_fmt_repr_apos_260k",
                "{{ tpl.format(val) | length }}",
                {"tpl": Markup("{0!r}"), "val": "'" * 260_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_pct_repr_apos_260k",
                "{{ (tpl % val) | length }}",
                {"tpl": Markup("%r"), "val": "'" * 260_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_filter_repr_apos_260k",
                "{{ (tpl | format(val)) | length }}",
                {"tpl": Markup("%r"), "val": "'" * 260_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_fmt_list_apos_250k",
                "{{ tpl.format([val]) | length }}",
                {"tpl": Markup("{0}"), "val": "'" * 250_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_pct_ascii_u10ffff_100k",
                "{{ (tpl % val) | length }}",
                {"tpl": Markup("%a"), "val": "\U0010ffff" * 100_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_pct_repr_lt_260k",
                "{{ (tpl % val) | length }}",
                {"tpl": Markup("%r"), "val": "<" * 260_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_fmt_bytes_apos_260k",
                "{{ tpl.format(val) | length }}",
                {"tpl": Markup("{0}"), "val": b"'" * 260_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "markup_pct_bytes_apos_260k",
                "{{ (tpl % val) | length }}",
                {"tpl": Markup("%r"), "val": b"'" * 260_000},
                "Formatted output exceeds maximum allowed length",
            ),
            # --- Recovery Pass 4: Slotted objects, slice, generic Collection ---
            (
                "slotted_obj_tuple_slots",
                '{{ "{0}".format(s) | length }}',
                {"s": _SlottedBox(["a" * 10_000] * 100)},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "slotted_obj_single_str_slot",
                '{{ "{0}".format(s) | length }}',
                {"s": _SingleSlotBox("a" * 300_000)},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "slice_obj_huge_bounds",
                '{{ "{0}".format(sl) | length }}',
                {"sl": slice("a" * 200_000, "b" * 200_000, "c" * 200_000)},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "array_collection_huge",
                '{{ "{0}".format(arr) | length }}',
                {"arr": array.array("B", [1] * 500_000)},
                "Formatted output exceeds maximum allowed length",
            ),
            # --- Recovery Pass 5: O(depth) lazy iterator frames & BaseException ---
            (
                "empty_ctx_list_340k",
                "{% set c = [1] * 10000 %}{% set ns = namespace(x=[]) %}"
                "{% for i in range(34) %}{% set ns.x = ns.x + c %}{% endfor %}"
                '{{ "{0}".format(ns.x) | length }}',
                {},
                "Sequence concatenation exceeds maximum allowed size",
            ),
            (
                "empty_ctx_list_extend_340k",
                "{% set c = [1] * 10000 %}{% set x = [] %}"
                "{% for i in range(34) %}{% set _ = x.extend(c) %}{% endfor %}"
                '{{ "{0}".format(x) | length }}',
                {},
                "List length exceeds maximum allowed size",
            ),
            (
                "array_B_349k",
                '{{ "{0}".format(arr) | length }}',
                {"arr": array.array("B", [1] * 349_000)},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "dict_170k_ints",
                '{{ "{0}".format(d) | length }}',
                {"d": {i: i for i in range(170_000)}},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "list_300k_ones",
                '{{ "{0}".format(x) | length }}',
                {"x": [1] * 300_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "array_i_300k",
                '{{ "{0}".format(arr) | length }}',
                {"arr": array.array("i", [1] * 300_000)},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "tuple_300k_ones",
                '{{ "{0}".format(x) | length }}',
                {"x": (1,) * 300_000},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "base_exception_in_list_2m",
                '{{ "{0}".format(x) | length }}',
                {"x": [ValueError("a" * 2_000_000)]},
                "Formatted output exceeds maximum allowed length",
            ),
            (
                "base_exception_repr_2m",
                '{{ "{0!r}".format(x) | length }}',
                {"x": ValueError("a" * 2_000_000)},
                "Formatted output exceeds maximum allowed length",
            ),
        ],
    )
    def test_format_pre_allocation_guards_tracemalloc(
        self, case_id, tpl, ctx, expected_snippet
    ):
        from src.lib.expressions import evaluate_expression

        peak_limit = 2 * 1024 * 1024
        tracemalloc.start()
        try:
            with pytest.raises(AppError) as exc_info:
                evaluate_expression(tpl, ctx)
        finally:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

        assert exc_info.value.code == "EXPRESSION_ERROR", case_id
        assert "Unsafe expression blocked" in exc_info.value.message, case_id
        assert expected_snippet in exc_info.value.message, case_id
        assert peak < peak_limit, (
            f"{case_id} allocated peak {peak} bytes (>= {peak_limit})"
        )

    def test_markup_near_boundary_ascii_stays_under_2mib(self):
        from src.lib.expressions import evaluate_expression

        peak_limit = 2 * 1024 * 1024
        ctx = {"tpl": Markup("%a"), "val": "\U0010ffff" * 80_000}
        tracemalloc.start()
        try:
            res = evaluate_expression("{{ (tpl % val) | length }}", ctx)
        finally:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

        assert res == "800010"
        assert peak < peak_limit, f"peak {peak} bytes (>= {peak_limit})"

    def test_large_allowed_containers_lazy_iterator_peak(self):
        from src.lib.expressions import (
            MAX_RENDERED_LENGTH,
            _check_bounded_value,
            evaluate_expression,
        )

        # _check_bounded_value stays O(depth) (< 64 KiB) for 200k-element array
        arr200 = array.array("i", [1] * 200_000)
        tracemalloc.start()
        try:
            _check_bounded_value(arr200, MAX_RENDERED_LENGTH)
        finally:
            _, check_peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        assert check_peak < 64 * 1024, (
            f"_check_bounded_value peaked at {check_peak} bytes"
        )

        # array_i_200k remains allowed; CPython array_repr itself allocates
        # ~3.03 MiB via array_tolist(), far below the prior ~13.5 MiB stack peak.
        tracemalloc.start()
        try:
            arr_res = evaluate_expression(
                '{{ "{0}".format(arr) | length }}', {"arr": arr200}
            )
        finally:
            _, arr_peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        assert arr_res == "600012"
        assert arr_peak < 4 * 1024 * 1024, (
            f"array_i_200k peaked at {arr_peak} bytes"
        )

        # list_200k_ones remains allowed and stays well under 2 MiB end-to-end.
        list200 = [1] * 200_000
        tracemalloc.start()
        try:
            list_res = evaluate_expression(
                '{{ "{0}".format(x) | length }}', {"x": list200}
            )
        finally:
            _, list_peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        assert list_res == "600000"
        assert list_peak < 2 * 1024 * 1024, (
            f"list_200k_ones peaked at {list_peak} bytes"
        )

    def test_oversized_rendered_output_rejected(self):
        from src.lib.expressions import evaluate_expression

        big = "x" * 600_000
        with pytest.raises(AppError) as exc_info:
            evaluate_expression("{{ a }}{{ b }}", {"a": big, "b": big})
        assert exc_info.value.code == "EXPRESSION_ERROR"
        assert "Rendered expression size" in exc_info.value.message


class TestHttpErrorSecretScrubbing:
    """Verify HTTP step transport errors never leak URL query parameters."""

    async def test_timeout_error_strips_query_token(self):
        from src.steps.http import HttpExecutor

        executor = HttpExecutor()
        secret_url = "https://api.example.com/hook?api_key=super_secret_token_999"

        async def _fake_resolve(hostname: str) -> list[str]:
            return ["93.184.216.34"]

        with (
            patch("src.lib.ssrf.resolve_host_ips", side_effect=_fake_resolve),
            respx.mock,
        ):
            respx.get(secret_url).mock(
                side_effect=httpx.ReadTimeout(f"Timed out reading {secret_url}")
            )
            with pytest.raises(AppError) as exc_info:
                await executor.execute({"url": secret_url, "timeout_seconds": 1}, {})

        assert exc_info.value.code == "HTTP_STEP_TIMEOUT"
        assert "super_secret_token_999" not in exc_info.value.message
        assert "https://api.example.com/hook" in exc_info.value.message

    async def test_connect_error_strips_query_token(self):
        from src.steps.http import HttpExecutor

        executor = HttpExecutor()
        secret_url = "https://api.example.com/hook?token=secret_value_abc"

        async def _fake_resolve(hostname: str) -> list[str]:
            return ["93.184.216.34"]

        with (
            patch("src.lib.ssrf.resolve_host_ips", side_effect=_fake_resolve),
            respx.mock,
        ):
            respx.get(secret_url).mock(
                side_effect=httpx.ConnectError(f"Failed connecting to {secret_url}")
            )
            with pytest.raises(AppError) as exc_info:
                await executor.execute({"url": secret_url}, {})

        assert exc_info.value.code == "HTTP_STEP_ERROR"
        assert "secret_value_abc" not in exc_info.value.message

    async def test_nan_timeout_rejected(self):
        from src.steps.http import HttpExecutor

        executor = HttpExecutor()
        with pytest.raises(AppError) as exc_info:
            await executor.execute(
                {"url": "https://api.example.com/x", "timeout_seconds": float("nan")},
                {},
            )
        assert exc_info.value.code == "STEP_CONFIG_ERROR"

    @pytest.mark.parametrize(
        ("raw_url", "expected"),
        [
            (
                "https://user:p@ss@api.example.com/hook?token=xyz",
                "https://api.example.com/hook",
            ),
            (
                "https://user:p@ss@api.example.com:8443/hook?token=xyz",
                "https://api.example.com:8443/hook",
            ),
            (
                "https://:onlypass@api.example.com/hook",
                "https://api.example.com/hook",
            ),
            (
                "http://user:pass@[::1]:8080/hook?k=1",
                "http://[::1]:8080/hook",
            ),
        ],
    )
    def test_strip_url_query_removes_userinfo_and_preserves_ipv6(
        self, raw_url, expected
    ):
        from src.steps.http import _strip_url_query

        assert _strip_url_query(raw_url) == expected

    async def test_connect_error_strips_userinfo_and_query(self):
        from src.steps.http import HttpExecutor

        executor = HttpExecutor()
        secret_url = "https://user:p@ss@api.example.com/hook?token=xyz"

        with (
            patch(
                "src.steps.http.validate_outbound_url",
                new_callable=AsyncMock,
                return_value=secret_url,
            ),
            respx.mock,
        ):
            respx.get(secret_url).mock(
                side_effect=httpx.ConnectError(f"Failed connecting to {secret_url}")
            )
            with pytest.raises(AppError) as exc_info:
                await executor.execute({"url": secret_url}, {})

        assert exc_info.value.code == "HTTP_STEP_ERROR"
        assert "p@ss" not in exc_info.value.message
        assert "user:" not in exc_info.value.message
        assert "token=xyz" not in exc_info.value.message
        assert "https://api.example.com/hook" in exc_info.value.message


class TestSubWorkflowHardening:
    """Verify sub-workflow strips internal keys and caps total invocations."""

    async def test_strips_internal_underscore_keys_from_child_context(self):
        from src.steps.sub_workflow import SubWorkflowExecutor

        executor = SubWorkflowExecutor()
        workflow_id = uuid.uuid4()
        tenant_id = uuid.uuid4()

        mock_wf = MagicMock()
        mock_wf.id = workflow_id
        mock_wf.tenant_id = tenant_id
        mock_wf.is_active = True

        mock_session = AsyncMock()
        mock_res = MagicMock()
        mock_res.scalar_one_or_none.return_value = mock_wf
        mock_session.execute.return_value = mock_res

        mock_exec = MagicMock()
        mock_exec.status = "completed"
        mock_exec.context = {
            "steps": {"s1": {"output": {"ok": True}}},
            "trigger": {"data": {}},
            "_depth": 1,
            "_tenant_id": str(tenant_id),
        }

        context = {
            "_depth": 0,
            "_tenant_id": str(tenant_id),
            "_session": mock_session,
            "_sub_workflow_calls": [0],
            "steps": {},
            "trigger": {},
        }

        with patch(
            "src.engine.orchestrator.start_execution",
            new_callable=AsyncMock,
            return_value=mock_exec,
        ):
            result = await executor.execute(
                {"workflow_id": str(workflow_id)},
                context,
            )

        assert "_depth" not in result["context"]
        assert "_tenant_id" not in result["context"]
        assert result["context"]["steps"]["s1"]["output"]["ok"] is True

    async def test_total_sub_workflow_calls_cap_enforced(self):
        from src.config import settings
        from src.steps.sub_workflow import SubWorkflowExecutor

        executor = SubWorkflowExecutor()
        context = {
            "_depth": 0,
            "_tenant_id": str(uuid.uuid4()),
            "_session": AsyncMock(),
            "_sub_workflow_calls": [settings.max_sub_workflow_calls],
        }

        with pytest.raises(AppError) as exc_info:
            await executor.execute({"workflow_id": str(uuid.uuid4())}, context)
        assert exc_info.value.code == "MAX_SUB_WORKFLOW_CALLS_EXCEEDED"


class TestWebhookReplayAndTimestampHMAC:
    """Verify optional timestamped HMAC protection and webhook replay overrides."""

    def test_valid_timestamped_hmac_accepted(self):
        from src.triggers.webhook import validate_hmac_signature

        secret = "top_secret"
        body = b'{"event":"invoice.paid"}'
        ts = str(int(time.time()))
        sig = (
            "sha256="
            + hmac.new(
                secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
            ).hexdigest()
        )
        validate_hmac_signature(secret, body, sig, timestamp_header=ts)

    def test_stale_timestamp_rejected(self):
        from src.triggers.webhook import validate_hmac_signature

        secret = "top_secret"
        body = b'{"event":"invoice.paid"}'
        stale_ts = str(int(time.time()) - 900)
        sig = (
            "sha256="
            + hmac.new(
                secret.encode(), f"{stale_ts}.".encode() + body, hashlib.sha256
            ).hexdigest()
        )
        with pytest.raises(AppError) as exc_info:
            validate_hmac_signature(secret, body, sig, timestamp_header=stale_ts)
        assert exc_info.value.code == "INVALID_SIGNATURE"
        assert exc_info.value.status_code == 401

    def test_missing_timestamp_rejected_when_required(self):
        from src.triggers.webhook import validate_hmac_signature

        secret = "top_secret"
        body = b"{}"
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        with pytest.raises(AppError) as exc_info:
            validate_hmac_signature(secret, body, sig, require_timestamp=True)
        assert exc_info.value.code == "INVALID_SIGNATURE"

    @pytest.mark.parametrize(
        "bad_ts",
        [
            f"+{int(time.time())}",
            f"{int(time.time()) // 1000}_{int(time.time()) % 1000:03d}",
            "-100",
            "",
        ],
    )
    def test_non_strict_timestamp_format_rejected(self, bad_ts):
        from src.triggers.webhook import validate_hmac_signature

        secret = "top_secret"
        body = b"{}"
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        with pytest.raises(AppError) as exc_info:
            validate_hmac_signature(secret, body, sig, timestamp_header=bad_ts)
        assert exc_info.value.code == "INVALID_SIGNATURE"
        assert exc_info.value.status_code == 401

    async def test_replay_override_merges_into_webhook_payload(self):
        from src.replay.service import replay_execution

        orig_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        wf_id = uuid.uuid4()

        mock_exec = MagicMock()
        mock_exec.id = orig_id
        mock_exec.tenant_id = tenant_id
        mock_exec.workflow_id = wf_id
        mock_exec.trigger_data = {
            "payload": {"event": "push", "branch": "main"},
            "headers": {"content-type": "application/json"},
        }

        mock_wf = MagicMock()
        mock_wf.id = wf_id
        mock_wf.is_active = True

        mock_session = AsyncMock()
        res_ex = MagicMock()
        res_ex.scalar_one_or_none.return_value = mock_exec
        res_wf = MagicMock()
        res_wf.scalar_one_or_none.return_value = mock_wf
        mock_session.execute.side_effect = [res_ex, res_wf]

        with patch(
            "src.replay.service.start_execution",
            new_callable=AsyncMock,
            return_value=MagicMock(id=uuid.uuid4()),
        ) as mock_start:
            await replay_execution(
                session=mock_session,
                execution_id=orig_id,
                tenant_id=tenant_id,
                override_data={"branch": "release", "retry": True},
            )

        trigger = mock_start.call_args.kwargs["trigger_data"]
        assert trigger["payload"]["event"] == "push"
        assert trigger["payload"]["branch"] == "release"
        assert trigger["payload"]["retry"] is True
        assert "data" not in trigger


class TestGlobalBodySizeLimitAndAuth:
    """Verify global payload size limit, Bearer auth, and API key rotation."""

    async def test_oversized_body_on_workflows_route_returns_413(self, patched_app):
        oversized = b"x" * (1_048_576 + 10)
        async with AsyncClient(
            transport=ASGITransport(app=patched_app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/workflows",
                content=oversized,
                headers={"Content-Type": "application/json"},
            )
        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    async def test_invalid_content_length_returns_400(self, patched_app):
        async with AsyncClient(
            transport=ASGITransport(app=patched_app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/workflows",
                content=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": "not-a-number",
                },
            )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_CONTENT_LENGTH"

    @pytest.mark.parametrize(
        "raw_headers",
        [
            [(b"content-length", b"10"), (b"content-length", b"9999")],
            [(b"content-length", b"10"), (b"content-length", b"abc")],
            [(b"content-length", b"1_0")],
            [(b"content-length", b"+10")],
            [(b"content-length", b"-1")],
            [(b"content-length", b"")],
        ],
    )
    async def test_duplicate_or_non_strict_content_length_returns_400(
        self, raw_headers
    ):
        import json

        from src.api.middleware.body_limit import BodySizeLimitMiddleware

        downstream_called = False

        async def _ok_app(scope, receive, send):
            nonlocal downstream_called
            downstream_called = True
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = BodySizeLimitMiddleware(_ok_app)
        sent: list[dict] = []

        async def _receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/workflows",
            "headers": raw_headers,
        }
        await middleware(scope, _receive, _send)

        assert not downstream_called
        start_msg = next(m for m in sent if m["type"] == "http.response.start")
        body_msg = next(m for m in sent if m["type"] == "http.response.body")
        assert start_msg["status"] == 400
        payload = json.loads(body_msg["body"].decode("utf-8"))
        assert payload["error"]["code"] == "INVALID_CONTENT_LENGTH"

    async def test_bearer_auth_and_key_rotation(
        self, patched_app, test_session_factory
    ):
        from src.tenants.service import register_tenant

        async with test_session_factory() as session:
            reg = await register_tenant(name="Rotation Tenant", session=session)
            await session.commit()

        try:
            async with AsyncClient(
                transport=ASGITransport(app=patched_app), base_url="http://test"
            ) as client:
                # Bearer auth works alongside X-API-Key
                me_bearer = await client.get(
                    "/api/tenants/me",
                    headers={"Authorization": f"Bearer {reg.api_key}"},
                )
                assert me_bearer.status_code == 200
                assert me_bearer.json()["id"] == str(reg.id)

                # Rotate key via authenticated endpoint
                rot_resp = await client.post(
                    "/api/tenants/me/rotate-key",
                    headers={"X-API-Key": reg.api_key},
                )
                assert rot_resp.status_code == 200
                new_key = rot_resp.json()["api_key"]
                assert new_key.startswith("wae_live_")
                assert new_key != reg.api_key

                # Old key is immediately rejected
                old_resp = await client.get(
                    "/api/tenants/me",
                    headers={"X-API-Key": reg.api_key},
                )
                assert old_resp.status_code == 401

                # New key works with both X-API-Key and Bearer
                new_x = await client.get(
                    "/api/tenants/me",
                    headers={"X-API-Key": new_key},
                )
                assert new_x.status_code == 200
                new_bearer = await client.get(
                    "/api/tenants/me",
                    headers={"Authorization": f"Bearer {new_key}"},
                )
                assert new_bearer.status_code == 200
        finally:
            async with test_session_factory() as session:
                await session.execute(delete(Tenant).where(Tenant.id == reg.id))
                await session.commit()


class TestDynamicCronWiringAndLock:
    """Verify cron_expression validation, dynamic CRUD hooks, and Redis lock."""

    async def test_invalid_cron_expression_rejected_on_create(
        self, patched_app, test_session_factory
    ):
        from src.tenants.service import register_tenant

        async with test_session_factory() as session:
            reg = await register_tenant(name="Cron Validation Tenant", session=session)
            await session.commit()

        try:
            async with AsyncClient(
                transport=ASGITransport(app=patched_app), base_url="http://test"
            ) as client:
                resp = await client.post(
                    "/api/workflows",
                    json={
                        "name": "Bad Cron",
                        "trigger_type": "cron",
                        "trigger_config": {"cron_expression": "not-a-cron"},
                        "steps": [
                            {
                                "id": "s1",
                                "type": "transform",
                                "config": {"expression": "ok"},
                            }
                        ],
                    },
                    headers={"X-API-Key": reg.api_key},
                )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "INVALID_CRON_EXPRESSION"
        finally:
            async with test_session_factory() as session:
                await session.execute(delete(Tenant).where(Tenant.id == reg.id))
                await session.commit()

    async def test_crud_calls_add_and_remove_cron_job(
        self, patched_app, test_session_factory
    ):
        from src.tenants.service import register_tenant

        async with test_session_factory() as session:
            reg = await register_tenant(name="Cron Hooks Tenant", session=session)
            await session.commit()

        try:
            with (
                patch(
                    "src.api.workflows.add_cron_job", new_callable=AsyncMock
                ) as mock_add,
                patch(
                    "src.api.workflows.remove_cron_job", new_callable=AsyncMock
                ) as mock_remove,
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=patched_app), base_url="http://test"
                ) as client:
                    create_resp = await client.post(
                        "/api/workflows",
                        json={
                            "name": "Dynamic Cron",
                            "trigger_type": "cron",
                            "trigger_config": {"cron_expression": "*/10 * * * *"},
                            "steps": [
                                {
                                    "id": "s1",
                                    "type": "transform",
                                    "config": {"expression": "ok"},
                                }
                            ],
                        },
                        headers={"X-API-Key": reg.api_key},
                    )
                    assert create_resp.status_code == 201
                    wf_id = create_resp.json()["id"]
                    mock_add.assert_awaited_once()

                    # Deactivating removes cron job
                    upd_resp = await client.put(
                        f"/api/workflows/{wf_id}",
                        json={"is_active": False},
                        headers={"X-API-Key": reg.api_key},
                    )
                    assert upd_resp.status_code == 200
                    mock_remove.assert_awaited_with(wf_id)

                    # Re-activating with empty trigger_config removes stale cron job
                    mock_add.reset_mock()
                    mock_remove.reset_mock()
                    upd_empty_resp = await client.put(
                        f"/api/workflows/{wf_id}",
                        json={"is_active": True, "trigger_config": {}},
                        headers={"X-API-Key": reg.api_key},
                    )
                    assert upd_empty_resp.status_code == 200
                    mock_add.assert_not_awaited()
                    mock_remove.assert_awaited_once_with(wf_id)

                    # Deleting removes cron job
                    del_resp = await client.delete(
                        f"/api/workflows/{wf_id}",
                        headers={"X-API-Key": reg.api_key},
                    )
                    assert del_resp.status_code == 200
                    assert mock_remove.await_count == 2
        finally:
            async with test_session_factory() as session:
                await session.execute(delete(Tenant).where(Tenant.id == reg.id))
                await session.commit()

    async def test_cron_lock_skips_overlapping_execution(self, redis_client):
        from src.triggers.cron import _execute_cron_workflow

        wf_id = str(uuid.uuid4())
        tenant_id = str(uuid.uuid4())
        await redis_client.set(f"cron:lock:{wf_id}", "other-replica", ex=30)

        with (
            patch("src.db.redis.get_redis", return_value=redis_client),
            patch(
                "src.engine.orchestrator.start_execution", new_callable=AsyncMock
            ) as mock_start,
        ):
            await _execute_cron_workflow(wf_id, tenant_id)

        mock_start.assert_not_awaited()

    async def test_sync_cron_lock_extends_ttl_for_600s_workflow_and_renews_by_token(
        self, redis_client
    ):
        from src.db.models import Workflow
        from src.triggers.cron import _execute_cron_workflow, _renew_cron_lock

        wf_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        long_wf = Workflow(
            id=wf_id,
            tenant_id=tenant_id,
            name="Long Refresh LOTL",
            trigger_type="cron",
            trigger_config={"cron_expression": "0 * * * *"},
            steps=[
                {
                    "id": "refresh",
                    "type": "http",
                    "config": {
                        "url": "https://api.example.com/refresh-lotl",
                        "timeout_seconds": 600,
                    },
                }
            ],
            is_active=True,
        )

        observed_ttl: list[int] = []

        async def _capture_ttl(*args, **kwargs):
            ttl = await redis_client.ttl(f"cron:lock:{wf_id}")
            observed_ttl.append(ttl)
            return MagicMock()

        mock_session = AsyncMock()
        mock_res = MagicMock()
        mock_res.scalar_one_or_none.return_value = long_wf
        mock_session.execute.return_value = mock_res
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_session
        mock_cm.__aexit__.return_value = False

        with (
            patch("src.db.redis.get_redis", return_value=redis_client),
            patch(
                "src.db.postgres.async_session_factory",
                return_value=mock_cm,
            ),
            patch(
                "src.engine.orchestrator.start_execution",
                side_effect=_capture_ttl,
            ),
            patch("src.triggers.cron.settings.async_execution_enabled", False),
        ):
            await _execute_cron_workflow(str(wf_id), str(tenant_id))

        assert observed_ttl and observed_ttl[0] >= 630
        # Lock must be released after sync execution finishes
        assert await redis_client.get(f"cron:lock:{wf_id}") is None

        # Verify Lua token-checked renewal rejects wrong tokens and extends right token
        test_key = f"cron:lock:{uuid.uuid4()}"
        await redis_client.set(test_key, "good-token", ex=20)
        with patch("src.db.redis.get_redis", return_value=redis_client):
            assert await _renew_cron_lock(test_key, "wrong-token", 700) is False
            assert await redis_client.ttl(test_key) <= 20
            assert await _renew_cron_lock(test_key, "good-token", 700) is True
            assert await redis_client.ttl(test_key) > 650

    async def test_async_cron_uses_tick_bucket_retains_on_success_releases_on_error(
        self, redis_client
    ):
        from src.triggers.cron import _execute_cron_workflow

        wf_id = str(uuid.uuid4())
        tenant_id = str(uuid.uuid4())
        fixed_now = 1_800_000_060  # exact minute boundary
        expected_bucket_key = f"cron:lock:{wf_id}:{fixed_now // 60}"

        with (
            patch("src.db.redis.get_redis", return_value=redis_client),
            patch("src.triggers.cron.settings.async_execution_enabled", True),
            patch("src.triggers.cron.time.time", return_value=fixed_now),
            patch(
                "src.queue.tasks.dispatch_workflow", new_callable=AsyncMock
            ) as mock_dispatch,
        ):
            # First replica dispatches and retains tick-bucket lock
            await _execute_cron_workflow(wf_id, tenant_id)
            mock_dispatch.assert_awaited_once()
            assert await redis_client.get(expected_bucket_key) is not None
            ttl = await redis_client.ttl(expected_bucket_key)
            assert 0 < ttl <= 55

            # Second replica in same minute bucket is deduplicated
            await _execute_cron_workflow(wf_id, tenant_id)
            mock_dispatch.assert_awaited_once()

        # When dispatch_workflow raises before enqueueing, lock must be released
        wf_fail_id = str(uuid.uuid4())
        fail_bucket_key = f"cron:lock:{wf_fail_id}:{fixed_now // 60}"
        with (
            patch("src.db.redis.get_redis", return_value=redis_client),
            patch("src.triggers.cron.settings.async_execution_enabled", True),
            patch("src.triggers.cron.time.time", return_value=fixed_now),
            patch(
                "src.queue.tasks.dispatch_workflow",
                new_callable=AsyncMock,
                side_effect=RuntimeError("redis enqueue failed"),
            ),
        ):
            await _execute_cron_workflow(wf_fail_id, tenant_id)

        assert await redis_client.get(fail_bucket_key) is None
