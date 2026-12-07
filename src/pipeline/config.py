from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Corpus(Settings):
    paths: list[Path] = Field(default_factory=lambda: [Path("corpus")])
    # Optional anchor document (file or folder) whose bibliography names the other sources.
    main_path: Path | None = None
    dataset_dir: Path | None = None
    requirements_file: Path | None = None


class Provider(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str = "local"
    model: str = "qwen2.5:14b"
    base_url: str = "http://localhost:11434/v1"
    context_window: PositiveInt = 32768
    max_output_tokens: PositiveInt = 4096
    supports_json_schema: bool = True
    supports_images: bool = False
    is_thinking_model: bool = False


class LocalProvider(Provider):
    protocol: Literal["openai", "ollama"] = "openai"


class AstraProvider(Provider):
    name: str = "astra"
    model: str = "gpt-6.2-astra"
    base_url: str = "https://api.openai.com/v1"
    monthly_token_budget: int = Field(default=0, ge=0)
    context_window: PositiveInt = 1050000
    max_output_tokens: PositiveInt = 128000


class Providers(Settings):
    local: LocalProvider = Field(default_factory=LocalProvider)
    astra: AstraProvider = Field(default_factory=AstraProvider)


class Background(Settings):
    enabled: bool = True
    completion_window: Literal["2h", "8h"] = "8h"
    threshold_min: PositiveInt = 30
    expected_duration_min: int = Field(default=0, ge=0)


class IngestConfig(Settings):
    # Preserve other stages' workload settings in the checkpoint for later use.
    model_config = ConfigDict(extra="allow")
    corpus: Corpus = Field(default_factory=Corpus)
    question: str = ""
    corpus_notice: str = ""
    output_dir: Path = Path(".rp")
    provider: Literal["local", "astra"] = "local"
    providers: Providers = Field(default_factory=Providers)
    profile: Literal["literature-review"] = "literature-review"
    run_mode: Literal["live", "dry-run"] = "live"
    routing: dict[str, list[Literal["local", "astra"]]] = Field(default_factory=dict)
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    orchestration: Literal["manual", "native"] = "manual"
    runner: Literal["docker", "api"] = "docker"
    docker_image: str = "python:3.12-slim"
    use_batch: bool = False
    background: Background = Field(default_factory=Background)
    local_retries: int = Field(default=2, ge=0, le=10)
    replication_n: PositiveInt = 5
    replication_n_local: PositiveInt = 8
    subagent_timeout_min: float = Field(default=45, gt=0, allow_inf_nan=False)
    max_subagents: PositiveInt = 12
    numeric_tolerance_rel: float = Field(default=0.05, ge=0, lt=1)
    hypothesis_hints: list[str] = Field(default_factory=list)
    context_budget_tokens: PositiveInt = 600000
    prompt_reserve_tokens: PositiveInt = 512
    counting: Literal["utf8_bytes", "o200k_base", "cl100k_base"] = "utf8_bytes"

    @property
    def shard_budget(self) -> int:
        capacity = self.providers.local if self.provider == "local" else self.providers.astra
        input_limit = min(capacity.context_window - capacity.max_output_tokens,
                          capacity.context_window // 2 if self.provider == "local" else 922000)
        return min(input_limit, self.context_budget_tokens) - self.prompt_reserve_tokens

    @model_validator(mode="after")
    def positive_shard_budget(self):
        if self.shard_budget < 1:
            raise ValueError("context and output limits leave no room for corpus text")
        return self


def load_config(path: Path) -> IngestConfig:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    config = IngestConfig.model_validate({} if data is None else data)
    base = path.resolve().parent
    config.corpus.paths = [(base / item).resolve() for item in config.corpus.paths]
    if config.corpus.main_path is not None:
        config.corpus.main_path = (base / config.corpus.main_path).resolve()
    if config.corpus.dataset_dir is not None:
        config.corpus.dataset_dir = (base / config.corpus.dataset_dir).resolve()
    if config.corpus.requirements_file is not None:
        config.corpus.requirements_file = (base / config.corpus.requirements_file).resolve()
    config.output_dir = (base / config.output_dir).resolve()
    return config
