import re
from pydantic import BaseModel, Field, field_validator

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class StartTransferRequest(BaseModel):
    tenant: str = Field(min_length=1)
    filename: str = Field(min_length=1)
    size_bytes: int = Field(gt=0)
    sha256: str
    chunk_size: int = Field(gt=0)

    @field_validator("sha256")
    @classmethod
    def validate_sha256_hex(cls, value: str) -> str:
        if not _SHA256_RE.fullmatch(value):
            raise ValueError("sha256 must be a 64-char hex string")
        return value.lower()


class StartTransferResponse(BaseModel):
    transfer_id: str
    total_chunks: int


class TransferStatusResponse(BaseModel):
    transfer_id: str
    state: str
    size_bytes: int
    total_chunks: int
    received_chunks: str  # compact ranges, e.g. "0-41,43,45-60"


class CompleteResponse(BaseModel):
    file_id: str
    size_bytes: int
    sha256: str


class CreateLinkRequest(BaseModel):
    ttl_seconds: int = Field(gt=0)


class CreateLinkResponse(BaseModel):
    url: str
    expires_at: str


class UsageResponse(BaseModel):
    quota_bytes: int
    used_bytes: int
    reserved_bytes: int
