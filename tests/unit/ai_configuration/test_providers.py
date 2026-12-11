from neurorulegen.ai_configuration import providers


def test_gemini_adapter_is_discovered_from_its_class():
    adapter = providers.AIProviderRegistry.get_adapter("google_gemini")

    assert adapter.display_name == "Google Gemini Developer API"
    assert adapter in providers.AIProviderRegistry.get_adapters()


def test_gemini_adapter_passes_model_and_project_key(monkeypatch):
    constructor_args = {}

    def fake_chat_model(**kwargs):
        constructor_args.update(kwargs)
        return object()

    monkeypatch.setattr(providers, "ChatGoogleGenerativeAI", fake_chat_model)

    model = providers.AIProviderRegistry.create_chat_model(
        provider_name="google_gemini",
        model_identifier="gemini-3.1-pro-preview",
        api_key="project-key",
        config={},
    )

    assert model is not None
    assert constructor_args == {
        "model": "gemini-3.1-pro-preview",
        "api_key": "project-key",
    }


def test_adapter_normalizes_common_and_explicit_ttl_usage():
    adapter = providers.AIProviderRegistry.get_adapter("google_gemini")

    usage = adapter.normalize_usage_metadata(
        {
            "input_tokens": 120,
            "output_tokens": 30,
            "input_token_details": {
                "cache_read": 20,
                "ephemeral_5m_input_tokens": 8,
                "ephemeral_1h_input_tokens": 12,
            },
        }
    )

    assert usage == providers.TokenUsage(
        input_tokens=120,
        output_tokens=30,
        cached_input_tokens=20,
        cache_write_input_tokens=8,
        cache_write_input_tokens_long_ttl=12,
    )


def test_adapter_doesnt_omit_generic_cache_write_without_known_ttl():
    adapter = providers.AIProviderRegistry.get_adapter("azure_ai_foundry")

    usage = adapter.normalize_usage_metadata(
        {
            "input_tokens": 100,
            "input_token_details": {
                "cache_read": 15,
                "cache_creation": 25,
            },
        }
    )

    assert usage.cached_input_tokens == 15
    assert usage.cache_write_input_tokens == 25
    assert usage.cache_write_input_tokens_long_ttl == 0
