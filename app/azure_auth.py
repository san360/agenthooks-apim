"""Entra ID tokens via DefaultAzureCredential (managed identity in Azure, az login locally)."""

from __future__ import annotations

import os
from functools import lru_cache

from azure.identity.aio import DefaultAzureCredential

COGNITIVE = "https://cognitiveservices.azure.com/.default"
ARM = "https://management.azure.com/.default"


@lru_cache(maxsize=1)
def credential() -> DefaultAzureCredential:
    client_id = os.getenv("AZURE_CLIENT_ID")
    return DefaultAzureCredential(managed_identity_client_id=client_id) if client_id else DefaultAzureCredential()


async def token(scope: str) -> str:
    return (await credential().get_token(scope)).token


async def cognitive_token() -> str:
    return await token(COGNITIVE)


async def arm_token() -> str:
    return await token(ARM)
