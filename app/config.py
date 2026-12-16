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
    # Knowledge-base embeddings: "local" (BAAI/bge-m3 on this machine, free) or "mistral" (API).
    # Changing it needs a re-ingestion (python -m app.rag.ingest): retrieval checks kb_meta.
    embedding_provider: str = "local"
    local_embed_model: str = "BAAI/bge-m3"
    # Agent model provider: "mistral" (mistral_model_main, mistral_model_fast on overload) or
    # "anthropic" (anthropic_agent_model; credentials: ANTHROPIC_API_KEY or `ant auth login`)
    agent_provider: str = "mistral"
    anthropic_agent_model: str = "claude-haiku-5-5"
    anthropic_api_key: str = ""  # read from .env; empty = the SDK's own resolution
    answer_temperature: float = 0.0  # docs skill generation; 0 = same answer for the same excerpts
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

    # Mock CRM (separate service, read-only HTTP API; the assistant never reads its database)
    env: str = "dev"  # "dev" registers POST /dev/token on the mock CRM
    crm_base_url: str = "http://localhost:8001"
    crm_chatbot_key: str = "dev-chatbot-key"  # X-Chatbot-Key shared by the assistant and the CRM
    crm_jwt_secret: str = "dev-only-jwt-secret-change-me-in-production-0123"  # signs the short-lived user tokens
    crm_token_minutes: int = 15
    crm_timeout_seconds: float = 5.0
    crm_database_url: str = (
        "postgresql+psycopg://venom:venom_pass@localhost:5432/venom_assistant"
    )

    # Hand-over to the back-office (P7): notification e-mail and workbench link
    smtp_host: str = "localhost"
    smtp_port: int = 1025  # Mailpit in docker-compose (web UI on :8025)
    mail_from: str = "assistant@venom.local"
    bo_mailbox: str = "backoffice@venom.local"
    public_base_url: str = "http://localhost:8000"
    outbox_poll_seconds: float = 5.0

    # Business thresholds (access 15 / 60 days) live in config/policy.yaml only.


@lru_cache
def get_settings() -> Settings:
    """Return a cached instance of application settings."""
    return Settings()
