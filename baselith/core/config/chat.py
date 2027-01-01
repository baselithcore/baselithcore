"""Chat configuration (``CHAT_``).

RAG retrieval sizes, reranking and response caching for the chat engine.
Moved out of ``baselith.core.config.services`` (module size cap), which re-exports it.
"""

import logging
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict

from baselith.core.config._aliased import AliasedSettings
from baselith.core.config.overrides import overridable

logger = logging.getLogger(__name__)


class ChatConfig(AliasedSettings):
    """
    Configuration for the Chat orchestration engine.

    Defines the logic for RAG (Retrieval-Augmented Generation),
    reranking, and response caching.
    """

    model_config = SettingsConfigDict(
        env_prefix="CHAT_",
        case_sensitive=False,
        extra="ignore",
    )

    long_term_memory_enabled: bool = Field(
        default=False,
        description=(
            "Give the chat Orchestrator an AgentMemory so runs recall past "
            "interactions and write new ones back. Off by default: it adds an "
            "embedding + store round-trip per request. Distinct from "
            "CHAT_MEMORY_ENABLED, which governs per-conversation history."
        ),
    )
    streaming_enabled: bool = Field(
        default=True, description="Enable streaming responses"
    )

    # Kept so a deployment that still sets CHAT_INITIAL_SEARCH_K keeps loading;
    # the default retrieval handler asks the store for ``final_top_k`` chunks.
    initial_search_k: int = Field(
        default=20,
        description="Deprecated, no effect: nothing reads it; the default retrieval handler asks the store for CHAT_FINAL_TOP_K chunks and the vector store widens its own candidate pool when re-ranking",
    )

    # Final number of best-match documents to feed into the LLM context.
    final_top_k: int = Field(
        default=5, description="Final number of documents after reranking"
    )

    # Limit on history turns sent to the LLM (to manage context window).
    max_history_length: int = Field(
        default=10,
        description="Deprecated, no effect: nothing reads it; conversation history is sized by CHAT_MEMORY_MAX_TURNS",
    )

    speculative_retrieval: bool = Field(
        default=False,
        description=(
            "Start the default intent's query embedding and vector search while "
            "the intent is still being classified, and use the result when the "
            "intent resolves to retrieval; otherwise the search is cancelled. "
            "Cuts time to first token by the classifier's latency; costs one "
            "wasted search per turn that is not a retrieval turn."
        ),
    )

    history_trim_step: int = Field(
        default=1,
        ge=1,
        description=(
            "Turns of conversation history dropped at once when the window "
            "(CHAT_MEMORY_MAX_TURNS) overflows. 1 slides it one turn per "
            "request; a larger value keeps the start of the history fixed "
            "between drops so a provider's prompt cache can read it back."
        ),
    )

    history_max_message_chars: int = Field(
        default=12_000,
        ge=0,
        description=(
            "Longest question or answer replayed from the conversation history, "
            "in characters; the middle of a longer one is left out of the "
            "prompt (the stored turn stays whole). 0 replays them whole."
        ),
    )

    # If enabled, uses a secondary model to re-score documents for better precision.
    enable_reranking: bool = Field(
        default=True, description="Enable document reranking"
    )

    reranker_model: str = Field(
        default="cross-encoder/ms-marco-MiniLM-L-6-v2",
        description=(
            "Reranker model name. Left unset while a rerank server is "
            "configured (BASELITH_RERANK_URL, remote backend), it resolves to "
            "the served model (BASELITH_RERANK_MODEL)"
        ),
    )

    min_relevance_score: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description=(
            "Relevance floor of the default retrieval handler: retrieved "
            "chunks scoring below it are dropped before the prompt is built, "
            "and when none is left the answer is the fixed 'no relevant "
            "documents' message with no model call. 0.0 turns it off. The "
            "score compared is the one the vector store returns: the "
            "re-ranker's when CHAT_ENABLE_RERANKING is on and the model "
            "answered, the vector similarity otherwise, so the value is "
            "specific to your re-ranker and embedding model (measure it with "
            "scripts/run_retrieval_evals.py --embedder real). Set "
            "CHAT_QUERY_CONDENSATION too: a floor applied to a bare follow-up "
            "question ('and the second one?') drops everything."
        ),
    )

    query_condensation: Literal["off", "concat", "llm"] = Field(
        default="off",
        description=(
            "How the default retrieval handler builds the search text of a "
            "follow-up question. 'off' searches with the question as typed. "
            "'concat' appends the previous user question (never an answer) to "
            "a short question (CHAT_QUERY_CONDENSATION_MAX_WORDS) when the "
            "conversation has history. 'llm' asks a model to rewrite the "
            "question into a standalone search query: one extra, small call "
            "per follow-up turn (CHAT_QUERY_CONDENSATION_MODEL, "
            "CHAT_QUERY_CONDENSATION_TIMEOUT_SECONDS), and on any failure the "
            "question is searched as typed. The prompt keeps the user's own words."
        ),
    )

    query_condensation_max_words: int = Field(
        default=12,
        ge=1,
        description=(
            "Questions longer than this many whitespace-separated words are "
            "treated as standalone and searched as typed "
            "(CHAT_QUERY_CONDENSATION=concat or llm)"
        ),
    )

    query_condensation_model: str = Field(
        default="",
        description=(
            "Model for the query rewrite call (CHAT_QUERY_CONDENSATION=llm). "
            "Empty uses the deployment default, or the 'classification' tier "
            "when LLM_ROUTING_ENABLED; a per-plugin policy pin still decides "
            "the provider."
        ),
    )

    query_condensation_timeout_seconds: float = Field(
        default=5.0,
        gt=0.0,
        le=60.0,
        description=(
            "Seconds the query rewrite may take (CHAT_QUERY_CONDENSATION=llm) "
            "before the question is searched as typed. The rewrite sits on "
            "the critical path of every follow-up, so keep it short."
        ),
    )

    # Max documents to pass to the reranker engine.
    rerank_max_candidates: int = Field(
        default=50, description="Maximum number of candidates to rerank"
    )

    # == Exact Match Caching ==
    enable_response_cache: bool = Field(
        default=True,
        description="Deprecated, no effect: nothing reads it; the chat answer cache is CHAT_RESPONSE_CACHE_ENABLED",
    )

    # CHAT_RESPONSE_CACHE_TTL belongs to AppConfig.chat_response_cache_ttl; a
    # second field here bound the same variable with its own default.

    # External factory/plugin orchestration
    service_factory: str | None = Field(
        default=None,
        alias="CHAT_SERVICE_FACTORY",
        description="Import path to a custom chat service factory",
    )

    service_config_file: str | None = Field(
        default=None,
        alias="CHAT_SERVICE_CONFIG_FILE",
        description="Path to an external YAML/JSON chat config file",
    )

    @model_validator(mode="after")
    def _default_reranker_follows_the_server(self) -> "ChatConfig":
        """Use the served reranker when ``CHAT_RERANKER_MODEL`` was left unset.

        The reranker factories go remote only when the requested model equals
        ``BASELITH_RERANK_MODEL``. With the field at its default
        (``ms-marco-MiniLM``) and a server serving ``bge-reranker-v2-m3``,
        they skipped the configured server and loaded MiniLM in-process
        whenever sentence-transformers was installed. A value set explicitly,
        in the environment or in code, is always kept.
        """
        if "reranker_model" in self.model_fields_set:
            return self
        from baselith.core.config.inference import get_rerank_config

        rerank = get_rerank_config()
        if rerank.backend == "remote" and rerank.url:
            self.reranker_model = rerank.model
        return self


_chat_config: ChatConfig | None = None


@overridable(ChatConfig)
def get_chat_config() -> ChatConfig:
    """Retrieve or initialize the global ChatConfig singleton."""
    global _chat_config
    if _chat_config is None:
        _chat_config = ChatConfig()
        logger.info(
            f"Initialized ChatConfig with streaming={_chat_config.streaming_enabled}"
        )
    return _chat_config


__all__ = ["ChatConfig", "get_chat_config"]
