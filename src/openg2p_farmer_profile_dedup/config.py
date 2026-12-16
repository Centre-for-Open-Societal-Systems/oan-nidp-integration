from functools import lru_cache

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import __version__


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="farmer_dedup_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openapi_title: str = "OpenG2P Farmer Profile Dedup Service"
    openapi_description: str = "Standalone national ID deduplication service for farmer profile data"
    openapi_version: str = __version__

    db_driver: str = Field(default="postgresql+asyncpg")
    db_username: str = Field(default="")
    db_password: str = Field(default="")
    db_hostname: str = Field(default="")
    db_port: int = Field(default=5432)
    db_name: str = Field(default="")
    db_datasource: str | None = None

    service_db_driver: str = Field(default="postgresql+asyncpg")
    service_db_username: str = Field(default="")
    service_db_password: str = Field(default="")
    service_db_hostname: str = Field(default="")
    service_db_port: int = Field(default=5432)
    service_db_name: str = Field(default="")
    service_db_datasource: str | None = None
    service_db_auto_migrate: bool = True
    db_connect_timeout_seconds: float = Field(default=15.0, gt=0)
    db_pool_timeout_seconds: float = Field(default=30.0, gt=0)
    migration_lock_timeout_seconds: float = Field(default=10.0, ge=0.001)
    migration_statement_timeout_seconds: float = Field(default=120.0, ge=0.001)
    migration_timeout_seconds: float = Field(default=180.0, gt=0)

    nidp_get_data_by_id_url: str = "http://localhost:8000/getDataById"
    nidp_caller_id: str = "openg2p"
    nidp_api_version: str = "v1"
    nidp_timeout_seconds: float = 120.0
    mock_nidp_enabled: bool = False

    include_id_types: str = "UID,FAN,RID"
    response_id_field: str = "fan"
    response_id_type: str = "FAN"
    partner_unique_id_prefix: str = ""
    odoo_filestore_dir: str = Field(default="")
    rerun_invalid_records: bool = Field(default=True)
    # An ID that was already sent to NIDP is only sent again after this long.
    # retry_after_hours: valid/no-status results that still left the farmer
    # without a photo. invalid_retry_after_hours: IDs NIDP marked invalid
    # (only retried at all when rerun_invalid_records is true).
    retry_after_hours: float = Field(default=24.0, ge=0)
    invalid_retry_after_hours: float = Field(default=168.0, ge=0)
    # Pause between background runs while there is still a backlog (the last run
    # filled its whole batch). interval_seconds is used once the queue is drained.
    backlog_interval_seconds: float = Field(default=0.0, ge=0)
    required_update_fields: str = (
        "name,given_name,family_name,gender,birthdate,image_1920,"
        "first_name_amh,family_name_amh,gf_name_amh,gf_name_eng"
    )

    chunk_limit: int = 10
    # How many chunks are sent to NIDP at the same time. 1 = one after another.
    nidp_concurrency: int = Field(default=1, ge=1)
    fetch_limit: int = 1000
    interval_seconds: int = 300
    initial_delay_seconds: int = 5
    dry_run: bool = True
    background_enabled: bool = False
    lock_enabled: bool = True
    lock_id: int = 914202607

    approval_background_enabled: bool = False
    approval_interval_seconds: int = 300
    approval_initial_delay_seconds: int = 15
    approval_fetch_limit: int = 1000
    approval_dry_run: bool = True
    approval_lock_enabled: bool = True
    approval_lock_id: int = 914202608
    approval_valid_id_types: str = "UID,FIN,FAN,RID"
    approval_response_status: str = "PROCESSED"
    approval_state: str = "draft"
    approval_write_uid: int | None = None
    approval_require_fan: bool = False
    approval_require_valid_fan: bool = False
    approval_check_global_land_duplicates: bool = False

    # Gen 2 farmer registry (gen2/): retries the farmers the registry could not
    # verify on arrival. Pending farmers are written in this database directly
    # (so the account needs UPDATE on g2p_intake_form_farmers); approved farmers
    # get a change request through the registry's partner API.
    gen2_db_datasource: str = Field(default="", repr=False)
    gen2_register_id: str = "a1a4d25a-1cd4-4356-abac-985a0b3c6bcd"
    gen2_partner_api_url: str = ""
    gen2_write_path: str = "/partner/ingest_data"
    # The registry's data model for these messages (66_nidp_ingestion.sql); it accepts
    # them only from the partner id nidp-dedup-partner.
    gen2_data_model: str = "NIDP_FAYDA_UPDATE"
    # This service's partner id, and the RS256 key whose public half is
    # registered for that partner in Partner Management.
    gen2_partner_id: str = ""
    gen2_signing_key_id: str = ""
    gen2_signing_key_file: str = ""
    gen2_timeout_seconds: float = Field(default=30.0, gt=0)
    gen2_lock_id: int = 914202612
    # The same farmer and ID is retried at most this many times, this long apart.
    gen2_max_attempts: int = Field(default=5, ge=1)
    gen2_retry_wait_hours: float = Field(default=24.0, ge=0)
    # On: the service approves its own change requests, every stage, as the
    # registry's service-account approver (client credentials, staff API).
    gen2_auto_approve: bool = False
    gen2_staff_api_url: str = ""
    gen2_awe_token_url: str = ""
    gen2_awe_client_id: str = ""
    gen2_awe_client_secret: str = Field(default="", repr=False)
    gen2_approval_stages: int = Field(default=2, ge=1)
    gen2_approval_wait_seconds: float = Field(default=60.0, gt=0)
    # On: the app retries by itself every gen2_interval_seconds (gen2/worker.py),
    # as `python -m openg2p_farmer_profile_dedup.gen2 --write` does once.
    gen2_background_enabled: bool = False
    gen2_interval_seconds: int = Field(default=300, ge=60)
    gen2_initial_delay_seconds: int = Field(default=30, ge=0)
    gen2_batch_limit: int = Field(default=200, ge=1)

    log_level: str = "INFO"

    @field_validator("approval_write_uid", mode="before")
    @classmethod
    def empty_string_as_none(cls, value):
        if value == "":
            return None
        return value

    @computed_field
    @property
    def include_id_type_list(self) -> list[str]:
        return [
            value.strip()
            for value in self.include_id_types.split(",")
            if value.strip()
        ]

    @computed_field
    @property
    def required_update_field_list(self) -> list[str]:
        return [
            value.strip()
            for value in self.required_update_fields.split(",")
            if value.strip()
        ]

    @computed_field
    @property
    def approval_valid_id_type_list(self) -> list[str]:
        return [
            value.strip()
            for value in self.approval_valid_id_types.split(",")
            if value.strip()
        ]

    @computed_field
    @property
    def resolved_db_datasource(self) -> str:
        if self.db_datasource:
            return self.db_datasource
        return (
            f"{self.db_driver}://{self.db_username}:{self.db_password}"
            f"@{self.db_hostname}:{self.db_port}/{self.db_name}"
        )

    @computed_field
    @property
    def resolved_service_db_datasource(self) -> str:
        if self.service_db_datasource:
            return self.service_db_datasource
        if self.service_db_name:
            return (
                f"{self.service_db_driver}://{self.service_db_username}:{self.service_db_password}"
                f"@{self.service_db_hostname}:{self.service_db_port}/{self.service_db_name}"
            )
        return self.resolved_db_datasource


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
