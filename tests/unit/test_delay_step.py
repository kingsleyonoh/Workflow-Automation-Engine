"""Unit tests for the delay step executor.

Tests the DelayExecutor that pauses execution for a configured
number of seconds, with validation for max and min bounds.
"""

from unittest.mock import AsyncMock, patch

import pytest

from src.lib.utils import AppError


class TestDelayExecutorHappyPath:
    """Tests for successful delay step execution."""

    async def test_valid_delay_executes(self):
        """Delay step executes with a valid delay and returns output."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": 0.01}  # Very short for testing
        context = {"trigger": {"payload": {}}, "steps": {}}
        result = await executor.execute(config, context)

        assert result["delayed_seconds"] == 0.01

    async def test_delay_returns_correct_output_shape(self):
        """Delay step output has delayed_seconds key."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": 0.01}
        context = {"trigger": {"payload": {}}, "steps": {}}
        result = await executor.execute(config, context)

        assert "delayed_seconds" in result
        assert isinstance(result["delayed_seconds"], (int, float))

    async def test_integer_seconds_accepted(self):
        """Delay step accepts integer seconds and sleeps for the configured duration."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": 2}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with patch(
            "src.steps.delay.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep:
            result = await executor.execute(config, context)

        mock_sleep.assert_awaited_once_with(2)
        assert result == {"delayed_seconds": 2}


class TestDelayExecutorValidation:
    """Tests for delay step config validation."""

    async def test_missing_seconds_raises(self):
        """Delay step raises error when seconds is missing."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with pytest.raises(AppError) as exc_info:
            await executor.execute(config, context)
        assert exc_info.value.code == "STEP_CONFIG_ERROR"

    async def test_negative_seconds_raises(self):
        """Delay step raises error when seconds is negative."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": -5}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with pytest.raises(AppError) as exc_info:
            await executor.execute(config, context)
        assert exc_info.value.code == "STEP_CONFIG_ERROR"

    async def test_zero_seconds_raises(self):
        """Delay step raises error when seconds is zero."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": 0}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with pytest.raises(AppError) as exc_info:
            await executor.execute(config, context)
        assert exc_info.value.code == "STEP_CONFIG_ERROR"

    async def test_exceeds_max_delay_raises(self):
        """Delay step raises error when seconds exceeds 3600."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": 3601}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with pytest.raises(AppError) as exc_info:
            await executor.execute(config, context)
        assert exc_info.value.code == "STEP_CONFIG_ERROR"

    async def test_max_delay_accepted(self):
        """Delay step accepts exactly 3600 seconds and passes it to sleep."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": 3600}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with patch(
            "src.steps.delay.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep:
            result = await executor.execute(config, context)

        mock_sleep.assert_awaited_once_with(3600)
        assert result == {"delayed_seconds": 3600}

    @pytest.mark.parametrize("bad_seconds", [True, False, float("nan"), float("inf")])
    async def test_bool_and_non_finite_seconds_rejected(self, bad_seconds):
        """Delay step rejects booleans, NaN, and infinity."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": bad_seconds}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with pytest.raises(AppError) as exc_info:
            await executor.execute(config, context)
        assert exc_info.value.code == "STEP_CONFIG_ERROR"

    async def test_non_numeric_seconds_raises(self):
        """Delay step raises error when seconds is not a number."""
        from src.steps.delay import DelayExecutor

        executor = DelayExecutor()
        config = {"seconds": "five"}
        context = {"trigger": {"payload": {}}, "steps": {}}

        with pytest.raises(AppError) as exc_info:
            await executor.execute(config, context)
        assert exc_info.value.code == "STEP_CONFIG_ERROR"
