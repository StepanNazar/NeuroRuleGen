"""AI Provider registry and factory abstractions for LangChain integration."""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from langchain_azure_ai.chat_models import AzureAIOpenAIApiChatModel
from langchain_core.language_models import BaseChatModel
from langchain_google_genai import ChatGoogleGenerativeAI


@dataclass(frozen=True)
class ProviderConfigField:
    """A non-secret provider configuration field shown in project settings."""

    name: str
    label: str
    required: bool = False
    placeholder: str = ""


@dataclass(frozen=True)
class TokenUsage:
    """Normalized token counts used by persistence, independent of provider shape."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    cache_write_input_tokens_long_ttl: int = 0


class AIProviderAdapter(ABC):
    """Provider metadata and model construction behind a single extension seam."""

    provider_name: str
    display_name: str
    configuration_fields: tuple[ProviderConfigField, ...] = ()
    _adapter_types: dict[str, type["AIProviderAdapter"]] = {}
    _instances: dict[str, "AIProviderAdapter"] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        provider_name = cls.__dict__.get("provider_name")
        if provider_name:
            if provider_name in AIProviderAdapter._adapter_types:
                raise ValueError(
                    f"AI provider adapter '{provider_name}' is already registered."
                )
            AIProviderAdapter._adapter_types[provider_name] = cls

    def normalize_usage_metadata(self, usage: Mapping[str, Any]) -> TokenUsage:
        """Normalize LangChain usage metadata; subclasses can adapt provider-specific shapes."""
        input_details = usage.get("input_token_details", {})
        if not isinstance(input_details, Mapping):
            input_details = {}

        return TokenUsage(
            input_tokens=usage.get("input_tokens", 0) or 0,
            output_tokens=usage.get("output_tokens", 0) or 0,
            cached_input_tokens=(
                input_details.get("cache_read", 0)
                or usage.get("cached_input_tokens", 0)
                or 0
            ),
            cache_write_input_tokens=(
                input_details.get("ephemeral_5m_input_tokens", 0) or input_details.get("cache_creation", 0) or 0
            ),
            cache_write_input_tokens_long_ttl=(
                input_details.get("ephemeral_1h_input_tokens", 0) or 0
            ),
        )

    @abstractmethod
    def create_chat_model(
        self,
        model_identifier: str,
        api_key: str,
        config: dict[str, Any] | None = None,
    ) -> BaseChatModel:
        """Instantiate and return a LangChain BaseChatModel."""
        pass


class AzureAIFoundryAdapter(AIProviderAdapter):
    """Adapter for Azure AI Foundry models using langchain-azure-ai or langchain-openai."""

    provider_name = "azure_ai_foundry"
    display_name = "Azure AI Foundry"
    configuration_fields = (
        ProviderConfigField(
            name="endpoint",
            label="Endpoint / Base URL",
            required=True,
            placeholder="https://<resource>.openai.azure.com/openai/v1",
        ),
        ProviderConfigField(name="project_endpoint", label="Project endpoint"),
    )

    def create_chat_model(
        self,
        model_identifier: str,
        api_key: str,
        config: dict[str, Any] | None = None,
    ) -> BaseChatModel:
        cfg = config or {}
        endpoint = cfg.get("endpoint") or cfg.get("base_url")
        project_endpoint = cfg.get("project_endpoint")

        kwargs: dict[str, Any] = {
            "model": model_identifier,
            "credential": api_key,
        }
        if project_endpoint:
            kwargs["project_endpoint"] = project_endpoint
        if endpoint:
            kwargs["endpoint"] = endpoint
        return AzureAIOpenAIApiChatModel(**kwargs)


class GeminiDeveloperAPIAdapter(AIProviderAdapter):
    """Adapter for Google's Gemini Developer API."""

    provider_name = "google_gemini"
    display_name = "Google Gemini Developer API"

    def create_chat_model(
        self,
        model_identifier: str,
        api_key: str,
        config: dict[str, Any] | None = None,
    ) -> BaseChatModel:
        return ChatGoogleGenerativeAI(model=model_identifier, api_key=api_key)


class AIProviderRegistry:
    """Registry that discovers adapters when their classes are declared."""

    @classmethod
    def register_provider(cls, name: str, adapter: AIProviderAdapter) -> None:
        AIProviderAdapter._adapter_types[name] = type(adapter)
        AIProviderAdapter._instances[name] = adapter

    @classmethod
    def get_adapter(cls, name: str) -> AIProviderAdapter:
        adapter_type = AIProviderAdapter._adapter_types.get(name)
        if adapter_type is None:
            raise ValueError(
                f"Unsupported AI provider '{name}'. Registered: "
                f"{list(AIProviderAdapter._adapter_types)}"
            )
        if name not in AIProviderAdapter._instances:
            AIProviderAdapter._instances[name] = adapter_type()
        return AIProviderAdapter._instances[name]

    @classmethod
    def get_adapters(cls) -> list[AIProviderAdapter]:
        return [
            cls.get_adapter(provider_name)
            for provider_name in AIProviderAdapter._adapter_types
        ]

    @classmethod
    def create_chat_model(
        cls,
        provider_name: str,
        model_identifier: str,
        api_key: str,
        config: dict[str, Any] | None = None,
    ) -> BaseChatModel:
        adapter = cls.get_adapter(provider_name)
        return adapter.create_chat_model(
            model_identifier=model_identifier,
            api_key=api_key,
            config=config,
        )
