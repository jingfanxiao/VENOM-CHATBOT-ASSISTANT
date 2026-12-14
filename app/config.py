"""Application configuration loaded from environment variables."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Centralized settings for the Venom AI Assistant."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Mistral API configuration
    mistral_api_key: str = ""
    mistral_model_fast: str = "mistral-small-latest"
    mistral_model_main: str = "mistral-medium-latest"
    mistral_embed_model: str = "mistral-embed"
    answer_temperature: float = 0.1  # docs skill generation; set 0 for reproducible evals
    # Answerability gate: below this calibrated rerank score the docs skill refuses without
    # calling the LLM (unanswerable and answerable cases overlap above it, see docs/03-eval-log.md)
    answer_min_rerank_score: float = 0.5
    # Evaluation judge: "mistral" (same as the Dify regression harness) or "claude"
    judge_provider: str = "mistral"
    judge_model: str = "mistral-large-latest"
    judge_votes: int = 3  # majority of N judgments per answer (judge noise)
    claude_judge_model: str = "claude-opus-5-5"
    claude_judge_effort: str = "medium"

    # Reranker configuration ("dashscope" | "local" | "none")
    reranker_provider: str = "local"
    reranker_model: str = "BAAI/bge-reranker-v2-m3"

    # Hosted reranker (Alibaba Cloud Model Studio / DashScope), same model as the Dify version
    dashscope_api_key: str = ""
    dashscope_rerank_model: str = "qwen3-rerank"
    dashscope_rerank_url: str = (
        "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    )

    # PostgreSQL + pgvector connection string
    database_url: str = (
        "postgresql+psycopg://venom:venom_pass@localhost:5432/venom_assistant"
    )

    # Langfuse observability configuration
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "http://localhost:3000"

    # Deterministic business rule thresholds
    access_threshold_warn_days: int = 15
    access_threshold_block_days: int = 60


@lru_cache
def get_settings() -> Settings:
    """Return a cached instance of application settings."""
    return Settings()
