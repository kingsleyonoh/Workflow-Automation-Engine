"""Tenant registration and API key validation service.

Handles tenant lifecycle: registration with bcrypt-hashed API keys,
key validation by prefix lookup + bcrypt verify, and tenant existence checks.
"""

import asyncio
import secrets
import uuid

import bcrypt
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models import Tenant
from src.db.tenant_scope import bind_tenant, directory_ids
from src.lib.logger import get_logger
from src.lib.utils import AppError
from src.tenants.models import TenantContext, TenantWithKey

logger = get_logger(__name__)

API_KEY_PREFIX_LABEL = "wae_live_"
API_KEY_HEX_LENGTH = 32
# Store wae_live_ (9 chars) + first 8 hex chars = 17 chars for unique lookup
API_KEY_LOOKUP_PREFIX_LENGTH = 17
MAX_KEY_GENERATION_ATTEMPTS = 3


def _generate_api_key() -> str:
    """Generate a new API key in format wae_live_<32 hex chars>.

    Returns:
        A new random API key string.
    """
    hex_part = secrets.token_hex(API_KEY_HEX_LENGTH // 2)
    return f"{API_KEY_PREFIX_LABEL}{hex_part}"


async def _hash_api_key(api_key: str) -> str:
    """Hash an API key off the event loop using bcrypt."""
    hashed = await asyncio.to_thread(
        bcrypt.hashpw,
        api_key.encode("utf-8"),
        bcrypt.gensalt(),
    )
    return hashed.decode("utf-8")


async def register_tenant(
    name: str,
    session: AsyncSession,
) -> TenantWithKey:
    """Register a new tenant with a bcrypt-hashed API key.

    Generates a random API key, hashes it with bcrypt, stores the tenant
    record (retrying on rare prefix collisions), and returns the full key
    (shown once).

    Args:
        name: Tenant display name.
        session: Async database session.

    Returns:
        TenantWithKey with the full API key for one-time display.
    """
    new_id = uuid.uuid4()
    await bind_tenant(session, new_id)
    for attempt in range(MAX_KEY_GENERATION_ATTEMPTS):
        api_key = _generate_api_key()
        api_key_hash = await _hash_api_key(api_key)
        api_key_prefix = api_key[:API_KEY_LOOKUP_PREFIX_LENGTH]

        tenant = Tenant(
            id=new_id,
            name=name,
            api_key_hash=api_key_hash,
            api_key_prefix=api_key_prefix,
        )
        try:
            async with session.begin_nested():
                session.add(tenant)
                await session.flush()
        except IntegrityError:
            if attempt + 1 >= MAX_KEY_GENERATION_ATTEMPTS:
                raise
            continue

        logger.info(
            "tenant_registered",
            tenant_id=str(tenant.id),
            tenant_name=name,
        )

        return TenantWithKey(
            id=tenant.id,
            name=tenant.name,
            api_key=api_key,
        )

    raise AppError(
        code="INTERNAL_ERROR",
        message="Unable to allocate unique API key.",
        status_code=500,
    )


async def rotate_tenant_api_key(
    tenant_id: uuid.UUID,
    session: AsyncSession,
) -> TenantWithKey:
    """Rotate an active tenant's API key atomically.

    Replaces the stored bcrypt hash and lookup prefix so the previous key
    is immediately invalidated and returns the new key once.

    Args:
        tenant_id: Authenticated tenant UUID.
        session: Async database session.

    Returns:
        TenantWithKey containing the newly issued one-time API key.

    Raises:
        AppError: NOT_FOUND (404) or TENANT_DISABLED (403).
    """
    stmt = select(Tenant).where(Tenant.id == tenant_id)
    result = await session.execute(stmt)
    tenant = result.scalar_one_or_none()

    if tenant is None:
        raise AppError(
            code="NOT_FOUND",
            message="Tenant not found.",
            status_code=404,
        )

    if not tenant.is_active:
        raise AppError(
            code="TENANT_DISABLED",
            message="Tenant account is disabled.",
            status_code=403,
        )

    for attempt in range(MAX_KEY_GENERATION_ATTEMPTS):
        new_api_key = _generate_api_key()
        new_hash = await _hash_api_key(new_api_key)
        new_prefix = new_api_key[:API_KEY_LOOKUP_PREFIX_LENGTH]

        try:
            async with session.begin_nested():
                tenant.api_key_hash = new_hash
                tenant.api_key_prefix = new_prefix
                session.add(tenant)
                await session.flush()
        except IntegrityError:
            if attempt + 1 >= MAX_KEY_GENERATION_ATTEMPTS:
                raise
            continue

        logger.info(
            "tenant_api_key_rotated",
            tenant_id=str(tenant.id),
        )

        return TenantWithKey(
            id=tenant.id,
            name=tenant.name,
            api_key=new_api_key,
        )

    raise AppError(
        code="INTERNAL_ERROR",
        message="Unable to rotate API key.",
        status_code=500,
    )


async def validate_api_key(
    api_key: str,
    session: AsyncSession,
) -> TenantContext:
    """Validate an API key and return the tenant context.

    Extracts the prefix (first 8 chars) for fast DB lookup, then
    verifies the full key against the stored bcrypt hash.

    Args:
        api_key: The full API key from the X-API-Key header.
        session: Async database session.

    Returns:
        TenantContext for the authenticated tenant.

    Raises:
        AppError: INVALID_API_KEY (401) or TENANT_DISABLED (403).
    """
    if len(api_key) < API_KEY_LOOKUP_PREFIX_LENGTH:
        raise AppError(
            code="INVALID_API_KEY",
            message="Invalid or missing API key.",
            status_code=401,
        )

    prefix = api_key[:API_KEY_LOOKUP_PREFIX_LENGTH]

    if settings.tenant_rls_enabled:
        tenant_id = await session.scalar(
            text("SELECT workflow_directory.by_prefix(:prefix)"), {"prefix": prefix}
        )
        if tenant_id is None:
            raise AppError(
                code="INVALID_API_KEY",
                message="Invalid or missing API key.",
                status_code=401,
            )
        await bind_tenant(session, tenant_id)
    stmt = select(Tenant).where(Tenant.api_key_prefix == prefix)
    result = await session.execute(stmt)
    tenant = result.scalar_one_or_none()

    if tenant is None:
        raise AppError(
            code="INVALID_API_KEY",
            message="Invalid or missing API key.",
            status_code=401,
        )

    if not await asyncio.to_thread(
        bcrypt.checkpw,
        api_key.encode("utf-8"),
        tenant.api_key_hash.encode("utf-8"),
    ):
        raise AppError(
            code="INVALID_API_KEY",
            message="Invalid or missing API key.",
            status_code=401,
        )

    if not tenant.is_active:
        raise AppError(
            code="TENANT_DISABLED",
            message="Tenant account is disabled.",
            status_code=403,
        )

    return TenantContext(
        id=tenant.id,
        name=tenant.name,
        is_active=tenant.is_active,
    )


async def check_tenants_exist(session: AsyncSession) -> bool:
    """Check if any tenants exist in the database.

    Args:
        session: Async database session.

    Returns:
        True if at least one tenant exists, False otherwise.
    """
    if settings.tenant_rls_enabled:
        return bool(await directory_ids(session))
    stmt = select(func.count()).select_from(Tenant)
    result = await session.execute(stmt)
    count = result.scalar_one()
    return count > 0
