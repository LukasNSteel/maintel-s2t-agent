from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    anthropic_api_key: str = Field(
        default="",
        alias="AnthropicApiKey",
        validation_alias=AliasChoices("ANTHROPIC_API_KEY", "AnthropicApiKey", "anthropic_api_key"),
    )
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""
    qdrant_collection: str = "s2t_sql_chunks"
    sql_root: Path = Path("../MaintelSynapseDB")
    cargowise_root: Path = Path("../CargoWise")
    cargowise_excel_path: Path = Path(
        "../CargoWise to Maintel AirAndOcean Business Vault - Source to Target.xlsx"
    )
    cargowise_database: str = "OdysseyMFILVE_UserRepository"
    kuzu_db_path: Path = Path("./data/lineage.kuzu")
    excel_output_path: Path = Path("./output/s2t_mapping.xlsx")
    embedding_model: str = "all-MiniLM-L6-v2"
    sonnet_model: str = "claude-sonnet-4-20250514"
    database_name: str = "MaintelSynapseDB"
    chunk_size: int = 1200
    chunk_overlap: int = 150


settings = Settings()
